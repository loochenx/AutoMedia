package db

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestPruneRuntimeAndRunMaintenance(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	ds, err := OpenDualStore(ctx, dir)
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	oldTS := now.AddDate(0, 0, -45).Format(time.RFC3339)
	newTS := now.AddDate(0, 0, -1).Format(time.RFC3339)
	futureTS := now.AddDate(0, 0, 1).Format(time.RFC3339)
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO console_session(lookup_key, expires_unix) VALUES('exp', ?), ('live', ?)`,
			now.Add(-time.Hour).Unix(), now.Add(time.Hour).Unix()); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO link_negative_cache(canonical_link_key, reason_code, expires_at, created_at) VALUES ('neg_exp', 'dead', ?, ?), ('neg_perm', 'dead', NULL, ?), ('neg_live', 'dead', ?, ?)`,
			oldTS, oldTS, oldTS, futureTS, newTS); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO manual_import_plan(id, actor, run_id, group_id, revision, choice_json, digest, expires_at, retry) VALUES ('plan_exp', 'a', 'r', 'g', 1, '{}', 'd', ?, 0), ('plan_live', 'a', 'r', 'g', 1, '{}', 'd', ?, 0)`,
			now.Add(-time.Hour).Unix(), now.Add(time.Hour).Unix()); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO job_run(id, job_kind, lane, status, created_at, updated_at) VALUES ('job_old_done', 'reconcile', 'unattended', 'succeeded', ?, ?), ('job_new_done', 'reconcile', 'unattended', 'succeeded', ?, ?), ('job_old_run', 'reconcile', 'unattended', 'running', ?, ?)`,
			oldTS, oldTS, newTS, newTS, oldTS, oldTS); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO manual_import_plan(id,actor,run_id,group_id,revision,choice_json,digest,expires_at,retry,job_id)
            VALUES ('plan_used','a','r','g',1,'{}','d',?,0,'job_old_done')`, now.Add(-time.Hour).Unix()); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, stage, status, failure_code, created_at, updated_at) VALUES ('ord_done', 'tv:1', 'tv:1:S01E01', 'subscription', 'deliver', 'succeeded', '', ?, ?), ('ord_unk', 'tv:1', 'tv:1:S01E02', 'subscription', 'transfer', 'waiting_user', 'unknown_remote', ?, ?)`,
			oldTS, oldTS, oldTS, oldTS); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO order_event(order_id, canonical_episode_id, stage, event_type, summary, created_at) VALUES ('ord_done', 'tv:1:S01E01', 'deliver', 'ok', 'old done', ?), ('ord_unk', 'tv:1:S01E02', 'transfer', 'unk', 'must keep', ?)`,
			oldTS, oldTS)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	backupDir := filepath.Join(dir, "backups")
	// Seed 8 old backups so RunMaintenance leaves 7 newest total after adding 1.
	if err := os.MkdirAll(backupDir, 0o755); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 8; i++ {
		name := BackupFilename(now.AddDate(0, 0, -20+i))
		if err := os.WriteFile(filepath.Join(backupDir, name), []byte("stub"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Link(filepath.Join(backupDir, name), backupOwnershipPath(backupDir, name)); err != nil {
			t.Fatal(err)
		}
	}

	report, err := ds.RunMaintenance(ctx, backupDir, now, 7, 30, 30)
	if err != nil {
		t.Fatalf("RunMaintenance failed: %v", err)
	}
	if report.Prune.ExpiredSessions != 1 || report.Prune.ExpiredNegativeCache != 1 || report.Prune.ExpiredImportPlans != 1 || report.Prune.PrunedJobs != 0 || report.Prune.PrunedOrderEvents != 0 {
		t.Fatalf("unexpected prune stats: %+v", report.Prune)
	}
	if len(report.PrunedBackups) != 2 {
		t.Fatalf("expected 2 pruned backups (8+1-7=2), got %v", report.PrunedBackups)
	}
	if _, err := os.Stat(report.BackupPath); err != nil {
		t.Fatalf("expected backup file at %s: %v", report.BackupPath, err)
	}
	var cnt int
	_ = ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM order_event WHERE order_id='ord_unk'`).Scan(&cnt)
	if cnt != 1 {
		t.Fatalf("unknown_remote order_event must be preserved, got %d", cnt)
	}
	_ = ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM job_run WHERE id='job_old_run'`).Scan(&cnt)
	if cnt != 1 {
		t.Fatalf("running job must be preserved, got %d", cnt)
	}
	for _, q := range []string{
		"SELECT COUNT(*) FROM job_run WHERE id='job_old_done'",
		"SELECT COUNT(*) FROM manual_import_plan WHERE id='plan_used' AND job_id='job_old_done'",
		"SELECT COUNT(*) FROM order_event WHERE order_id='ord_done'",
	} {
		if e := ds.Runtime.ReadDB().QueryRow(q).Scan(&cnt); e != nil || cnt != 1 {
			t.Fatalf("lost durable receipt: %s (%d %v)", q, cnt, e)
		}
	}

	_ = ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM link_negative_cache WHERE canonical_link_key='neg_perm'`).Scan(&cnt)
	if cnt != 1 {
		t.Fatalf("permanent negative cache must be preserved, got %d", cnt)
	}
}
