BEGIN TRANSACTION;
CREATE TABLE cleanup_batch (
    id          TEXT PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    entry_count INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    reverted_at TEXT
);
CREATE TABLE effective (
    entry_id INTEGER PRIMARY KEY REFERENCES entry (id) ON DELETE CASCADE,
    zh_tw    TEXT NOT NULL,
    source   INTEGER NOT NULL,
    checker  TEXT NOT NULL DEFAULT '',
    review_status TEXT
, mc_version TEXT, diff INTEGER NOT NULL DEFAULT 0, upd TEXT);
INSERT INTO "effective" VALUES(1,'鐵齒輪6',6,'','unreviewed','1.21.1',0,'2026-12-27 10:46:39');
INSERT INTO "effective" VALUES(2,'鐵棒',1,'',NULL,'1.21.1',0,'2026-12-27 10:46:39');
CREATE TABLE entry (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    mc_version TEXT NOT NULL,
    mod_id     TEXT NOT NULL,
    key        TEXT NOT NULL,
    en_us      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, qflags INTEGER,
    UNIQUE (kind, mc_version, mod_id, key)
);
INSERT INTO "entry" VALUES(1,'lang','1.21.1','foo','item.foo.gear','Iron Gear','2026-12-27 10:46:39',8);
INSERT INTO "entry" VALUES(2,'lang','1.21.1','foo','item.foo.rod','Iron Rod','2026-12-27 10:46:39',8);
CREATE TABLE entry_activity (
    entry_id   INTEGER PRIMARY KEY REFERENCES entry (id) ON DELETE CASCADE,
    mc_version TEXT NOT NULL,
    last_at    TEXT NOT NULL
);
INSERT INTO "entry_activity" VALUES(1,'1.21.1','2026-12-27 10:46:39');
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
    prev_checker TEXT,
    prev_review_status TEXT,
    new_checker TEXT,
    new_review_status TEXT,
    prev_revision INTEGER,
    new_revision INTEGER,
    source_id   INTEGER,
    repair_prev_zh_tw TEXT,
    note        TEXT NOT NULL DEFAULT ''
);
INSERT INTO "history" VALUES(1,1,'b64bd49f065d43dc9249bf93f4760a2c','2026-12-27 10:46:39','tester','manual','鐵齒輪','鐵齒輪0',NULL,NULL,NULL,'','unreviewed',NULL,3,NULL,NULL,'');
INSERT INTO "history" VALUES(2,1,'cb16b9cffa244349a1e070dbd74505e3','2026-12-27 10:46:39','tester','manual','鐵齒輪0','鐵齒輪1','鐵齒輪0','','unreviewed','','unreviewed',3,4,NULL,NULL,'');
INSERT INTO "history" VALUES(3,1,'42a956cdfe4e405282a903d2d044e18f','2026-12-27 10:46:39','tester','manual','鐵齒輪1','鐵齒輪2','鐵齒輪1','','unreviewed','','unreviewed',4,5,NULL,NULL,'');
INSERT INTO "history" VALUES(4,1,'e0d20be4fb504aec93abeedf5f8f62a5','2026-12-27 10:46:39','tester','manual','鐵齒輪2','鐵齒輪3','鐵齒輪2','','unreviewed','','unreviewed',5,6,NULL,NULL,'');
INSERT INTO "history" VALUES(5,1,'1072404fbe04429096252fe15539a5a3','2026-12-27 10:46:39','tester','manual','鐵齒輪3','鐵齒輪4','鐵齒輪3','','unreviewed','','unreviewed',6,7,NULL,NULL,'');
INSERT INTO "history" VALUES(6,1,'93e8178251644d559e9d96598b49f985','2026-12-27 10:46:39','tester','manual','鐵齒輪4','鐵齒輪5','鐵齒輪4','','unreviewed','','unreviewed',7,8,NULL,NULL,'');
INSERT INTO "history" VALUES(7,1,'2dfe1bd8280842c4b51a9b3a226917f1','2026-12-27 10:46:39','tester','manual','鐵齒輪5','鐵齒輪6','鐵齒輪5','','unreviewed','','unreviewed',8,9,NULL,NULL,'');
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "meta" VALUES('schema_version','8');
INSERT INTO "meta" VALUES('stats_valid','1');
INSERT INTO "meta" VALUES('stats_schema_version','2');
INSERT INTO "meta" VALUES('activity_schema_version','2');
INSERT INTO "meta" VALUES('activity_valid','1');
INSERT INTO "meta" VALUES('effective_columns_valid','1');
INSERT INTO "meta" VALUES('effective_columns_schema_version','2');
INSERT INTO "meta" VALUES('quality_schema_version','7');
INSERT INTO "meta" VALUES('quality_valid','1');
INSERT INTO "meta" VALUES('change_tracker_version','1');
INSERT INTO "meta" VALUES('ext_change_seq','0');
INSERT INTO "meta" VALUES('priority','6,3,5,1,4,2,0');
INSERT INTO "meta" VALUES('effective_priority_version','2');
INSERT INTO "meta" VALUES('data_gen','9');
INSERT INTO "meta" VALUES('translation_revision_seq','9');
CREATE TABLE scan_run (
    id          INTEGER PRIMARY KEY,
    mc_version  TEXT NOT NULL,
    folder      TEXT NOT NULL,
    started_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    stats       TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE smart_review_candidate (
        run_id TEXT NOT NULL REFERENCES smart_review_run (id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        entry_id INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        mc_version TEXT NOT NULL,
        mod_id TEXT NOT NULL,
        entry_key TEXT NOT NULL,
        en_us TEXT NOT NULL,
        current_zh_tw TEXT NOT NULL,
        effective_source INTEGER,
        review_status TEXT,
        effective_revision INTEGER,
        manual_zh_tw TEXT,
        manual_checker TEXT,
        manual_review_status TEXT,
        manual_revision INTEGER,
        context_json TEXT NOT NULL DEFAULT '[]',
        decision TEXT,
        suggested_zh_tw TEXT,
        issue_types_json TEXT NOT NULL DEFAULT '[]',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        confidence REAL,
        response_json TEXT,
        draft_zh_tw TEXT,
        validation_error TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        applied_batch TEXT,
        applied_at TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id, ordinal),
        UNIQUE (run_id, entry_id)
    );
CREATE TABLE smart_review_run (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        scope_version TEXT,
        requested_limit INTEGER NOT NULL,
        batch_size INTEGER NOT NULL,
        scope_json TEXT NOT NULL DEFAULT '{}',
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        selected_count INTEGER NOT NULL DEFAULT 0,
        processed_count INTEGER NOT NULL DEFAULT 0,
        valid_count INTEGER NOT NULL DEFAULT 0,
        invalid_count INTEGER NOT NULL DEFAULT 0,
        request_error_count INTEGER NOT NULL DEFAULT 0,
        metrics TEXT NOT NULL DEFAULT '{}'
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
CREATE TABLE stat_counter (
    name TEXT PRIMARY KEY,
    v    INTEGER NOT NULL
) WITHOUT ROWID;
INSERT INTO "stat_counter" VALUES('content',2);
INSERT INTO "stat_counter" VALUES('diff',0);
INSERT INTO "stat_counter" VALUES('mods',1);
INSERT INTO "stat_counter" VALUES('no_source',0);
CREATE TABLE stat_src (
    mc_version TEXT NOT NULL,
    source     INTEGER NOT NULL,
    review     TEXT NOT NULL,
    cnt        INTEGER NOT NULL,
    PRIMARY KEY (mc_version, source, review)
) WITHOUT ROWID;
INSERT INTO "stat_src" VALUES('1.21.1',-1,'',0);
INSERT INTO "stat_src" VALUES('1.21.1',1,'unreviewed',1);
INSERT INTO "stat_src" VALUES('1.21.1',6,'unreviewed',1);
CREATE TABLE translation (
    id         INTEGER PRIMARY KEY,
    entry_id   INTEGER NOT NULL REFERENCES entry (id) ON DELETE CASCADE,
    source     INTEGER NOT NULL,
    zh_tw      TEXT NOT NULL DEFAULT '',
    zh_cn      TEXT NOT NULL DEFAULT '',
    checker    TEXT NOT NULL DEFAULT '',
    review_status TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revision   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (entry_id, source)
);
INSERT INTO "translation" VALUES(1,1,1,'鐵齒輪','','',NULL,'2026-12-27 10:46:39','2026-12-27 10:46:39',1);
INSERT INTO "translation" VALUES(2,2,1,'鐵棒','','',NULL,'2026-12-27 10:46:39','2026-12-27 10:46:39',2);
INSERT INTO "translation" VALUES(3,1,6,'鐵齒輪6','','','unreviewed','2026-12-27 10:46:39','2026-12-27 10:46:39',9);
CREATE INDEX idx_entry_content ON entry (kind, mod_id, key, en_us);
CREATE INDEX idx_entry_kind_mod_key ON entry (kind, mod_id, key);
CREATE INDEX idx_entry_mod ON entry (mc_version, mod_id);
CREATE INDEX idx_entry_list_order
    ON entry (mc_version, mod_id, kind, key, id);
CREATE INDEX idx_entry_mod_id ON entry (mod_id);
CREATE INDEX idx_entry_version ON entry (mc_version);
CREATE INDEX idx_entry_en ON entry (en_us);
CREATE INDEX idx_history_entry ON history (entry_id);
CREATE INDEX idx_history_batch ON history (batch);
CREATE INDEX idx_history_entry_action_at ON history (entry_id, action, at);
CREATE INDEX idx_history_smart_review_apply
    ON history (note) WHERE action='smart_review_apply';
CREATE INDEX idx_effective_source_review ON effective (source, review_status);
CREATE TRIGGER translation_insert_timestamp_revision
        AFTER INSERT ON translation
        BEGIN
            INSERT INTO meta (key, value) VALUES ('translation_revision_seq', '1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1;
            UPDATE translation
            SET created_at=COALESCE(NEW.created_at, CURRENT_TIMESTAMP),
                revision=(SELECT CAST(value AS INTEGER) FROM meta
                          WHERE key='translation_revision_seq')
            WHERE id=NEW.id;
        END;
CREATE TRIGGER translation_update_revision
        AFTER UPDATE ON translation
        WHEN NEW.revision IS OLD.revision
        BEGIN
            INSERT INTO meta (key, value) VALUES ('translation_revision_seq', '1')
            ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1;
            UPDATE translation
            SET revision=(SELECT CAST(value AS INTEGER) FROM meta
                          WHERE key='translation_revision_seq')
            WHERE id=NEW.id;
        END;
CREATE TRIGGER translation_text_change_clears_review
        AFTER UPDATE OF zh_tw ON translation
        WHEN NEW.source <> 6 AND NEW.zh_tw IS NOT OLD.zh_tw
             AND OLD.review_status = 'reviewed'
             AND NEW.review_status IS OLD.review_status
             AND NOT EXISTS (SELECT 1 FROM meta WHERE key='keep_review_on_text_change')
        BEGIN
            UPDATE translation SET review_status=NULL WHERE id=NEW.id;
        END;
CREATE INDEX idx_smart_review_run_status
        ON smart_review_run (status, started_at)
    ;
CREATE INDEX idx_smart_review_run_order
        ON smart_review_run (started_at DESC, id DESC)
    ;
CREATE INDEX idx_smart_review_candidate_status
        ON smart_review_candidate (run_id, status, ordinal)
    ;
CREATE INDEX idx_smart_review_candidate_entry
        ON smart_review_candidate (entry_id, run_id)
    ;
CREATE INDEX idx_smart_review_context_key
        ON entry (kind, mod_id, key, mc_version, id)
    ;
CREATE INDEX idx_smart_review_named_order
        ON entry (
            (CASE WHEN kind='lang' AND (
                key LIKE 'item.%' OR key LIKE 'block.%' OR
                key LIKE 'entity.%' OR key LIKE 'biome.%' OR
                key LIKE 'effect.%' OR key LIKE 'fluid.%' OR
                key LIKE 'enchantment.%' OR key LIKE 'dimension.%' OR
                key LIKE 'painting.%' OR key LIKE 'trim_pattern.%' OR
                key LIKE 'instrument.%' OR key LIKE 'banner.%'
            ) THEN 0 ELSE 1 END),
            mc_version, mod_id, kind, key, id
        )
    ;
CREATE INDEX idx_smart_review_glossary_order
        ON entry (kind, mod_id, mc_version, id)
    ;
CREATE INDEX idx_smart_review_same_text_order
        ON entry (en_us, mod_id, kind, key, id)
    ;
CREATE TRIGGER stat_entry_insert AFTER INSERT ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') BEGIN 
        INSERT INTO stat_src (mc_version, source, review, cnt) SELECT NEW.mc_version, COALESCE((SELECT f.source FROM effective f WHERE f.entry_id=NEW.id),-1), COALESCE((SELECT CASE WHEN f.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN f.review_status WHEN f.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END FROM effective f WHERE f.entry_id=NEW.id),''), 1 WHERE 1 ON CONFLICT(mc_version, source, review) DO UPDATE SET cnt = cnt + 1;
        UPDATE stat_counter SET v = v + (+CASE WHEN EXISTS (SELECT 1 FROM effective WHERE entry_id=NEW.id) THEN COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>(SELECT f.zh_tw FROM effective f WHERE f.entry_id=NEW.id) THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=NEW.id AND e.en_us<>'')),0) ELSE 0 END) WHERE name='diff';
        UPDATE stat_counter SET v = v + (+NOT EXISTS (SELECT 1 FROM entry x WHERE x.kind=NEW.kind AND x.mod_id=NEW.mod_id AND x.key=NEW.key AND x.en_us=NEW.en_us AND x.id<>NEW.id)) WHERE name='content';
        UPDATE stat_counter SET v = v + (+NOT EXISTS (SELECT 1 FROM entry x WHERE x.mod_id=NEW.mod_id AND x.id<>NEW.id)) WHERE name='mods';
        UPDATE stat_counter SET v = v + (+(NEW.en_us='')) WHERE name='no_source'; END;
