package orchestrator

import (
	"context"
	"database/sql"
	"path"
	"regexp"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
)

var isolatedJobDirRe = regexp.MustCompile(`^_am_job_[A-Za-z0-9_-]+$`)

type tempDirCleaner interface {
	LookupDirID(ctx context.Context, remotePath string) (string, error)
	ListFolders(ctx context.Context, cid string) (pan115.FolderListing, error)
	DeleteDir(ctx context.Context, dirID string) error
}

// CleanOrphanTempDirs removes only aged, terminal, explicitly recorded _am_job_* directories
// under CloudTempRoot. Untracked, active, recent, or unknown_remote directories are never deleted.
func (o *Orchestrator) CleanOrphanTempDirs(ctx context.Context, maxAge time.Duration) (int, error) {
	if o == nil || o.cfg.ShadowMode || o.store == nil || o.store.Runtime == nil {
		return 0, nil
	}
	deps := o.getDelivery()
	tempRoot := strings.TrimRight(strings.TrimSpace(deps.CloudTempRoot), "/")
	if tempRoot == "" || tempRoot == "/" {
		return 0, nil
	}
	cleaner, ok := deps.Storage.(tempDirCleaner)
	if !ok || cleaner == nil {
		return 0, nil
	}
	tempCID, err := cleaner.LookupDirID(ctx, tempRoot)
	if err != nil || tempCID == "" {
		return 0, err
	}
	listing, err := cleaner.ListFolders(ctx, tempCID)
	if err != nil {
		return 0, err
	}
	cutoff := time.Now().Add(-maxAge).UTC()
	deleted := 0
	for _, folder := range listing.Folders {
		if !isolatedJobDirRe.MatchString(folder.Name) || folder.CID == "" {
			continue
		}
		fullPath := path.Join(tempRoot, folder.Name)
		var state, errCode, updatedAt string
		var activeLinked int
		qErr := o.store.Runtime.ReadDB().QueryRowContext(ctx, `
			SELECT t.state, t.error_code, t.updated_at,
			       (SELECT COUNT(*) FROM order_transfer_link l
			        JOIN acquisition_order o ON o.id = l.order_id
			        WHERE l.transfer_id = t.id
			          AND (o.status IN ('queued','running','waiting_resource','waiting_user')
			               OR o.active_lock_key IS NOT NULL
			               OR o.failure_code = 'unknown_remote'))
			FROM transfer_execution t
			WHERE t.isolated_dir_path = ?
			ORDER BY t.updated_at DESC
			LIMIT 1
		`, fullPath).Scan(&state, &errCode, &updatedAt, &activeLinked)
		if qErr == sql.ErrNoRows {
			continue
		}
		if qErr != nil {
			return deleted, qErr
		}
		if activeLinked > 0 || errCode == "unknown_remote" {
			continue
		}
		if state != "cleaned" && state != "failed" && state != "cancelled" {
			continue
		}
		ts, ok := parseMaintenanceTime(updatedAt)
		if !ok || !ts.Before(cutoff) {
			continue
		}
		if err := cleaner.DeleteDir(ctx, folder.CID); err != nil {
			return deleted, err
		}
		deleted++
	}
	return deleted, nil
}

func parseMaintenanceTime(raw string) (time.Time, bool) {
	raw = strings.TrimSpace(raw)
	if t, err := time.Parse(time.RFC3339Nano, raw); err == nil {
		return t, true
	}
	if t, err := time.Parse(time.RFC3339, raw); err == nil {
		return t, true
	}
	return time.Time{}, false
}
