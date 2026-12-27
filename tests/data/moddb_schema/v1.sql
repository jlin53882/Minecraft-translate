BEGIN TRANSACTION;
CREATE TABLE effective (
    entry_id INTEGER PRIMARY KEY REFERENCES entry (id) ON DELETE CASCADE,
    zh_tw    TEXT NOT NULL,
    source   INTEGER NOT NULL,
    checker  TEXT NOT NULL DEFAULT ''
);
INSERT INTO "effective" VALUES(1,'鐵齒輪6',6,'tester');
INSERT INTO "effective" VALUES(2,'鐵棒',1,'');
CREATE TABLE entry (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    mc_version TEXT NOT NULL,
    mod_id     TEXT NOT NULL,
    key        TEXT NOT NULL,
    en_us      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (kind, mc_version, mod_id, key)
);
INSERT INTO "entry" VALUES(1,'lang','1.21.1','foo','item.foo.gear','Iron Gear','2026-12-27 10:46:37');
INSERT INTO "entry" VALUES(2,'lang','1.21.1','foo','item.foo.rod','Iron Rod','2026-12-27 10:46:37');
CREATE TABLE history (
    id          INTEGER PRIMARY KEY,
    entry_id    INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    batch       TEXT NOT NULL,
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL,
    old_zh_tw   TEXT NOT NULL DEFAULT '',
    new_zh_tw   TEXT NOT NULL DEFAULT '',
    prev_manual TEXT,
    note        TEXT NOT NULL DEFAULT ''
);
INSERT INTO "history" VALUES(1,1,'7ec97e04d0354bf99c315747a1ebe0a3','2026-12-27 10:46:37','tester','manual','鐵齒輪','鐵齒輪0',NULL,'');
INSERT INTO "history" VALUES(2,1,'34806b65ef4845e39fbf52a8c95f6cb0','2026-12-27 10:46:37','tester','manual','鐵齒輪0','鐵齒輪1','鐵齒輪0','');
INSERT INTO "history" VALUES(3,1,'b83a379bde204a4c8e4409c0d8238b8c','2026-12-27 10:46:37','tester','manual','鐵齒輪1','鐵齒輪2','鐵齒輪1','');
INSERT INTO "history" VALUES(4,1,'0e1f3c9170194284a5fbba1026dd7bea','2026-12-27 10:46:37','tester','manual','鐵齒輪2','鐵齒輪3','鐵齒輪2','');
INSERT INTO "history" VALUES(5,1,'601a023423d64113ae944255a93a944e','2026-12-27 10:46:37','tester','manual','鐵齒輪3','鐵齒輪4','鐵齒輪3','');
INSERT INTO "history" VALUES(6,1,'d803f319da454302b8444dec259dbbda','2026-12-27 10:46:37','tester','manual','鐵齒輪4','鐵齒輪5','鐵齒輪4','');
INSERT INTO "history" VALUES(7,1,'e38ae2d8e4954c6293afc81e1896cab1','2026-12-27 10:46:37','tester','manual','鐵齒輪5','鐵齒輪6','鐵齒輪5','');
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "meta" VALUES('schema_version','1');
INSERT INTO "meta" VALUES('priority','6,3,5,1,4,2,0');
INSERT INTO "meta" VALUES('data_gen','9');
CREATE TABLE scan_run (
    id          INTEGER PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    folder      TEXT NOT NULL,
    started_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    stats       TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE src_change (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,
    mc_version  TEXT NOT NULL,
    mod_id      TEXT NOT NULL,
    key         TEXT NOT NULL,
    old_en      TEXT NOT NULL,
    new_en      TEXT NOT NULL,
    detected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (kind, mc_version, mod_id, key, new_en)
);
CREATE TABLE stat_cache (
    key   TEXT PRIMARY KEY,
    gen   TEXT NOT NULL,
    value TEXT NOT NULL
);
CREATE TABLE translation (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    source     INTEGER NOT NULL,
    zh_tw      TEXT NOT NULL DEFAULT '',
    zh_cn      TEXT NOT NULL DEFAULT '',
    checker    TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (entry_id, source)
);
INSERT INTO "translation" VALUES(1,1,1,'鐵齒輪','','','2026-12-27 10:46:37');
INSERT INTO "translation" VALUES(2,2,1,'鐵棒','','','2026-12-27 10:46:37');
INSERT INTO "translation" VALUES(3,1,6,'鐵齒輪6','','tester','2026-12-27 10:46:37');
CREATE INDEX idx_entry_content ON entry (kind, mod_id, key, en_us);
CREATE INDEX idx_entry_mod ON entry (mc_version, mod_id);
CREATE INDEX idx_entry_mod_id ON entry (mod_id);
CREATE INDEX idx_entry_en ON entry (en_us);
CREATE INDEX idx_history_entry ON history (entry_id);
CREATE INDEX idx_history_batch ON history (batch);
COMMIT;