CREATE TRIGGER stat_entry_delete BEFORE DELETE ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') BEGIN 
        UPDATE stat_src SET cnt = cnt - 1 WHERE mc_version=OLD.mc_version AND source=COALESCE((SELECT f.source FROM effective f WHERE f.entry_id=OLD.id),-1) AND review=COALESCE((SELECT CASE WHEN f.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN f.review_status WHEN f.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END FROM effective f WHERE f.entry_id=OLD.id),'');
        UPDATE stat_counter SET v = v + (-CASE WHEN EXISTS (SELECT 1 FROM effective WHERE entry_id=OLD.id) THEN COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>(SELECT f.zh_tw FROM effective f WHERE f.entry_id=OLD.id) THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=OLD.id AND e.en_us<>'')),0) ELSE 0 END) WHERE name='diff';
        UPDATE stat_counter SET v = v + (-NOT EXISTS (SELECT 1 FROM entry x WHERE x.kind=OLD.kind AND x.mod_id=OLD.mod_id AND x.key=OLD.key AND x.en_us=OLD.en_us AND x.id<>OLD.id)) WHERE name='content';
        UPDATE stat_counter SET v = v + (-NOT EXISTS (SELECT 1 FROM entry x WHERE x.mod_id=OLD.mod_id AND x.id<>OLD.id)) WHERE name='mods';
        UPDATE stat_counter SET v = v + (-(OLD.en_us='')) WHERE name='no_source'; END;
