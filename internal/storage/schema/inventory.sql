-- Inventory observations are not application settings or delivery receipts.
-- A bound directory retains only its most recent successful file set.
CREATE TABLE IF NOT EXISTS inventory_scan (
 id TEXT PRIMARY KEY, root_id TEXT NOT NULL, root_path TEXT NOT NULL, binding INTEGER NOT NULL,
 started_at TEXT NOT NULL, completed_at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
 directory_id TEXT NOT NULL, files INTEGER NOT NULL, present INTEGER NOT NULL,
 missing INTEGER NOT NULL, issues_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inventory_history ON inventory_scan(root_id, started_at DESC);
CREATE TABLE IF NOT EXISTS inventory_file (
 root_id TEXT NOT NULL, scan_id TEXT NOT NULL REFERENCES inventory_scan(id),
 path TEXT NOT NULL, size INTEGER NOT NULL, modified INTEGER NOT NULL,
 PRIMARY KEY(root_id,path)
);
CREATE TABLE IF NOT EXISTS inventory_asset (
 root_id TEXT NOT NULL, scan_id TEXT NOT NULL REFERENCES inventory_scan(id),
 asset_id TEXT NOT NULL, path TEXT NOT NULL, state TEXT NOT NULL,
 PRIMARY KEY(root_id,asset_id)
);
CREATE INDEX IF NOT EXISTS inventory_asset_state ON inventory_asset(scan_id,state);
