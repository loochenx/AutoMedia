-- Created only by a successful local STRM delivery. Never reconstruct from a
-- mutable asset row or legacy operation log. Survives deletion of that row.
CREATE TABLE IF NOT EXISTS asset_delivery_receipt (
    asset_id TEXT PRIMARY KEY NOT NULL,
    work_id TEXT NOT NULL, episode_id TEXT NOT NULL,
    order_id TEXT NOT NULL CHECK(length(order_id)>0),
    transfer_id TEXT NOT NULL CHECK(length(transfer_id)>0),
    provider TEXT NOT NULL, account_binding TEXT NOT NULL,
    remote_id TEXT NOT NULL CHECK(length(remote_id)>0),
    remote_path TEXT NOT NULL CHECK(length(remote_path)>0),
    strm_path TEXT NOT NULL CHECK(length(strm_path)>0),
    strm_digest TEXT NOT NULL CHECK(length(strm_digest)=64),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS delivery_receipt_order_trace ON asset_delivery_receipt(episode_id,order_id,transfer_id);
CREATE TRIGGER IF NOT EXISTS delivery_receipt_no_update BEFORE UPDATE ON asset_delivery_receipt
 BEGIN SELECT RAISE(ABORT,'delivery receipt is immutable'); END;
CREATE TRIGGER IF NOT EXISTS delivery_receipt_no_delete BEFORE DELETE ON asset_delivery_receipt
 BEGIN SELECT RAISE(ABORT,'delivery receipt is immutable'); END;
CREATE TRIGGER IF NOT EXISTS delivery_receipt_no_replace BEFORE INSERT ON asset_delivery_receipt
 WHEN EXISTS (SELECT 1 FROM asset_delivery_receipt WHERE asset_id=NEW.asset_id)
 BEGIN SELECT RAISE(ABORT,'delivery receipt already recorded'); END;