CREATE TRIGGER stat_entry_update_old BEFORE UPDATE OF mc_version, kind, mod_id, key, en_us ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') AND (OLD.mc_version,OLD.kind,OLD.mod_id,OLD.key,OLD.en_us) IS NOT (NEW.mc_version,NEW.kind,NEW.mod_id,NEW.key,NEW.en_us) BEGIN 
        UPDATE stat_src SET cnt = cnt - 1 WHERE mc_version=OLD.mc_version AND source=COALESCE((SELECT f.source FROM effective f WHERE f.entry_id=OLD.id),-1) AND review=COALESCE((SELECT CASE WHEN f.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN f.review_status WHEN f.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END FROM effective f WHERE f.entry_id=OLD.id),'');
        UPDATE stat_counter SET v = v + (-CASE WHEN EXISTS (SELECT 1 FROM effective WHERE entry_id=OLD.id) THEN COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>(SELECT f.zh_tw FROM effective f WHERE f.entry_id=OLD.id) THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=OLD.id AND e.en_us<>'')),0) ELSE 0 END) WHERE name='diff';
        UPDATE stat_counter SET v = v + (-NOT EXISTS (SELECT 1 FROM entry x WHERE x.kind=OLD.kind AND x.mod_id=OLD.mod_id AND x.key=OLD.key AND x.en_us=OLD.en_us AND x.id<>OLD.id)) WHERE name='content';
        UPDATE stat_counter SET v = v + (-NOT EXISTS (SELECT 1 FROM entry x WHERE x.mod_id=OLD.mod_id AND x.id<>OLD.id)) WHERE name='mods';
        UPDATE stat_counter SET v = v + (-(OLD.en_us='')) WHERE name='no_source'; END;
