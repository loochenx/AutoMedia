package db

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// PruneStats reports the number of expired runtime rows removed by PruneRuntime.
type PruneStats struct {
	ExpiredSessions      int64
	ExpiredNegativeCache int64
	ExpiredImportPlans   int64
	PrunedJobs           int64
	PrunedOrderEvents    int64
}

// MaintenanceReport summarizes a periodic DB maintenance run.
type MaintenanceReport struct {
	Prune         PruneStats
	BackupPath    string
	PrunedBackups []string
}

// PruneRuntime deletes expired hot runtime rows in a single transaction while preserving
// active orders, active locks, and unknown_remote records.
func (ds *DualStore) PruneRuntime(ctx context.Context, now time.Time, jobRetentionDays, taskEventRetentionDays int) (PruneStats, error) {
	var stats PruneStats
	if ds == nil || ds.Runtime == nil {
		return stats, ErrClosed
	}
	nowUnix := now.Unix()
	nowISO := now.UTC().Format(time.RFC3339)
	err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if res, err := tx.ExecContext(c, `DELETE FROM console_session WHERE expires_unix < ?`, nowUnix); err != nil {
			return err
		} else {
			stats.ExpiredSessions, _ = res.RowsAffected()
		}
		if res, err := tx.ExecContext(c, `DELETE FROM link_negative_cache WHERE expires_at IS NOT NULL AND expires_at != '' AND expires_at < ?`, nowISO); err != nil {
			return err
		} else {
			stats.ExpiredNegativeCache, _ = res.RowsAffected()
		}
		if res, err := tx.ExecContext(c, `DELETE FROM manual_import_plan WHERE expires_at < ?`, nowUnix); err != nil {
			return err
		} else {
			stats.ExpiredImportPlans, _ = res.RowsAffected()
		}
		if jobRetentionDays > 0 {
			cutoff := now.AddDate(0, 0, -jobRetentionDays).UTC().Format(time.RFC3339)
			if res, err := tx.ExecContext(c, `DELETE FROM job_run WHERE status IN ('succeeded','failed','cancelled') AND updated_at < ?`, cutoff); err != nil {
				return err
			} else {
				stats.PrunedJobs, _ = res.RowsAffected()
			}
		}
		if taskEventRetentionDays > 0 {
			cutoff := now.AddDate(0, 0, -taskEventRetentionDays).UTC().Format(time.RFC3339)
			if res, err := tx.ExecContext(c, `
				DELETE FROM order_event
				WHERE created_at < ?
				  AND order_id NOT IN (
				      SELECT id FROM acquisition_order
				      WHERE status IN ('queued','running','waiting_resource','waiting_user')
				         OR active_lock_key IS NOT NULL
				         OR failure_code = 'unknown_remote'
				  )
			`, cutoff); err != nil {
				return err
			} else {
				stats.PrunedOrderEvents, _ = res.RowsAffected()
			}
		}
		return nil
	})
	return stats, err
}

// RunMaintenance executes TTL pruning, WAL checkpoints on both DBs, and an online core.db backup.
func (ds *DualStore) RunMaintenance(ctx context.Context, backupDir string, now time.Time, keepBackups, jobRetentionDays, taskEventRetentionDays int) (MaintenanceReport, error) {
	var report MaintenanceReport
	var errs []error
	stats, err := ds.PruneRuntime(ctx, now, jobRetentionDays, taskEventRetentionDays)
	report.Prune = stats
	if err != nil {
		errs = append(errs, err)
	}
	if ds != nil && ds.Core != nil {
		if err := ds.Core.Checkpoint(ctx); err != nil {
			errs = append(errs, err)
		}
	}
	if ds != nil && ds.Runtime != nil {
		if err := ds.Runtime.Checkpoint(ctx); err != nil {
			errs = append(errs, err)
		}
	}
	if backupDir != "" {
		backupPath, pruned, err := ds.BackupCore(ctx, backupDir, now, keepBackups)
		report.BackupPath = backupPath
		report.PrunedBackups = pruned
		if err != nil {
			errs = append(errs, err)
		}
	}
	return report, errors.Join(errs...)
}
