# Operation lifecycle contract

This document defines ownership, admission, shutdown, cooperative cancellation,
and coverage for long-running operations. It does not claim that every blocking
call is immediately interruptible; see “Blocking-call dispositions” below.

## Authoritative ownership

- `OperationRegistry` is the sole source of active-operation membership and
  admission state. `TaskManager` projects registry handles and `TaskSession`
  progress into UI task cards; its `_active` session map is presentation data,
  not a second membership registry.
- `reserve()` performs the admission check and registration under one lock.
  A worker launcher must only be called after a successful reservation. A
  rejected reservation has no worker, service, or write side effect.
- `TaskSession.start()` requests admission for legacy callers. Mounted views
  bind legacy sessions to their owning page registry; launchers reserve first
  and bind the session to that handle. Global TaskSession observers only project
  events for the session's owner registry and cannot veto another Page's
  admission.
- A pipeline has one parent handle for the entire sequence. Step sessions are
  projections attached to the parent; a child finish or step handoff does not
  finish the parent.
- `cancel_requested` is not terminal. Registry membership remains until the
  worker wrapper returns, including cleanup and final writes owned by it.
  `_finish()` is idempotent and is the only removal path for active handles.
- Route unmount is not operation completion. View pollers/generation guards may
  stop presenting results without releasing an operation that is still working.

## Operation behavior dimensions

`OperationDescriptor` records four independent dimensions:

| Dimension | Values | Meaning |
|---|---|---|
| Ownership | `owner`, `operation_id`, optional `parent_id` | Which registry handle owns the work, and whether it belongs to a composite parent. |
| Cancellation | `cooperative`, `boundary_only`, `non_cancellable` | Whether the work observes cancellation, only at known boundaries, or cannot be interrupted. |
| Commit | `ephemeral`, `partial_commit_allowed`, `atomic_commit` | Whether output is disposable, completed units may remain, or publication must be atomic. |
| Durability | `recomputable`, `durable_user_action` | Whether output can be regenerated or represents a user-requested durable action. |
| Shutdown | `cancel_and_drain`, `drain_only`, `allow_to_finish`, `transfer_ownership` | What app shutdown requests and waits for. `drain_only` does not imply cancel. |
| Presentation | `user_visible`, `maintenance` | Whether the operation is projected into TaskManager's task capsule, recent history, and task-change notifications. Both kinds remain registered and participate in admission, busy checks, and shutdown drain. |

Commit and durability are separate so an explicit user save can be durable
without falsely claiming that the underlying file write is atomic.

## Admission and shutdown states

```text
OPEN
  └─ begin_shutdown(): atomically reject new reservations
       ├─ CANCEL_AND_DRAIN handles receive cancel requests
       ├─ DRAIN_ONLY / ALLOW_TO_FINISH continue under their policy
       └─ wait for actual handle completion
             ├─ deadline reached with active handles → DRAIN_TIMEOUT
             │    admission stays closed; handles stay visible/owned;
             │    retry close, or explicitly return only after idle
             └─ idle + final flush succeeds → CLOSED
```

Desktop close timeout is a blocking policy, not a hint to resume work. There is
no implicit “Keep Running” after cancellation was requested. Returning to the
app is offered only when no operation remains active; that explicit transition
reopens admission. If a timed-out worker later finishes, the close dialog is
updated with both return and retry choices; admission stays closed until the
user explicitly chooses return. Retrying close never clears a cancellation
request.

While a cancelled operation is still active after the deadline, the close
dialog also offers “強制關閉” (`AppShell._show_force_close_confirmation`). A
second confirmation lists the active operations and warns when one of them is a
`durable_user_action`. Confirming runs `AppShell._force_close`: the close flush
runs with a `FORCE_CLOSE_FLUSH_TIMEOUT_SEC` deadline, the shell is disposed, the
native window is destroyed with a `FORCE_CLOSE_DESTROY_TIMEOUT_SEC` deadline, and
the process ends with `os._exit(0)` without joining worker threads. Work already
committed (SQLite transactions, cache shards published by replace) survives; an
uncommitted SQLite transaction is rolled back on the next open, and the batch a
worker was still waiting on is lost and must be rerun.