CREATE TRIGGER stat_entry_update_new AFTER UPDATE OF mc_version, kind, mod_id, key, en_us ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') AND (OLD.mc_version,OLD.kind,OLD.mod_id,OLD.key,OLD.en_us) IS NOT (NEW.mc_version,NEW.kind,NEW.mod_id,NEW.key,NEW.en_us) BEGIN 
        INSERT INTO stat_src (mc_version, source, review, cnt) SELECT NEW.mc_version, COALESCE((SELECT f.source FROM effective f WHERE f.entry_id=NEW.id),-1), COALESCE((SELECT CASE WHEN f.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN f.review_status WHEN f.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END FROM effective f WHERE f.entry_id=NEW.id),''), 1 WHERE 1 ON CONFLICT(mc_version, source, review) DO UPDATE SET cnt = cnt + 1;
        UPDATE stat_counter SET v = v + (+CASE WHEN EXISTS (SELECT 1 FROM effective WHERE entry_id=NEW.id) THEN COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>(SELECT f.zh_tw FROM effective f WHERE f.entry_id=NEW.id) THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=NEW.id AND e.en_us<>'')),0) ELSE 0 END) WHERE name='diff';
        UPDATE stat_counter SET v = v + (+NOT EXISTS (SELECT 1 FROM entry x WHERE x.kind=NEW.kind AND x.mod_id=NEW.mod_id AND x.key=NEW.key AND x.en_us=NEW.en_us AND x.id<>NEW.id)) WHERE name='content';
        UPDATE stat_counter SET v = v + (+NOT EXISTS (SELECT 1 FROM entry x WHERE x.mod_id=NEW.mod_id AND x.id<>NEW.id)) WHERE name='mods';
        UPDATE stat_counter SET v = v + (+(NEW.en_us='')) WHERE name='no_source'; END;
