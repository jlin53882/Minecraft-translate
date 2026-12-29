"""取消卡住的串流：用本機 HTTP 與 HTTPS 伺服器確認讀取與關閉執行緒都會結束。"""

from __future__ import annotations

import contextlib
import datetime
import ipaddress
import socket
import ssl
import threading
import time
from types import SimpleNamespace

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from translation_tool.core import openai_codex_client as client
from translation_tool.utils.cancellation import TaskCancelled, cancel_scope

HEADERS = (
    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
    b"Transfer-Encoding: chunked\r\n\r\n"
)
READ_TIMEOUT = 60  # 遠大於每個測試的等待上限：讀取不能靠逾時結束
DONE_EVENT = (
    b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
    b'data: {"type":"response.completed","response":{}}\n\n'
)


def _chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """只給 127.0.0.1 使用的測試憑證；用戶端照常驗證，信任來源就是這張憑證。"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "stream-cancel-test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("tls")
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return SimpleNamespace(cert=str(cert_path), key=str(key_path))


class _Server:
    """送出標頭後就不再送資料的伺服器；``send`` 可以對某一條連線補送資料。"""

    def __init__(self, certificate=None):
        self.verify = certificate.cert if certificate else True
        self._tls = None
        if certificate:
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._tls.load_cert_chain(certificate.cert, certificate.key)
        self._listener = socket.create_server(("127.0.0.1", 0))
        scheme = "https" if certificate else "http"
        self.url = f"{scheme}://127.0.0.1:{self._listener.getsockname()[1]}/"
        self.connections = []

    def open(self, headers: bytes = HEADERS) -> requests.Response:
        """建立一條串流連線並讀到標頭。"""

        def accept():
            connection, _ = self._listener.accept()
            if self._tls:
                connection = self._tls.wrap_socket(connection, server_side=True)
            self.connections.append(connection)
            connection.recv(65536)
            connection.sendall(headers)

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        with requests.Session() as session:
            session.trust_env = False  # 不經過環境的 proxy
            response = session.post(
                self.url, stream=True, timeout=(5, READ_TIMEOUT), verify=self.verify
            )
        thread.join(5)
        return response

    def close(self):
        self._listener.close()
        for connection in self.connections:
            connection.close()


@pytest.fixture(params=["http", "https"])
def server(request):
    certificate = (
        request.getfixturevalue("certificate") if request.param == "https" else None
    )
    running = _Server(certificate)
    yield running
    running.close()


@pytest.fixture
def started(monkeypatch):
    """這個測試期間由串流程式建立的執行緒；其他執行緒不列入。"""
    threads = []
    original = threading.Thread.start

    def start(thread):
        if thread.name in {"cancellable-blocking", "abort-stream-close"}:
            threads.append(thread)
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    return threads


@pytest.fixture
def closed_handles(monkeypatch):
    """取消程式關閉過的 handle。"""
    handles = []
    original = socket.close

    def close(handle):
        handles.append(handle)
        original(handle)

    monkeypatch.setattr(client.socket, "close", close)
    return handles


def _assert_all_end(threads, *, within=5.0):
    deadline = time.monotonic() + within
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    assert [thread.name for thread in threads if thread.is_alive()] == []


def _cancel_while_reading(response, *, after=0.2):
    cancel = threading.Event()
    threading.Timer(after, cancel.set).start()
    begin = time.monotonic()
    with cancel_scope(cancel.is_set), pytest.raises(TaskCancelled):
        client._consume_stream_cancellable(response, None, None)
    assert time.monotonic() - begin < after + 2


def test_cancel_ends_the_reader_and_the_closing_thread(server, started):
    _cancel_while_reading(server.open())
    assert sorted(t.name for t in started) == [
        "abort-stream-close",
        "cancellable-blocking",
    ]
    _assert_all_end(started)


def test_cancel_when_the_server_will_close_the_connection(server, started):
    headers = HEADERS.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n")
    _cancel_while_reading(server.open(headers))
    _assert_all_end(started)


def test_cancel_in_the_middle_of_a_chunk(server, started):
    response = server.open()
    server.connections[0].sendall(b"100\r\ndata: partial")
    _cancel_while_reading(response)
    _assert_all_end(started)


def test_other_connections_keep_working(server, started):
    """取消一條連線的同時不斷開新連線：另一條串流的內容不能被中斷或混入。"""
    stalled, healthy = server.open(), server.open()
    results = []
    reader = threading.Thread(
        target=lambda: results.append(client._consume_stream(healthy, None))
    )
    reader.start()
    opened, stop = [], threading.Event()

    def keep_opening():
        while not stop.is_set() and len(opened) < 40:
            opened.append(server.open())

    opener = threading.Thread(target=keep_opening)
    opener.start()  # 清理進行中建立的連線最容易拿到同一個 handle
    _cancel_while_reading(stalled)
    _assert_all_end(started)
    stop.set()
    opener.join(10)
    late = server.open()  # 取消清理期間已經有別的連線，之後也能再開
    for connection in server.connections[1:]:
        connection.sendall(_chunk(DONE_EVENT) + b"0\r\n\r\n")
    reader.join(5)
    assert results == ["ok"]
    assert [client._consume_stream(r, None) for r in opened] == ["ok"] * len(opened)
    assert client._consume_stream(late, None) == "ok"


def test_cancelling_twice_is_harmless(server, started):
    response = server.open()
    finished = threading.Event()

    def read():
        with contextlib.suppress(client.ChatGPTAPIError):
            client._consume_stream(response, None)
        finished.set()

    reader = threading.Thread(target=read, name="cancellable-blocking", daemon=True)
    reader.start()
    time.sleep(0.2)
    client._abort_stream(response, finished)
    client._abort_stream(response, finished)
    _assert_all_end(started)


def test_connection_already_closed(server, started):
    response = server.open()
    response.raw._connection.sock.close()
    finished = threading.Event()
    finished.set()
    client._abort_stream(response, finished)
    _assert_all_end(started)


def test_peer_disconnects_while_cancelling(server, started):
    response = server.open()
    threading.Timer(0.2, server.connections[0].close).start()
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    with (
        cancel_scope(cancel.is_set),
        pytest.raises((TaskCancelled, client.ChatGPTAPIError)),
    ):
        client._consume_stream_cancellable(response, None, None)
    _assert_all_end(started)


@pytest.mark.parametrize("delay", [0.0, 0.05, 0.1, 0.15, 0.2])
def test_completion_racing_with_cancel(server, started, delay):
    response = server.open()
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()

    def finish():
        with contextlib.suppress(OSError):  # 取消先發生時對方已經斷線
            server.connections[0].sendall(_chunk(DONE_EVENT) + b"0\r\n\r\n")

    sender = threading.Timer(delay, finish)
    sender.start()
    try:
        with cancel_scope(cancel.is_set):
            assert client._consume_stream_cancellable(response, None, None) == "ok"
    except TaskCancelled:
        pass
    sender.join(5)
    _assert_all_end(started)


def test_socket_unavailable_does_not_block_the_caller(started):
    release = threading.Event()
    response = SimpleNamespace(close=lambda: release.wait(5))
    begin = time.monotonic()
    client._abort_stream(response, threading.Event())
    assert time.monotonic() - begin < 1
    release.set()
    _assert_all_end(started)


def test_handle_stays_open_until_the_reader_ends(server, started, closed_handles):
    """讀取執行緒結束前不能關閉 handle，否則同一個值可能給別的連線使用。"""
    response = server.open()
    finished = threading.Event()
    client._abort_stream(response, finished)
    started[-1].join(0.3)
    assert started[-1].is_alive() and closed_handles == []
    finished.set()
    _assert_all_end(started)
    assert len(closed_handles) == 1


def test_wake_failure_still_waits_for_the_reader(
    server, started, closed_handles, monkeypatch
):
    """叫不醒讀取時也不能提早關閉 handle，回應最後仍要關閉。"""

    def broken(_handle, _finished):
        raise OSError("CancelIoEx 無法使用")

    monkeypatch.setattr(client, "_wake_reader", broken)
    response, finished = server.open(), threading.Event()
    closed = []
    monkeypatch.setattr(response, "close", lambda: closed.append(True))
    client._abort_stream(response, finished)
    started[-1].join(0.3)
    assert started[-1].is_alive() and closed_handles == [] and closed == []
    finished.set()
    _assert_all_end(started)
    assert len(closed_handles) == 1 and closed == [True]


def test_thread_start_failure_leaves_the_connection_with_the_reader(
    server, monkeypatch
):
    """背景執行緒無法啟動時不能先把 handle 拿走：讀取執行緒仍持有連線，讀完照常關閉。"""
    response = server.open()

    def refuse(_thread):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RuntimeError):
            client._abort_stream(response, threading.Event())
    server.connections[0].sendall(_chunk(DONE_EVENT) + b"0\r\n\r\n")
    assert client._consume_stream(response, None) == "ok"


def test_cancelled_before_reading_closes_the_response(server, started):
    response = server.open()
    with cancel_scope(lambda: True), pytest.raises(TaskCancelled):
        client._consume_stream_cancellable(response, None, None)
    assert response.raw.closed and started == []