For Flet Web, `on_disconnect` is not terminal: a client may reconnect and the
session's operation ownership remains. `on_close` is treated as session expiry:
it begins shutdown, waits up to the configured drain deadline, and then
flushes durable shared state when idle before marking closed, then disposes the
expired UI session. If the deadline expires, handles remain in the registry and
the app does not reopen admission; there is no reconnect assumption after the
session itself has expired. A failed final flush is logged, UI teardown still
runs, and admission remains closed rather than claiming a successful close.

## Known long-running operation coverage

Every audited operation has a disposition. “Registered” means production
launchers reserve before starting the worker. “Tested exception” is a narrow,
source-verified case where a side effect is derived/non-authoritative and a
deterministic test proves that the authoritative result is already committed.
Deferred items are explicitly tracked risks, not unclassified operations.

| Operation | Disposition | Owner / policy summary | Remaining risk |
|---|---|---|---|
| Pipeline parent and child steps | REGISTERED | One `pipeline` parent for the sequence; child `TaskSession`s are projections; cancel-and-drain; no ownership gap between steps. | Each blocking step's cancellation bound is not proven. |
| Standalone JAR extraction | REGISTERED | `extractor`; cooperative cancel; cancel-and-drain; extraction cancel flag is connected to handle. | ZIP open/read calls have no hard blocking bound. |
| Extractor preview | REGISTERED | `extractor-preview`; cancel callback sets preview cancel state; cancel-and-drain. | Same archive blocking limits as extraction. |
| Pipeline extractor preview | REGISTERED | `pipeline-extract-preview`; cancel event callback; cancel-and-drain. | Same archive blocking limits as extraction. |
| Bundler | REGISTERED | `bundler`; non-cancellable, partial output policy, durable user action, drain-only. | A single ZIP write/compression call is not interruptible; output is published by replace after validation. |
| QC / UntranslatedChecker | REGISTERED | `qc`; non-cancellable, drain-only; worker and final UI batch remain owner-bound. | Service-level blocking bound is not proven here. |
| Cache view operations / query / index rebuild | REGISTERED | `cache-manager`, `cache-query`, `cache-index-rebuild`; non-cancellable, drain-only; saves are durable user actions, reload/index work recomputable. | Global JSON mirror executor is separately deferred below. |
| Rules load / validation / save | REGISTERED | `rules`; validation and the requested durable save share one `rules-save` operation with drain-only shutdown. | Save currently uses direct text write, not atomic replace. |
| Lookup single / batch | REGISTERED | `lookup`; non-cancellable, drain-only. | Provider/network calls have no strict wall-clock bound. |
| Translation workers (LM, FTB, KubeJS, MD) | REGISTERED | Reserve before start; sessions bind to owner; cancel-and-drain. | Provider and filesystem calls have no strict wall-clock bound. |
| Standalone language merge | REGISTERED | `merge`; reserve before session/service start; cancel-and-drain. | Individual calls have no strict latency bound. |
| IconPreview load / scan / detail / icon cache | REGISTERED | `icon-preview-load`, `icon-preview-detail`, `icon-preview-cache`; boundary-only cancel, ephemeral output, cancel-and-drain. Nested icon/index executors are contained by the owner operation. | An individual ZIP/PIL/filesystem call may block beyond a checkpoint. |
| IconPreview Save | REGISTERED | `icon-preview-save`; non-cancellable, partial-commit, durable user action, drain-only. | `Path.write_text` is not atomic; explicit remaining risk until separately fixed. |
| Dashboard reload | REGISTERED | `dashboard`; non-cancellable, drain-only, maintenance presentation. Its own registry lifecycle is excluded from user task notifications; concurrent refresh requests collapse into a dirty signal and the worker rereads the latest state before becoming idle. | The data loaders have no measured wall-clock bound; registry ownership/drain remains authoritative. |
| ModDB derived-stats warm-up | OWNED BY PARENT (not a separate operation) | `warm_stats_quietly()` runs at the end of the `moddb-scan`, `moddb-translate` and `moddb-retranslate` workers on the worker's own connection, before it closes; failures are logged at debug level and do not change the task result. | Bounded only by the owning operation; no separate wall-clock bound. |
| ModDB scan / translation / old-AI retranslation | REGISTERED | `moddb-scan`, `moddb-translate`, `moddb-retranslate`; retranslation is page-bound, partial-commit, durable user action, cancel-and-drain. | SQLite transactions and provider calls have no strict wall-clock bound. |
| ModDB old-AI retranslation preview | REGISTERED | `moddb-retranslate-preview`; non-cancellable, ephemeral, recomputable, drain-only; worker opens its own read-only `TranslationDB` connection and closes it before publishing; result is applied on the UI loop only if its scope generation and database identity still match. SQL VM execution has a 60-second progress-handler deadline; SQLite lock waiting is capped at 5 seconds. | This is not a strict wall-clock bound for filesystem/OS stalls or Python work between SQLite calls. Such work stays owned and drain-only; the UI reports a timeout as failure. |
| Startup search-index rebuild | REGISTERED | `startup-index`; non-cancellable, recomputable, drain-only, maintenance presentation; main passes AppShell's registry before launch. | No dedicated real-data duration bound; drain policy intentionally waits. |
| Cache-root reload | REGISTERED | `cache-root-reload`; non-cancellable, drain-only, maintenance presentation; AppShell injects the registry launcher. Busy checks use authoritative Registry membership, not TaskManager visibility. | Service I/O has no strict wall-clock bound. |
| Resume prompt input check | REGISTERED | `resume-prompt`; non-cancellable, drain-only, maintenance presentation; stale UI result is discarded by page lifecycle. | Filesystem reads have no strict wall-clock bound. |
| Cache JSON history mirror executor | TESTED_EXCEPTION (derived mirror only) | `history_append_event()` synchronously appends the authoritative JSONL event and updates the in-memory index before returning; the pretty JSON file is a serial, process-global projection. `history_load_recent()` reads JSONL, never the pretty mirror. `history_flush()` drains the projection at app close. | Pretty-JSON visibility is intentionally eventual and best-effort during normal operation; an external consumer that requires the projection to be current must call `history_flush()`. A deterministic test blocks the mirror and proves the committed JSONL history remains immediately readable. |

