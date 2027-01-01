package orchestrator

import (
	"context"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"

	"automedia/internal/pipeline"
)

var errDeliveryReceiptConflict = errors.New("交付凭证或资产归属冲突，保留原记录等待核验")

// The receipt identity is tied to the order and the original transfer+episode.
// A replay may acknowledge one unchanged, already-recorded delivery, never
// fabricate a new receipt or reactivate a historical asset. All comparisons and
// inserts are under the same core.db serial write transaction.
func (o *Orchestrator) persistDeliveredAsset(ctx context.Context, workID, transferID, accountBinding string, del pipeline.DeliveredEpisode, guards ...func(context.Context, *sql.Tx) error) error {
	if hash, err := hex.DecodeString(del.STRMDigest); err != nil || len(hash) != 32 ||
		workID == "" || transferID == "" || del.OrderID == "" || del.CanonicalEpisodeID == "" ||
		del.RemoteID == "" || del.FormalCloudPath == "" || del.LocalSTRMPath == "" {
		return errDeliveryReceiptConflict
	}

	if err := del.CheckStorageBinding(); err != nil {
		return err
	}
	now := time.Now().UTC().Format(time.RFC3339)
	assetID := newJobID("ast")
	metaBytes, _ := json.Marshal(map[string]string{"pickcode": del.Pickcode, "transfer_id": transferID, "order_id": del.OrderID, "delivery_account_binding": accountBinding})
	return o.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		// Only metadata identity checks here, no remote or file-content IO.
		// A queue wait cannot turn an old in-memory root into current proof.
		if err := del.CheckStorageBinding(); err != nil {
			return err
		}
		for _, guard := range guards {
			if guard != nil {
				if err := guard(wctx, tx); err != nil {
					return err
				}
			}
		}
		// Also fence reuse of one received file for two different episodes in
		// the same transfer. Do not silently choose one of any old duplicate
		// receipts: such records are retained as immutable historical evidence.
		rows, err := tx.QueryContext(wctx, `SELECT asset_id,work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest
 FROM asset_delivery_receipt WHERE order_id=? OR (transfer_id=? AND (episode_id=? OR remote_id=?)) LIMIT 2`, del.OrderID, transferID, del.CanonicalEpisodeID, del.RemoteID)
		if err != nil {
			return err
		}
		existing := ""
		for rows.Next() {
			var asset, work, episode, order, transfer, provider, account, remote, cloud, local, digest string
			if err = rows.Scan(&asset, &work, &episode, &order, &transfer, &provider, &account, &remote, &cloud, &local, &digest); err != nil {
				rows.Close()
				return err
			}
			if asset == "" || existing != "" || work != workID || episode != del.CanonicalEpisodeID || order != del.OrderID ||
				transfer != transferID || provider != "pan115" || account != accountBinding || remote != del.RemoteID ||
				cloud != del.FormalCloudPath || local != del.LocalSTRMPath || digest != del.STRMDigest {
				rows.Close()
				return errDeliveryReceiptConflict
			}
			existing = asset
		}
		err = rows.Err()
		rows.Close()
		if err != nil {
			return err
		}

		var conflicting bool
		// An exact retry does not supersede other active or unverified assets.
		// Keep already-missing or retired rows intact: they are not new owners.
		err = tx.QueryRowContext(wctx, `SELECT EXISTS(SELECT 1 FROM media_asset WHERE (?='' OR id!=?) AND status IN ('active','unverified')
 AND (episode_id=? OR strm_path=? OR (provider='pan115' AND CASE WHEN json_valid(provider_meta_json) THEN json_extract(provider_meta_json,'$.delivery_account_binding') END=? AND remote_id=?)))`,
			existing, existing, del.CanonicalEpisodeID, del.LocalSTRMPath, accountBinding, del.RemoteID).Scan(&conflicting)
		if err != nil {
			return err
		}
		if conflicting {
			return errDeliveryReceiptConflict
		}
		if existing != "" {
			// The immutable receipt is historical evidence only. If its asset
			// was removed, replaced or edited since delivery, never reconstruct
			// it or report a new active delivery.
			var unchanged bool
			err = tx.QueryRowContext(wctx, `SELECT EXISTS(SELECT 1 FROM media_asset WHERE id=? AND work_id=? AND episode_id=?
 AND provider='pan115' AND remote_id=? AND remote_path=? AND strm_path=? AND status='active'
 AND CASE WHEN json_valid(provider_meta_json) THEN json_extract(provider_meta_json,'$.delivery_account_binding') END=?
 AND CASE WHEN json_valid(provider_meta_json) THEN json_extract(provider_meta_json,'$.transfer_id') END=?
 AND CASE WHEN json_valid(provider_meta_json) THEN json_extract(provider_meta_json,'$.order_id') END=?
 AND (?='' OR CASE WHEN json_valid(provider_meta_json) THEN json_extract(provider_meta_json,'$.pickcode') END=?)
 AND (?=0 OR file_size_bytes=?))`,
				existing, workID, del.CanonicalEpisodeID, del.RemoteID, del.FormalCloudPath, del.LocalSTRMPath, accountBinding, transferID, del.OrderID, del.Pickcode, del.Pickcode, del.SizeBytes, del.SizeBytes).Scan(&unchanged)
			if err != nil {
				return err
			}
			if !unchanged {
				return errDeliveryReceiptConflict
			}
			return del.CheckStorageBinding()
		}
		if err := del.CheckStorageBinding(); err != nil {
			return err
		}
		_, err = tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, provider, remote_id, remote_path,
				provider_meta_json, file_size_bytes, strm_path, status, created_at, updated_at
			) VALUES (?, ?, ?, 'pan115', ?, ?, ?, ?, ?, 'active', ?, ?)
		`, assetID, workID, del.CanonicalEpisodeID, del.RemoteID, del.FormalCloudPath,
			string(metaBytes), del.SizeBytes, del.LocalSTRMPath, now, now)
		if err != nil {
			return err
		}
		if err := del.CheckStorageBinding(); err != nil {
			return err
		}
		_, err = tx.ExecContext(wctx, `INSERT INTO asset_delivery_receipt
        (asset_id,work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest,created_at)
        VALUES(?,?,?,?,?,'pan115',?,?,?,?,?,?)`, assetID, workID, del.CanonicalEpisodeID, del.OrderID, transferID, accountBinding, del.RemoteID, del.FormalCloudPath, del.LocalSTRMPath, del.STRMDigest, now)
		if err != nil {
			return err
		}
		// If the mount changed inside this transaction, roll back both rows.
		return del.CheckStorageBinding()
	})
}

// The mount can be replaced after a genuine receipt is committed but before
// the executor's final/cleanup check. Keep that immutable historical receipt;
// demote only matching current assets of the affected transfer. Never delete
// or rewrite a STRM, receipt, or unrelated registry row.
func (o *Orchestrator) unverifyDeliveryRoot(ctx context.Context, workID, transferID, accountBinding string) error {
	return o.store.Core.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `UPDATE media_asset AS a SET status='unverified',updated_at=?
 WHERE a.status='active' AND EXISTS(SELECT 1 FROM asset_delivery_receipt d WHERE d.asset_id=a.id AND d.work_id=? AND d.transfer_id=? AND d.account_binding=? AND d.provider='pan115'
 AND a.work_id=d.work_id AND a.episode_id=d.episode_id AND a.provider=d.provider AND a.remote_id=d.remote_id AND a.remote_path=d.remote_path AND a.strm_path=d.strm_path)`,
			time.Now().UTC().Format(time.RFC3339Nano), workID, transferID, accountBinding)
		return err
	})
}
