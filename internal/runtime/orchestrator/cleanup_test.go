package orchestrator

import (
	"context"
	"database/sql"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/storage/db"
)

type stubTempCleaner struct {
	rootCID string
	folders []pan115.FolderEntry
	deleted []string
	reads   int
}

func (s *stubTempCleaner) LookupDirID(context.Context, string) (string, error) {
	s.reads++
	return s.rootCID, nil
}
func (s *stubTempCleaner) ListFolders(context.Context, string) (pan115.FolderListing, error) {
	s.reads++
	return pan115.FolderListing{CurrentCID: s.rootCID, Folders: s.folders}, nil
}
func (s *stubTempCleaner) DeleteDir(_ context.Context, dirID string) error {
	s.deleted = append(s.deleted, dirID)
	return nil
}

func TestCleanOrphanTempDirsSafetyBoundaries(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	oldTS := time.Now().Add(-48 * time.Hour).UTC().Format(time.RFC3339)
	newTS := time.Now().Add(-2 * time.Hour).UTC().Format(time.RFC3339)
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, stage, status, failure_code, created_at, updated_at) VALUES ('ord_active', 'tv:1', 'tv:1:S01E01', 'subscription', 'transfer', 'waiting_user', 'unknown_remote', ?, ?)`, oldTS, oldTS); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO transfer_execution(id, transfer_mode, canonical_link_key, source_url, idempotency_key, isolated_dir_path, state, error_code, created_at, updated_at) VALUES
				('tr_old_done', 'share_receive', 'k1', '', 'ik1', '/MediaTemp/_am_job_old_done', 'cleaned', '', ?, ?),
				('tr_old_unk', 'share_receive', 'k2', '', 'ik2', '/MediaTemp/_am_job_old_unk', 'unknown_remote', 'unknown_remote', ?, ?),
				('tr_old_active_link', 'share_receive', 'k3', '', 'ik3', '/MediaTemp/_am_job_linked', 'failed', 'other', ?, ?),
				('tr_recent', 'share_receive', 'k4', '', 'ik4', '/MediaTemp/_am_job_recent', 'cleaned', '', ?, ?)`,
			oldTS, oldTS, oldTS, oldTS, oldTS, oldTS, newTS, newTS); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO order_transfer_link(order_id, transfer_id) VALUES('ord_active', 'tr_old_active_link')`)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	cleaner := &stubTempCleaner{
		rootCID: "100",
		folders: []pan115.FolderEntry{
			{CID: "1", Name: "_am_job_old_done"},
			{CID: "2", Name: "_am_job_old_unk"},
			{CID: "3", Name: "_am_job_linked"},
			{CID: "4", Name: "_am_job_recent"},
			{CID: "5", Name: "_am_job_untracked"},
			{CID: "6", Name: "user_folder"},
		},
	}

	// Shadow mode must be a complete no-op.
	shadow := New(ds, nil, nil, nil, Config{ShadowMode: true})
	shadow.SetDelivery(DeliveryDeps{CloudTempRoot: "/MediaTemp", Storage: cleaner})
	if n, err := shadow.CleanOrphanTempDirs(ctx, 24*time.Hour); err != nil || n != 0 || len(cleaner.deleted) != 0 || cleaner.reads != 0 {
		t.Fatalf("shadow cleaned %d err=%v deleted=%v", n, err, cleaner.deleted)
	}

	// A historical path name is not authority to query or delete a current directory.
	// Even production maintenance must not enumerate this possibly replaced root.
	live := New(ds, nil, nil, nil, Config{ShadowMode: false})
	live.SetDelivery(DeliveryDeps{CloudTempRoot: "/MediaTemp", Storage: cleaner})
	n, err := live.CleanOrphanTempDirs(ctx, 24*time.Hour)
	if err != nil || n != 0 || len(cleaner.deleted) != 0 || cleaner.reads != 0 {
		t.Fatalf("scheduled cleanup touched provider: n=%d err=%v deleted=%v reads=%d", n, err, cleaner.deleted, cleaner.reads)
	}
}
