package orchestrator

import (
	"context"
	"database/sql"
	"errors"
	"strings"

	"automedia/internal/adapter/storage"

	"automedia/internal/pipeline"
)

// closeLocalAdopt records that a successful local-adopt has no staging
// cleanup obligation. The shared inbox is not disposable and no DeleteDir
// or other cloud request is performed. Ready without this exact immutable
// receipt/manifest/order proof remains unresolved and must block quarantine.
func (s *SQLiteIntentStore) closeLocalAdopt(ctx context.Context, transfer, inbox, account string, source storage.RemoteFile, del pipeline.DeliveredEpisode) error {
	var ok bool
	if account == "" || inbox == "" || s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		return errors.New("人工入库交付凭据未核实")
	}
	if !pipeline.IsManualVideoLeaf(source) || source.RemoteID != del.RemoteID || source.ProviderMeta["pickcode"] != del.Pickcode || source.SizeBytes != del.SizeBytes {
		return errors.New("人工入库原文件与交付凭据不一致")
	}
	originalPath := strings.TrimSpace(source.Path)
	if originalPath == "" {
		originalPath = source.Name
	}
	if err := del.CheckStorageBinding(); err != nil {
		return err
	}
	err := s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM asset_delivery_receipt r JOIN media_asset a ON a.id=r.asset_id
	WHERE r.transfer_id=? AND r.order_id=? AND r.episode_id=? AND r.account_binding=? AND r.provider='pan115'
	AND r.remote_id=? AND r.remote_path=? AND r.strm_path=? AND r.strm_digest=?
	AND a.status='active' AND a.work_id=r.work_id AND a.episode_id=r.episode_id AND a.provider=r.provider
	AND a.remote_id=r.remote_id AND a.remote_path=r.remote_path AND a.strm_path=r.strm_path)`,
		transfer, del.OrderID, del.CanonicalEpisodeID, account, del.RemoteID, del.FormalCloudPath, del.LocalSTRMPath, del.STRMDigest).Scan(&ok)
	if err != nil || !ok {
		return errors.New("人工入库交付凭据未核实")
	}
	return s.store.Runtime.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
		if err := del.CheckStorageBinding(); err != nil {
			return err
		}
		result, err := tx.ExecContext(c, `UPDATE transfer_execution SET state='cleaned',error_message='',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
		WHERE id=? AND transfer_mode='local_adopt' AND state='ready' AND isolated_dir_path=? AND isolated_dir_cid=? AND isolated_dir_cid NOT IN('','0')
		  AND source_url='' AND access_code='' AND provider_task_id='' AND idempotency_key LIKE 'inbox:%'
		  AND json_valid(received_files_json) AND json_array_length(received_files_json)=1 AND json_extract(received_files_json,'$[0].id')=?
		  AND json_extract(received_files_json,'$[0].name')=? AND json_extract(received_files_json,'$[0].path')=?
		  AND json_extract(received_files_json,'$[0].pickcode')=? AND json_extract(received_files_json,'$[0].sizeBytes')=?
		  AND json_extract(received_files_json,'$[0].isDir')=0 AND json_extract(received_files_json,'$[0].state')='received'
		  AND (SELECT count(*) FROM order_transfer_link WHERE transfer_id=?)=1
		  AND EXISTS(SELECT 1 FROM order_transfer_link l JOIN acquisition_order o ON o.id=l.order_id
		      WHERE l.transfer_id=? AND o.id=? AND o.canonical_episode_id=? AND o.status='running' AND o.active_lock_key=o.canonical_episode_id)`,
			transfer, inbox, source.ParentID, source.RemoteID, source.Name, originalPath, del.Pickcode, del.SizeBytes, transfer, transfer, del.OrderID, del.CanonicalEpisodeID)
		if err = requireSingleRow(result, err); err != nil {
			return err
		}
		return del.CheckStorageBinding()
	})
}