CREATE TRIGGER stat_effective_insert AFTER INSERT ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') BEGIN
                UPDATE stat_src SET cnt = cnt - 1 WHERE source=-1 AND review=''
                    AND mc_version=(SELECT mc_version FROM entry WHERE id=NEW.entry_id);
                INSERT INTO stat_src (mc_version, source, review, cnt) SELECT (SELECT mc_version FROM entry WHERE id=NEW.entry_id), NEW.source, CASE WHEN NEW.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN NEW.review_status WHEN NEW.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END, 1 WHERE EXISTS (SELECT 1 FROM entry WHERE id=NEW.entry_id) ON CONFLICT(mc_version, source, review) DO UPDATE SET cnt = cnt + 1;
                UPDATE stat_counter SET v = v + (COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>NEW.zh_tw THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=NEW.entry_id AND e.en_us<>'')),0)) WHERE name='diff';
            END;
CREATE TRIGGER stat_effective_delete AFTER DELETE ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') AND EXISTS (SELECT 1 FROM entry WHERE id=OLD.entry_id) BEGIN
                UPDATE stat_src SET cnt = cnt - 1 WHERE source=OLD.source
                    AND review=CASE WHEN OLD.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN OLD.review_status WHEN OLD.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END
                    AND mc_version=(SELECT mc_version FROM entry WHERE id=OLD.entry_id);
                INSERT INTO stat_src (mc_version, source, review, cnt) SELECT (SELECT mc_version FROM entry WHERE id=OLD.entry_id), -1, '', 1 WHERE 1 ON CONFLICT(mc_version, source, review) DO UPDATE SET cnt = cnt + 1;
                UPDATE stat_counter SET v = v + (-COALESCE((SELECT CASE WHEN n>0 AND mn=mx AND mn<>OLD.zh_tw THEN 1 ELSE 0 END FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=OLD.entry_id AND e.en_us<>'')),0)) WHERE name='diff';
            END;
