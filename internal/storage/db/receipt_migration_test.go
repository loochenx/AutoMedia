package db

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"

	"automedia/internal/storage/schema"
)

func TestAssetReceiptSchemaUpgradeDoesNotClaimOldAssets(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	old, err := sql.Open("sqlite", filepath.Join(dir, "core.db"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = old.Exec(schema.CoreV1); err != nil {
		t.Fatal(err)
	}
	if _, err = old.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',1,'fixture','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','w',1,1);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,provider_meta_json,created_at,updated_at)
 VALUES('asset','w','e','f','/file','/file.strm','{"ownership":"system","order_id":"o","transfer_id":"t"}','x','x')`); err != nil {
		t.Fatal(err)
	}
	if err = old.Close(); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ {
		s, err := OpenDualStore(ctx, dir)
		if err != nil {
			t.Fatal(err)
		}
		var receipts, assets int
		var integrity string
		err = s.Core.ReadDB().QueryRow(`SELECT (SELECT COUNT(*) FROM asset_delivery_receipt),(SELECT COUNT(*) FROM media_asset)`).Scan(&receipts, &assets)
		if err != nil || receipts != 0 || assets != 1 {
			t.Fatal("legacy data changed", i, receipts, assets, err)
		}
		if err = s.Core.ReadDB().QueryRow("PRAGMA integrity_check").Scan(&integrity); err != nil || integrity != "ok" {
			t.Fatal(err, integrity)
		}
		if err = s.Close(ctx); err != nil {
			t.Fatal(err)
		}
	}
}
