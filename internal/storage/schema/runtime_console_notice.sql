-- Local console receipts only. Inserting/reading a notice has no network side effects.
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS console_notice (
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 subject TEXT NOT NULL, fact TEXT NOT NULL, observed_at TEXT NOT NULL,
 seen INTEGER NOT NULL DEFAULT 0 CHECK(seen IN (0,1)),
 hidden INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1))
);
CREATE INDEX IF NOT EXISTS console_notice_visible ON console_notice(hidden,seen,seq);
CREATE TRIGGER IF NOT EXISTS console_notice_job_run_INSERT AFTER INSERT ON job_run
 WHEN NEW.status='failed'
 BEGIN INSERT INTO console_notice(subject,fact,observed_at) VALUES('job:'||NEW.id,NEW.status,NEW.updated_at); END;
CREATE TRIGGER IF NOT EXISTS console_notice_job_run_UPDATE AFTER UPDATE ON job_run
 WHEN NEW.status='failed' AND OLD.status<>NEW.status
 BEGIN INSERT INTO console_notice(subject,fact,observed_at) VALUES('job:'||NEW.id,NEW.status,NEW.updated_at); END;
CREATE TRIGGER IF NOT EXISTS console_notice_acquisition_order_INSERT AFTER INSERT ON acquisition_order
 WHEN (NEW.status IN ('failed','waiting_user') OR (NEW.status='succeeded' AND NEW.stage='deliver'))
 BEGIN INSERT INTO console_notice(subject,fact,observed_at) VALUES('media:'||NEW.id,NEW.status,NEW.updated_at); END;
CREATE TRIGGER IF NOT EXISTS console_notice_acquisition_order_UPDATE AFTER UPDATE ON acquisition_order
 WHEN (NEW.status IN ('failed','waiting_user') OR (NEW.status='succeeded' AND NEW.stage='deliver')) AND OLD.status<>NEW.status
 BEGIN INSERT INTO console_notice(subject,fact,observed_at) VALUES('media:'||NEW.id,NEW.status,NEW.updated_at); END;
-- Backfill the current provable state once, not fictional prior transitions.
CREATE TABLE IF NOT EXISTS console_notice_seed (singleton INTEGER PRIMARY KEY CHECK(singleton=1));
INSERT INTO console_notice(subject,fact,observed_at)
 SELECT subject,fact,observed_at FROM (SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM console_notice_seed))
 CROSS JOIN (
    SELECT 'job:'||id subject,status fact,updated_at observed_at FROM job_run WHERE status='failed'
    UNION ALL SELECT 'media:'||id,status,updated_at FROM acquisition_order
     WHERE status IN ('failed','waiting_user') OR (status='succeeded' AND stage='deliver')
 ) ORDER BY julianday(observed_at),observed_at,subject;
INSERT OR IGNORE INTO console_notice_seed VALUES(1);

-- Affirm only the exact manually classified resource revision. No cross-resource
-- numbering rule, no transfer permission, no changes to imported history.
CREATE TABLE IF NOT EXISTS resource_numbering_receipt (
 token TEXT PRIMARY KEY, resource_id TEXT NOT NULL, work_id TEXT NOT NULL,
 source_season INTEGER NOT NULL, source_episode INTEGER NOT NULL,
 episode_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN('active','withdrawn')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resource_numbering_receipt_work ON resource_numbering_receipt(work_id,state);
COMMIT;