CREATE TRIGGER stat_effective_update
            AFTER UPDATE OF zh_tw, source, review_status ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') BEGIN
                UPDATE stat_src SET cnt = cnt - 1 WHERE source=OLD.source
                    AND review=CASE WHEN OLD.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN OLD.review_status WHEN OLD.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END
                    AND mc_version=(SELECT mc_version FROM entry WHERE id=OLD.entry_id) AND (OLD.source<>NEW.source OR CASE WHEN OLD.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN OLD.review_status WHEN OLD.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END<>CASE WHEN NEW.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN NEW.review_status WHEN NEW.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END);
                INSERT INTO stat_src (mc_version, source, review, cnt) SELECT (SELECT mc_version FROM entry WHERE id=NEW.entry_id), NEW.source, CASE WHEN NEW.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN NEW.review_status WHEN NEW.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END, 1 WHERE (OLD.source<>NEW.source OR CASE WHEN OLD.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN OLD.review_status WHEN OLD.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END<>CASE WHEN NEW.review_status IN ('unreviewed','reviewed','legacy_unknown') THEN NEW.review_status WHEN NEW.source=6 THEN 'legacy_unknown' ELSE 'unreviewed' END) ON CONFLICT(mc_version, source, review) DO UPDATE SET cnt = cnt + 1;
                UPDATE stat_counter SET v = v + (COALESCE((SELECT (n>0 AND (mn<>mx OR mn<>NEW.zh_tw)) - (n>0 AND (mn<>mx OR mn<>OLD.zh_tw)) FROM (SELECT COUNT(*) n, MIN(f2.zh_tw) mn, MAX(f2.zh_tw) mx FROM entry e JOIN entry e2 ON e2.kind=e.kind AND e2.mod_id=e.mod_id AND e2.key=e.key AND e2.en_us=e.en_us AND e2.id<>e.id JOIN effective f2 ON f2.entry_id=e2.id WHERE e.id=NEW.entry_id AND e.en_us<>'')),0)) WHERE name='diff';
            END;
CREATE TRIGGER stat_effective_move AFTER UPDATE OF entry_id ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='stats_frozen') AND OLD.entry_id IS NOT NEW.entry_id BEGIN
                INSERT INTO meta (key, value) VALUES ('stats_valid', '0')
                ON CONFLICT(key) DO UPDATE SET value = '0';
            END;
CREATE INDEX idx_act_ver_at
    ON entry_activity (mc_version, last_at DESC, entry_id);
CREATE TRIGGER activity_history_insert AFTER INSERT ON history
        WHEN NEW.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert') BEGIN
            INSERT INTO entry_activity (entry_id, mc_version, last_at)
            SELECT id, mc_version, NEW.at FROM entry WHERE id=NEW.entry_id
            ON CONFLICT(entry_id) DO UPDATE SET last_at=max(last_at, excluded.last_at);
        END;
CREATE TRIGGER activity_history_delete AFTER DELETE ON history
        WHEN OLD.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert') BEGIN
            DELETE FROM entry_activity WHERE entry_id=OLD.entry_id;
            INSERT INTO entry_activity (entry_id, mc_version, last_at)
            SELECT e.id, e.mc_version, MAX(h.at) FROM entry e
            JOIN history h ON h.entry_id=e.id
            WHERE e.id=OLD.entry_id AND h.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert')
            HAVING MAX(h.at) IS NOT NULL;
        END;
CREATE TRIGGER activity_history_update
        AFTER UPDATE OF entry_id, action, at ON history
        WHEN OLD.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert') OR NEW.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert') BEGIN
            DELETE FROM entry_activity WHERE entry_id=OLD.entry_id;
            INSERT INTO entry_activity (entry_id, mc_version, last_at)
            SELECT e.id, e.mc_version, MAX(h.at) FROM entry e
            JOIN history h ON h.entry_id=e.id
            WHERE e.id=OLD.entry_id AND h.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert')
            HAVING MAX(h.at) IS NOT NULL;
            DELETE FROM entry_activity WHERE entry_id=NEW.entry_id;
            INSERT INTO entry_activity (entry_id, mc_version, last_at)
            SELECT e.id, e.mc_version, MAX(h.at) FROM entry e
            JOIN history h ON h.entry_id=e.id
            WHERE e.id=NEW.entry_id AND h.action IN ('manual','review','smart_review_apply','batch_replace','revert','batch_revert')
            HAVING MAX(h.at) IS NOT NULL;
        END;
CREATE TRIGGER activity_entry_version AFTER UPDATE OF mc_version ON entry
        WHEN OLD.mc_version IS NOT NEW.mc_version BEGIN
            UPDATE entry_activity SET mc_version=NEW.mc_version WHERE entry_id=NEW.id;
        END;
