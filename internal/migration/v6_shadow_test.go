package migration

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"

	"automedia/internal/storage/db"
	_ "modernc.org/sqlite"
)

func TestRunV6ShadowMigrationReadOnlyAndApply(t *testing.T) {
	ctx := context.Background()
	tmp := t.TempDir()
	v6Path := filepath.Join(tmp, "automedia_v6.db")

	// Create a synthetic v6.8 SQLite database.
	v6, err := sql.Open("sqlite", "file:"+filepath.ToSlash(v6Path))
	if err != nil {
		t.Fatalf("open synthetic v6 db: %v", err)
	}
	ddl := `
	CREATE TABLE subscription (
		id TEXT PRIMARY KEY, title TEXT NOT NULL, tmdb_id INTEGER NOT NULL,
		season INTEGER, kind TEXT NOT NULL, enabled BOOLEAN NOT NULL DEFAULT 1, created_at TEXT NOT NULL
	);
	CREATE TABLE path_mapping (
		drive_id TEXT NOT NULL, rule_id TEXT NOT NULL, emby_path TEXT NOT NULL, cloud_path TEXT NOT NULL
	);
	CREATE TABLE resource_item (
		id TEXT PRIMARY KEY, share_hash TEXT NOT NULL, permanent_state TEXT
	);
	CREATE TABLE pipeline_task (
		id TEXT PRIMARY KEY, state TEXT NOT NULL
	);
	INSERT INTO subscription VALUES ('sub-1', '逆天邪神', 235920, 1, 'tv', 1, '2026-01-01T00:00:00Z');
	INSERT INTO subscription VALUES ('sub-2', '逆天邪神', 235920, 2, 'tv', 1, '2026-04-16T00:00:00Z');
	INSERT INTO subscription VALUES ('sub-3', '流浪地球2', 842675, NULL, 'movie', 0, '2026-02-01T00:00:00Z');
	INSERT INTO path_mapping VALUES ('d1', 'r1', '/media/动漫', '/CloudDrive/动漫');
	INSERT INTO resource_item VALUES ('res-1', 'hash_dead_115', 'share_expired');
	INSERT INTO pipeline_task VALUES ('t1', 'completed');
	INSERT INTO pipeline_task VALUES ('t2', 'searching');
	`
	if _, err := v6.ExecContext(ctx, ddl); err != nil {
		t.Fatalf("seed v6 db: %v", err)
	}
	_ = v6.Close()

	// 1. Dry-run shadow audit.
	dryReport, err := RunV6ShadowMigration(ctx, v6Path, "", true)
	if err != nil {
		t.Fatalf("dry-run failed: %v", err)
	}
	if dryReport.WorksMigrated != 2 || dryReport.SubscriptionsFound != 3 || dryReport.DeadLinksSeeded != 1 {
		t.Fatalf("unexpected dry-run report: %+v", dryReport)
	}
	if dryReport.CompletedTasksSeen != 1 || dryReport.ActiveTasksSeen != 1 {
		t.Fatalf("unexpected task counts: %+v", dryReport)
	}

	// 2. Materialize into isolated v7 dual-store directory.
	v7Dir := filepath.Join(tmp, "v7_shadow")
	applyReport, err := RunV6ShadowMigration(ctx, v6Path, v7Dir, false)
	if err != nil {
		t.Fatalf("apply shadow migration failed: %v", err)
	}
	if applyReport.WorksMigrated != 2 || applyReport.PathMappingsFound != 1 {
		t.Fatalf("unexpected apply report: %+v", applyReport)
	}

	// Verify v7 core.db and runtime.db contents.
	ds, err := db.OpenDualStore(ctx, v7Dir)
	if err != nil {
		t.Fatalf("reopen v7 dual store: %v", err)
	}
	defer ds.Close(ctx)

	var workCount, subCount, deadCount int
	_ = ds.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM media_work`).Scan(&workCount)
	_ = ds.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM subscription`).Scan(&subCount)
	_ = ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM link_negative_cache`).Scan(&deadCount)
	if workCount != 2 || subCount != 3 || deadCount != 1 {
		t.Fatalf("expected (works=2, subs=3, dead=1), got (%d, %d, %d)", workCount, subCount, deadCount)
	}
}