Short Flet tasks that only pick files, focus controls, or marshal an already
computed result are not domain operations and remain finite event-loop tasks.
Standalone-view/test fallbacks without an `AppShell` registry are compatibility
paths; the mounted application injects the registry.

## Validation contract

- Success, handled error, unexpected worker exception, and cancellation must
  each end in one terminal registry removal for single and composite operations.
- Cancellation tests distinguish request from completion: a blocked worker
  remains active until released, and new work is rejected during drain.
- Multi-Page legacy TaskSessions must be admitted and projected only by their
  explicitly bound registry; a detached/draining Page cannot reject work on a
  different live Page.
- A durable action with a preparation stage (Rules validation → save) retains
  one owner continuously from admission through the final write.
- A handled `TaskSession.set_error()` followed by `finish()` and normal worker
  return must leave the registry handle failed, not completed.
- Pipeline tests require one parent handle across multiple step sessions.
- Desktop/Web tests cover drain success, timeout, retry, and explicit reopen
  only after idle; a timed-out close dialog recovers its return option when
  workers drain. Web disconnect itself must not dispose the session.
- `docs/developer-guide/worker-thread-audit.md` and
  `tests/test_worker_thread_inventory.py` enumerate remaining raw Thread call
  sites; production owners use Registry launchers.
- Cancellation checkpoints, pending-work limits, and per-call blocking
  dispositions are recorded below; remaining non-interruptible calls stay
  owned and must not be reported terminal while still running.

## Cooperative cancellation and resource boundaries

