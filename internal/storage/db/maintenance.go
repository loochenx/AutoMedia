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
// all durable job/order history and consumed import plans. The duration arguments
// remain for compatibility; deleting provenance requires a separate archive protocol.
func (ds *DualStore) PruneRuntime(ctx context.Context, now time.Time, _ int, _ int) (PruneStats, error) {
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
		if res, err := tx.ExecContext(c, `DELETE FROM manual_import_plan WHERE job_id='' AND expires_at < ?`, nowUnix); err != nil {
			return err
		} else {
			stats.ExpiredImportPlans, _ = res.RowsAffected()
		}
		// job_run and order_event are used as durable operation receipts,
		// including manual import, source decisions and correction audits.
		// A terminal status and age alone cannot establish disposability.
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