CREATE INDEX idx_eff_ver_diff_src ON effective (mc_version, diff, source);
CREATE INDEX idx_eff_ver_upd ON effective (mc_version, upd DESC, entry_id);
CREATE TRIGGER effcol_effective_insert AFTER INSERT ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') BEGIN
                UPDATE effective SET
                    mc_version=(SELECT mc_version FROM entry WHERE id=NEW.entry_id),
                    upd=(SELECT updated_at FROM translation WHERE entry_id=NEW.entry_id AND source=NEW.source)
                WHERE entry_id=NEW.entry_id;
                UPDATE effective SET diff=((SELECT en_us FROM entry WHERE id=NEW.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) AND diff IS NOT ((SELECT en_us FROM entry WHERE id=NEW.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) > 1);
            END;
CREATE TRIGGER effcol_effective_source AFTER UPDATE OF source ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND OLD.source IS NOT NEW.source BEGIN
                UPDATE effective SET upd=(SELECT updated_at FROM translation WHERE entry_id=NEW.entry_id AND source=NEW.source)
                WHERE entry_id=NEW.entry_id;
            END;
CREATE TRIGGER effcol_effective_text AFTER UPDATE OF zh_tw ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND OLD.zh_tw IS NOT NEW.zh_tw BEGIN
                UPDATE effective SET diff=((SELECT en_us FROM entry WHERE id=NEW.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) AND diff IS NOT ((SELECT en_us FROM entry WHERE id=NEW.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=NEW.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=NEW.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=NEW.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=NEW.entry_id)) > 1);
            END;
CREATE TRIGGER effcol_effective_delete AFTER DELETE ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') BEGIN
                UPDATE effective SET diff=((SELECT en_us FROM entry WHERE id=OLD.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=OLD.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=OLD.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=OLD.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=OLD.entry_id)) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=(SELECT kind FROM entry WHERE id=OLD.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=OLD.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=OLD.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=OLD.entry_id)) AND diff IS NOT ((SELECT en_us FROM entry WHERE id=OLD.entry_id)<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=(SELECT kind FROM entry WHERE id=OLD.entry_id) AND e2.mod_id=(SELECT mod_id FROM entry WHERE id=OLD.entry_id) AND e2.key=(SELECT key FROM entry WHERE id=OLD.entry_id) AND e2.en_us=(SELECT en_us FROM entry WHERE id=OLD.entry_id)) > 1);
            END;
CREATE TRIGGER effcol_entry_delete BEFORE DELETE ON entry
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND EXISTS (SELECT 1 FROM effective WHERE entry_id=OLD.id) BEGIN
                UPDATE effective SET diff=(OLD.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) AND diff IS NOT (OLD.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) > 1);
            END;
CREATE TRIGGER effcol_entry_update_old BEFORE UPDATE OF mc_version, kind, mod_id, key, en_us
            ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND (OLD.mc_version,OLD.kind,OLD.mod_id,OLD.key,OLD.en_us) IS NOT (NEW.mc_version,NEW.kind,NEW.mod_id,NEW.key,NEW.en_us)
                AND EXISTS (SELECT 1 FROM effective WHERE entry_id=OLD.id) BEGIN
                UPDATE effective SET diff=(OLD.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) AND diff IS NOT (OLD.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=OLD.kind AND e2.mod_id=OLD.mod_id AND e2.key=OLD.key AND e2.en_us=OLD.en_us AND e2.id<>OLD.id) > 1);
            END;
CREATE TRIGGER effcol_entry_update_new AFTER UPDATE OF mc_version, kind, mod_id, key, en_us
            ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND (OLD.mc_version,OLD.kind,OLD.mod_id,OLD.key,OLD.en_us) IS NOT (NEW.mc_version,NEW.kind,NEW.mod_id,NEW.key,NEW.en_us)
                AND EXISTS (SELECT 1 FROM effective WHERE entry_id=NEW.id) BEGIN
                UPDATE effective SET mc_version=NEW.mc_version WHERE entry_id=NEW.id;
                UPDATE effective SET diff=(NEW.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=NEW.kind AND e2.mod_id=NEW.mod_id AND e2.key=NEW.key AND e2.en_us=NEW.en_us) > 1) WHERE entry_id IN (SELECT e2.id FROM entry e2 WHERE e2.kind=NEW.kind AND e2.mod_id=NEW.mod_id AND e2.key=NEW.key AND e2.en_us=NEW.en_us) AND diff IS NOT (NEW.en_us<>'' AND (SELECT COUNT(DISTINCT f2.zh_tw) FROM entry e2 JOIN effective f2 ON f2.entry_id=e2.id WHERE e2.kind=NEW.kind AND e2.mod_id=NEW.mod_id AND e2.key=NEW.key AND e2.en_us=NEW.en_us) > 1);
            END;
CREATE TRIGGER effcol_effective_move AFTER UPDATE OF entry_id ON effective
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') AND OLD.entry_id IS NOT NEW.entry_id BEGIN
                INSERT INTO meta (key, value) VALUES ('effective_columns_valid', '0')
                ON CONFLICT(key) DO UPDATE SET value = '0';
            END;