This section records what the code does and what it deliberately does not
promise.

- `cancel_scope()` stores its checker in a `ContextVar`, so the operation's
  cancellation token follows `ContextThreadPoolExecutor` submissions and
  `run_in_context()` child threads. `OperationHandle.run()` installs that scope
  for cooperative and boundary-only operations. `TaskCancelled` remains
  separate from ordinary errors and maps to the cancelled terminal reason.
- `bounded_as_completed()` consumes input lazily and caps submitted-but-not-yet-
  collected work. On cancellation or early exit it stops consuming inputs and
  cancels pending futures; the owning executor context joins work that already
  started before the parent operation can return.
- Bounded windows cover language merge (folder and ZIP), JAR scan and
  extraction, extractor preview, translation DB scan, LM/FTB file scans and
  translation, FTB Quests/KubeJS counting, cache-shard load, IconPreview cache
  extraction, and icon-index generation. Tests lock the queue window and
  cancellation behavior with event/barrier synchronization.
- Cooperative checkpoints exist at archive-member loops, 64 KiB
  `read_limited()` chunks, per-file/per-entry processing, before output writes,
  IconPreview discovery/hydration/catalog loops, and row preparation. The
  IconPreview async owner installs its cancellation scope across
  `asyncio.to_thread`, so a generation invalidation or owner cancel reaches
  nested worker checkpoints. The extractor pre-scan waits for and joins its
  child thread on cancellation; cancelled preview UI does not report `100%`
  / “preview complete”.
- Completed output units are retained according to their existing partial
  commit policy. Cancellation is not rollback: an already-published file or
  completed database transaction can remain, while the owner waits for active
  workers to stop before terminal state.
- User cancellation remains `TaskCancelled` and maps to the `cancelled`
  terminal reason. Archive safety/resource limits (`ZipSizeError` and
  `ArchiveBudgetError`) remain distinct skip/failure outcomes in operation
  statistics; they are never translated into user cancellation. Provider and
  other unexpected exceptions remain failed outcomes.

### Blocking-call dispositions

