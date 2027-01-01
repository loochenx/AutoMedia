package orchestrator

import (
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"context"
	"database/sql"
	"strings"
	"testing"
)

// Ordinary acquisition shares the same root-wide fence as the user-reviewed
// one-leaf import. An unfinished local mutation never grants remote authority.
func TestOrdinaryDeliveryPendingLocalMutation(t *testing.T) {
	for _, state := range []string{"moving", "restoring", "review", "version-executing", "version-review"} {
		t.Run(state, func(t *testing.T) {
			o, f := setupDelivery(t)
			root := o.getDelivery().Executor.DeliveryPaths().LocalSTRMRoot
			write := func(q string, args ...any) {
				t.Helper()
				if e := o.store.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q, args...); return e }); e != nil {
					t.Fatal(e)
				}
			}
			if strings.HasPrefix(state, "version-") {
				write(`INSERT INTO asset_restore_operation(id,actor,principal,root,path,old_asset,current_asset,manifest,digest,state,expiry,updated) VALUES('rest','u','owner',?,?,'old','current','{}',?,?,1,1)`, root, root+"/unwritten.strm", strings.Repeat("d", 64), strings.TrimPrefix(state, "version-"))
			} else {
				write(`INSERT INTO strm_quarantine(id,actor,principal,root,path,manifest,digest,state,expiry,updated) VALUES('q','u','owner',?,?,'{}','x',?,1,1)`, root, root+"/unwritten.strm", state)
			}
			_ = runReview(t, o, reviewShare)
			var intents, receipts int
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution").Scan(&intents); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&receipts); err != nil {
				t.Fatal(err)
			}
			if intents != 0 || receipts != 0 || len(f.acquiredURLs) != 0 || len(f.movedFiles) != 0 {
				t.Fatal("unresolved local operation admitted external work")
			}
			if strings.HasPrefix(state, "version-") {
				write("UPDATE asset_restore_operation SET state='not_executed' WHERE id='rest'")
			} else {
				write("UPDATE strm_quarantine SET state='rejected' WHERE id='q'")
			}
			if err := runReview(t, o, reviewShare); err != nil {
				t.Fatal(err)
			}
			if len(f.acquiredURLs) != 1 || len(f.movedFiles) != 1 {
				t.Fatal("reconciled operation left stale delivery gate")
			}
		})
	}
}

func TestLocalAdoptReadyClosesOnlyExactReceiptAndManifest(t *testing.T) {
	o, _ := setupDelivery(t)
	ctx := t.Context()
	d := pipeline.DeliveredEpisode{OrderID: "order", CanonicalEpisodeID: "tv:1:S01E01", RemoteID: "file", Pickcode: "pc", SizeBytes: 100, FormalCloudPath: "/Media/f.mkv", LocalSTRMPath: "/nas/f.strm", STRMDigest: strings.Repeat("a", 64)}
	runtimeWrite := func(q string, args ...any) {
		t.Helper()
		if err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(c, q, args...); return err }); err != nil {
			t.Fatal(err)
		}
	}
	runtimeWrite(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,lane,stage,status,active_lock_key,created_at,updated_at)
	 VALUES('order','tv:1','tv:1:S01E01','subscription','sub','express','organize','running','tv:1:S01E01','x','x');
	 INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,isolated_dir_cid,state,received_files_json,created_at,updated_at)
	 VALUES('tr','local_adopt','inbox:confirmed','','inbox:confirmed','/Temp/人工入库','77','ready','[{"id":"different"}]','x','x');
	 INSERT INTO order_transfer_link VALUES('order','tr')`)
	ledger := NewSQLiteIntentStore(o.store)
	source := storage.RemoteFile{Provider: "pan115", RemoteID: "file", ParentID: "77", Name: "f.mkv", Path: "/f.mkv", SizeBytes: 100, ProviderMeta: map[string]string{"pickcode": "pc"}}
	state := func() string {
		var s string
		if e := o.store.Runtime.ReadDB().QueryRow("SELECT state FROM transfer_execution WHERE id='tr'").Scan(&s); e != nil {
			t.Fatal(e)
		}
		return s
	}
	if e := ledger.closeLocalAdopt(ctx, "tr", "/Temp/人工入库", "account", source, d); e == nil || state() != "ready" {
		t.Fatal("closed without receipt")
	}
	// Actual immutable synthetic receipt bound to the order and provider leaf.
	if err := o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES('asset','tv:1','tv:1:S01E01','pan115','file','/Media/f.mkv','/nas/f.strm','active','x','x')`)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(c, `INSERT INTO asset_delivery_receipt(asset_id,work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest,created_at) VALUES('asset','tv:1','tv:1:S01E01','order','tr','pan115','account','file','/Media/f.mkv','/nas/f.strm',?,'x')`, d.STRMDigest)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if e := ledger.closeLocalAdopt(ctx, "tr", "/Temp/人工入库", "account", source, d); e == nil || state() != "ready" {
		t.Fatal("closed mismatched manifest")
	}
	runtimeWrite(`UPDATE transfer_execution SET received_files_json='[{"id":"file","name":"f.mkv","path":"/f.mkv","sizeBytes":100,"pickcode":"pc","isDir":false,"state":"received"}]' WHERE id='tr'`)
	if e := ledger.closeLocalAdopt(ctx, "tr", "/Temp/人工入库", "wrong", source, d); e == nil || state() != "ready" {
		t.Fatal("closed for wrong account")
	}
	runtimeWrite("UPDATE transfer_execution SET state='unknown_remote' WHERE id='tr'")
	if e := ledger.closeLocalAdopt(ctx, "tr", "/Temp/人工入库", "account", source, d); e == nil || state() != "unknown_remote" {
		t.Fatal("closed unknown transfer")
	}
	// Fixture-only transition back to separately prove the valid rule.
	runtimeWrite("UPDATE transfer_execution SET state='ready' WHERE id='tr'")
	if e := ledger.closeLocalAdopt(ctx, "tr", "/Temp/人工入库", "account", source, d); e != nil || state() != "cleaned" {
		t.Fatal("exact finished local adopt not settled", e, state())
	}
}