CREATE TRIGGER effcol_translation_identity
            AFTER UPDATE OF entry_id, source ON translation
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen')
                AND (OLD.entry_id IS NOT NEW.entry_id OR OLD.source IS NOT NEW.source) BEGIN
                INSERT INTO meta (key, value) VALUES ('effective_columns_valid', '0')
                ON CONFLICT(key) DO UPDATE SET value = '0';
            END;
CREATE TRIGGER effcol_translation_insert AFTER INSERT ON translation
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') BEGIN
                UPDATE effective SET upd=NEW.updated_at
                WHERE entry_id=NEW.entry_id AND source=NEW.source;
            END;
CREATE TRIGGER effcol_translation_update AFTER UPDATE OF updated_at
            ON translation WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen')
                AND OLD.updated_at IS NOT NEW.updated_at BEGIN
                UPDATE effective SET upd=NEW.updated_at
                WHERE entry_id=NEW.entry_id AND source=NEW.source;
            END;
CREATE TRIGGER effcol_translation_delete AFTER DELETE ON translation
            WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='effective_columns_frozen') BEGIN
                UPDATE effective SET upd=NULL
                WHERE entry_id=OLD.entry_id AND source=OLD.source;
            END;
CREATE INDEX idx_qflags_missing_translation ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 1;
CREATE INDEX idx_qflags_whitespace ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 2;
CREATE INDEX idx_qflags_mismatch ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 4;
CREATE INDEX idx_qflags_consistent ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 8;
CREATE INDEX idx_qflags_species_name ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 16;
CREATE INDEX idx_qflags_species_format ON entry (mc_version, mod_id, kind, key, id) WHERE qflags & 32;
CREATE INDEX idx_qflags_pending ON entry (id) WHERE qflags IS NULL;
CREATE TRIGGER qflags_effective_insert AFTER INSERT ON effective BEGIN
            UPDATE entry SET qflags=NULL WHERE id=NEW.entry_id AND qflags IS NOT NULL;
        END;
CREATE TRIGGER qflags_effective_delete AFTER DELETE ON effective BEGIN
            UPDATE entry SET qflags=NULL WHERE id=OLD.entry_id AND qflags IS NOT NULL;
        END;
CREATE TRIGGER qflags_effective_update AFTER UPDATE OF entry_id, zh_tw
        ON effective WHEN (OLD.entry_id, OLD.zh_tw) IS NOT (NEW.entry_id, NEW.zh_tw)
        BEGIN
            UPDATE entry SET qflags=NULL WHERE id=OLD.entry_id AND qflags IS NOT NULL;
            UPDATE entry SET qflags=NULL WHERE id=NEW.entry_id AND qflags IS NOT NULL;
        END;
CREATE TRIGGER qflags_entry_update AFTER UPDATE OF key, en_us, kind ON entry
        WHEN (OLD.key, OLD.en_us, OLD.kind) IS NOT (NEW.key, NEW.en_us, NEW.kind) BEGIN
            UPDATE entry SET qflags=NULL WHERE id=NEW.id AND qflags IS NOT NULL;
        END;
CREATE TRIGGER qflags_entry_insert AFTER INSERT ON entry
        WHEN NEW.qflags IS NOT NULL BEGIN
            UPDATE entry SET qflags=NULL WHERE id=NEW.id AND qflags IS NOT NULL;
        END;
CREATE TRIGGER chg_entry_insert AFTER INSERT ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_entry_update AFTER UPDATE OF mc_version, kind, mod_id, key, en_us, created_at ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_entry_delete AFTER DELETE ON entry WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_translation_insert AFTER INSERT ON translation WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_translation_update AFTER UPDATE ON translation WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_translation_delete AFTER DELETE ON translation WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_effective_insert AFTER INSERT ON effective WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_effective_update AFTER UPDATE OF entry_id, zh_tw, source, checker, review_status ON effective WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_effective_delete AFTER DELETE ON effective WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_history_insert AFTER INSERT ON history WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_history_update AFTER UPDATE ON history WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_history_delete AFTER DELETE ON history WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_src_change_insert AFTER INSERT ON src_change WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_src_change_update AFTER UPDATE ON src_change WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
CREATE TRIGGER chg_src_change_delete AFTER DELETE ON src_change WHEN NOT EXISTS (SELECT 1 FROM meta WHERE key='tx_active') BEGIN INSERT INTO meta (key, value) VALUES ('ext_change_seq', '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1; END;
COMMIT;