| Boundary | Current behavior | Cancellation / wait guarantee |
|---|---|---|
| ZIP archive open and central-directory parsing (`ZipFile`, `namelist`, `infolist`) | One library call parses archive metadata before per-member checkpoints. | Not interruptible within the call. The enclosing operation remains registered; desktop drain timeout does not terminate the worker. |
| ZIP member data (`read_limited`) | Reads decompressed bytes in 64 KiB chunks and checks cancellation between reads. | Cooperative between chunks; an individual filesystem/decompressor read has no strict wall-clock limit. |
| ZIP creation (`zipfile.write` / `writestr`) | Bundler writes to a temporary archive and publishes by replace after successful close/validation. Bundler is explicitly non-cancellable and drain-only. | A single write/compression call is not interruptible. Existing output remains until atomic publication; temporary output is removed on failure/close. |
| Filesystem read/write/copy and JSON parse | Checkpoints surround files; some paths still use `read_bytes`, `write_text`, `shutil.copy2`, or a single parser call. | No hard per-call latency bound; current worker ownership/drain policy remains the safety boundary. |
| Gemini provider request | Explicit Requests timeout tuple: connect is capped at 30 seconds (or the lower configured timeout), read uses the existing configured timeout (default 600 seconds); connection failures retry up to three attempts with interruptible backoff. Inside a cancel scope each `requests.post` runs through `run_cancellable_blocking`. | The worker stops waiting within about 0.1 seconds of cancellation and raises `TaskCancelled`; the abandoned request keeps running on a daemon helper thread until Requests returns, and a late response is closed unread (the provider may still bill it). Without a cancel scope (non-cancellable operations) the call is unchanged. |
| ChatGPT Responses stream | `_stream_request` waits for response headers through `run_cancellable_blocking`; `_consume_stream_cancellable` reads the event stream on a helper thread. | Cancellation abandons the header wait (late responses are closed) or aborts the stream: `_abort_stream` starts a background thread that shuts the connection down, takes its handle away from the reader, wakes the reader, waits for it to end and closes the handle and the response (closing the response directly would wait for the reader's lock). The worker raises `TaskCancelled` without waiting for the next output chunk or the read timeout. If the socket cannot be reached, the helper thread can stay blocked until the read timeout, but the worker is still released. |
| SQLite | Connections use `PRAGMA busy_timeout = 5000`; translation queries/transactions are serialized by their connection lock. ModDB old-AI preview additionally installs a 60-second SQLite progress-handler deadline across its read-only SQL and checks the same deadline between Python processing stages. | The preview deadline interrupts SQLite VM execution and becomes a failed/timeout result, not user cancellation. It is not a hard bound on OS/filesystem stalls, connection setup, or arbitrary Python/native work. Other in-flight queries/transactions are not forcibly interrupted; registry ownership/drain timeout remains authoritative. |
| PIL image decode/resize | Runs in a background operation with cancellation checks between prepared rows/items. | A native decode/resize call is not interruptible mid-call and has no hard time bound. |
| Cache-history JSON mirror | A process-global single-worker executor remains outside individual operation membership; the authoritative event is synchronously committed to JSONL first, and app close waits through `history_flush(timeout=10)`. | The pretty JSON file is a tested, derived, eventually-consistent projection, not an authoritative cache-history write. If close flush times out it can remain stale; JSONL remains readable and is the source of truth. |

The table is a disposition, not a claim that all calls have a fixed maximum
latency. In particular, cancellation checkpoints and blocking-call latency are
separate guarantees. Any future change that makes one of these operations
terminal must preserve the no-writer-after-terminal rule.

### Stream abort and the urllib3 private attribute

`_abort_stream` (`translation_tool/core/openai_codex_client.py`) reads the
underlying socket through `response.raw._connection.sock`, or through
`response.raw._fp.fp.raw._sock` when the server closes the connection after the
response (`_stream_socket`). `response.raw` is
urllib3's `HTTPResponse`; these are private attributes and are not
covered by its compatibility promise. There is no public requests or urllib3 API
for the socket of an in-progress stream.

- **Dependency chain.** urllib3 is a transitive dependency of `requests` (a direct
  project dependency); it is pinned by `uv.lock`. Flet does not depend on it, so
  upgrading Flet does not affect this. Re-check `_abort_stream` when `requests` or
  the lock file is upgraded.
- **Why the socket is needed.** The thread reading the stream holds the reader's
  lock while blocked in `recv`, so `response.close()` from another thread waits
  until the read returns (up to the read timeout). `shutdown(SHUT_RDWR)` on the
  socket does not need that lock; on Linux it also wakes the blocked read.
- **Windows.** `shutdown` does not wake a read that is already waiting for data, so
  `_wake_reader` cancels the wait with `CancelIoEx` on this connection's handle and
  repeats until the reader has ended.
- **Handle ownership.** `_take_handle` detaches the handle from the original
  socket object, so every later read on that object fails. The handle is closed only
  after the reader has ended: closing it earlier would let Windows give the same
  handle value to another connection while the reader could still use it. This also
  holds when waking the reader fails (`_close_stream` then waits for the read timeout).
  If the background thread cannot start, nothing is taken and the reader closes the
  response itself.
- **Fallback.** If the attribute is missing or the socket is already closed
  (`AttributeError` / `OSError`), `_abort_stream` logs a warning and only closes
  the response on a background thread. The worker still raises `TaskCancelled`
  immediately, but the helper thread and connection stay until the read timeout.
- **Detecting breakage.** `test_consume_stream_cancellable_aborts_stalled_real_stream_on_cancel`
  (`tests/test_openai_codex_client.py`) uses a real local socket and asserts that
  the helper thread ends after cancellation, so it fails if the shutdown path
  stops working after an upgrade. `tests/test_stream_cancel.py` covers local HTTP and
  HTTPS servers: stalled streams, partial chunks, repeated cancellation, completion
  racing with cancellation, closed connections and other connections in use.
