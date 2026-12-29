package migration

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"path/filepath"
	"strings"
	"time"

	"automedia/internal/storage/db"
	_ "modernc.org/sqlite"
)

// ShadowReport summarizes a read-only audit or shadow migration from a v6.8 SQLite DB.
type ShadowReport struct {
	V6Path             string   `json:"v6_path"`
	DryRun             bool     `json:"dry_run"`
	V7DataDir          string   `json:"v7_data_dir,omitempty"`
	WorksMigrated      int      `json:"works_migrated"`
	SubscriptionsFound int      `json:"subscriptions_found"`
	SiblingsMigrated   int      `json:"siblings_migrated"`
	SeasonAliasesFound int      `json:"season_aliases_found"`
	CloudDrivesFound   int      `json:"cloud_drives_found"`
	MediaAssetsSeen    int      `json:"media_assets_seen"`
	PathMappingsFound  int      `json:"path_mappings_found"`
	DeadLinksSeeded    int      `json:"dead_links_seeded"`
	CompletedTasksSeen int      `json:"completed_tasks_seen"`
	ActiveTasksSeen    int      `json:"active_tasks_seen"`
	Warnings           []string `json:"warnings"`
}

type v6Sub struct {
	ID            string
	Title         string
	OriginalTitle string
	TMDBID        int
	Season        sql.NullInt64
	Kind          string
	Enabled       bool
	Archived      bool
	BestVersion   bool
	Resolution    sql.NullString
	PosterPath    sql.NullString
	CreatedAt     string
}

type v6Sibling struct {
	ID            string
	TMDBID        int
	MediaKind     string
	SiblingTMDBID int
	Title         string
	FirstAirDate  string
	Marker        string
	State         string
}

type v6CloudDrive struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Kind      string `json:"kind"`
	IsDefault bool   `json:"isDefault"`
	CreatedAt string `json:"createdAt"`
}

type v6PathMap struct {
	DriveID   string
	RuleID    string
	EmbyPath  string
	CloudPath string
}

type v6DeadLink struct {
	ShareHash string
	Reason    string
}

// RunV6ShadowMigration opens the v6.8 SQLite database strictly in read-only mode,
// audits all subscriptions, siblings, cloud drives, path mappings, task counts, and permanent dead links,
// and optionally materializes them into a fresh v7.0 DualStore without touching v6.8.
func RunV6ShadowMigration(ctx context.Context, v6DBPath, v7DataDir string, dryRun bool) (ShadowReport, error) {
	report := ShadowReport{
		V6Path:    v6DBPath,
		DryRun:    dryRun,
		V7DataDir: v7DataDir,
		Warnings:  make([]string, 0),
	}

	roDSN := "file:" + filepath.ToSlash(v6DBPath) + "?mode=ro&_pragma=busy_timeout(5000)"
	src, err := sql.Open("sqlite", roDSN)
	if err != nil {
		return report, fmt.Errorf("open v6 db read-only: %w", err)
	}
	defer src.Close()

	subs, subWarnings, err := readV6Subscriptions(ctx, src)
	if err != nil {
		return report, err
	}
	report.Warnings = append(report.Warnings, subWarnings...)
	report.SubscriptionsFound = len(subs)

	siblings, _ := readV6Siblings(ctx, src)
	report.SiblingsMigrated = len(siblings)

	drives, _ := readV6CloudDrives(ctx, src)
	report.CloudDrivesFound = len(drives)

	_ = src.QueryRowContext(ctx, `SELECT COUNT(*) FROM season_alias`).Scan(&report.SeasonAliasesFound)
	_ = src.QueryRowContext(ctx, `SELECT COUNT(*) FROM media_asset WHERE state = 'present'`).Scan(&report.MediaAssetsSeen)

	pathMaps, err := readV6PathMappings(ctx, src)
	if err == nil {
		report.PathMappingsFound = len(pathMaps)
	}

	deadLinks, err := readV6DeadLinks(ctx, src)
	if err == nil {
		report.DeadLinksSeeded = len(deadLinks)
	}

	completed, active := readV6TaskCounts(ctx, src)
	report.CompletedTasksSeen = completed
	report.ActiveTasksSeen = active

	// Deduplicate works by (media_type, primary_tmdb_id)
	workMap := make(map[string]v6Sub)
	for _, s := range subs {
		if s.TMDBID <= 0 {
			report.Warnings = append(report.Warnings, fmt.Sprintf("subscription %s (%s) missing valid tmdb_id", s.ID, s.Title))
			continue
		}
		mediaType := normalizeMediaType(s.Kind)
		workID := fmt.Sprintf("%s:%d", mediaType, s.TMDBID)
		if _, exists := workMap[workID]; !exists {
			workMap[workID] = s
		}
	}
	report.WorksMigrated = len(workMap)

	if dryRun {
		return report, nil
	}
	if strings.TrimSpace(v7DataDir) == "" {
		return report, fmt.Errorf("v7DataDir is required when dryRun=false")
	}

	ds, err := db.OpenDualStore(ctx, v7DataDir)
	if err != nil {
		return report, fmt.Errorf("open v7 dual store: %w", err)
	}
	defer ds.Close(ctx)

	nowStr := time.Now().UTC().Format(time.RFC3339)

	// 1. Seed core.db: media_work, subscription, tmdb_sibling, and app_config.
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		for workID, w := range workMap {
			mediaType := normalizeMediaType(w.Kind)
			if _, err := tx.ExecContext(ctx,
				`INSERT OR IGNORE INTO media_work (id, media_type, primary_tmdb_id, title, original_title, poster_path, updated_at)
				 VALUES (?, ?, ?, ?, ?, ?, ?)`,
				workID, mediaType, w.TMDBID, w.Title, w.OriginalTitle, w.PosterPath.String, nowStr,
			); err != nil {
				return fmt.Errorf("insert media_work %s: %w", workID, err)
			}
		}

		for _, s := range subs {
			if s.TMDBID <= 0 {
				continue
			}
			workID := fmt.Sprintf("%s:%d", normalizeMediaType(s.Kind), s.TMDBID)
			status := "active"
			if s.Archived {
				status = "archived"
			} else if !s.Enabled {
				status = "paused"
			}
			policyBytes, _ := json.Marshal(map[string]any{
				"resolution": s.Resolution.String,
			})
			var seasonVal any
			if s.Season.Valid && s.Season.Int64 > 0 {
				seasonVal = s.Season.Int64
			}
			autoUpgrade := 0
			if s.BestVersion {
				autoUpgrade = 1
			}
			created := s.CreatedAt
			if created == "" {
				created = nowStr
			}
			if _, err := tx.ExecContext(ctx,
				`INSERT OR REPLACE INTO subscription
				 (id, work_id, season_number, status, quality_policy_json, auto_upgrade, created_at, updated_at)
				 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
				s.ID, workID, seasonVal, status, string(policyBytes), autoUpgrade, created, nowStr,
			); err != nil {
				return fmt.Errorf("insert subscription %s: %w", s.ID, err)
			}
		}

		for _, sib := range siblings {
			ownerWorkID := fmt.Sprintf("%s:%d", normalizeMediaType(sib.MediaKind), sib.TMDBID)
			if _, ok := workMap[ownerWorkID]; !ok {
				continue
			}
			role := "blocked"
			switch sib.State {
			case "duplicate":
				role = "date_ref"
			case "allowed":
				role = "promoted_alias"
			}
			if _, err := tx.ExecContext(ctx,
				`INSERT OR REPLACE INTO tmdb_sibling
				 (id, owner_work_id, sibling_tmdb_id, title, first_air_date, marker, role, created_at, updated_at)
				 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
				sib.ID, ownerWorkID, sib.SiblingTMDBID, sib.Title, sib.FirstAirDate, sib.Marker, role, nowStr, nowStr,
			); err != nil {
				return fmt.Errorf("insert tmdb_sibling %s: %w", sib.ID, err)
			}
		}

		if len(drives) > 0 {
			raw, _ := json.Marshal(drives)
			if _, err := tx.ExecContext(ctx,
				`INSERT OR REPLACE INTO app_config (section, key, value_json, updated_at) VALUES ('cloud_drive', 'v6_imported', ?, ?)`,
				string(raw), nowStr,
			); err != nil {
				return fmt.Errorf("insert cloud drives: %w", err)
			}
		}

		if len(pathMaps) > 0 {
			raw, _ := json.Marshal(pathMaps)
			if _, err := tx.ExecContext(ctx,
				`INSERT OR REPLACE INTO app_config (section, key, value_json, updated_at) VALUES ('path_mapping', 'v6_imported', ?, ?)`,
				string(raw), nowStr,
			); err != nil {
				return fmt.Errorf("insert path mappings: %w", err)
			}
		}
		return nil
	}); err != nil {
		return report, err
	}

	// 2. Seed runtime.db: permanent dead links into link_negative_cache.
	if len(deadLinks) > 0 {
		if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			for _, dl := range deadLinks {
				if _, err := tx.ExecContext(ctx,
					`INSERT OR IGNORE INTO link_negative_cache (canonical_link_key, reason_code, expires_at, created_at)
					 VALUES (?, ?, NULL, ?)`,
					dl.ShareHash, dl.Reason, nowStr,
				); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			return report, err
		}
	}

	return report, nil
}

func readV6Subscriptions(ctx context.Context, src *sql.DB) ([]v6Sub, []string, error) {
	// Try rich v6.8 columns first; fall back to minimal columns for unit tests / older snapshots.
	rows, err := src.QueryContext(ctx,
		`SELECT id, title, COALESCE(original_title, ''), tmdb_id, season, kind, enabled,
		        CASE WHEN archived_at IS NOT NULL AND archived_at != '' THEN 1 ELSE 0 END,
		        COALESCE(best_version, 0), resolution, poster_path, created_at
		 FROM subscription ORDER BY created_at ASC`,
	)
	rich := true
	if err != nil {
		rich = false
		rows, err = src.QueryContext(ctx,
			`SELECT id, title, tmdb_id, season, kind, enabled, created_at FROM subscription ORDER BY created_at ASC`,
		)
		if err != nil {
			return nil, nil, fmt.Errorf("query v6 subscription: %w", err)
		}
	}
	defer rows.Close()

	subs := make([]v6Sub, 0)
	warnings := make([]string, 0)
	for rows.Next() {
		var s v6Sub
		var enabledInt, archivedInt, bestInt int
		var created sql.NullString
		if rich {
			if err := rows.Scan(&s.ID, &s.Title, &s.OriginalTitle, &s.TMDBID, &s.Season, &s.Kind, &enabledInt, &archivedInt, &bestInt, &s.Resolution, &s.PosterPath, &created); err != nil {
				warnings = append(warnings, "skipped malformed subscription row: "+err.Error())
				continue
			}
			s.Archived = archivedInt != 0
			s.BestVersion = bestInt != 0
		} else {
			if err := rows.Scan(&s.ID, &s.Title, &s.TMDBID, &s.Season, &s.Kind, &enabledInt, &created); err != nil {
				warnings = append(warnings, "skipped malformed subscription row: "+err.Error())
				continue
			}
		}
		s.Enabled = enabledInt != 0
		s.CreatedAt = created.String
		subs = append(subs, s)
	}
	return subs, warnings, rows.Err()
}

func readV6Siblings(ctx context.Context, src *sql.DB) ([]v6Sibling, error) {
	rows, err := src.QueryContext(ctx,
		`SELECT id, tmdb_id, COALESCE(media_kind, 'tv'), sibling_tmdb_id, COALESCE(title, ''), COALESCE(first_air_date, ''), COALESCE(marker, ''), COALESCE(state, 'blocked')
		 FROM tmdb_sibling`,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make([]v6Sibling, 0)
	for rows.Next() {
		var s v6Sibling
		if err := rows.Scan(&s.ID, &s.TMDBID, &s.MediaKind, &s.SiblingTMDBID, &s.Title, &s.FirstAirDate, &s.Marker, &s.State); err == nil {
			out = append(out, s)
		}
	}
	return out, rows.Err()
}

func readV6CloudDrives(ctx context.Context, src *sql.DB) ([]v6CloudDrive, error) {
	rows, err := src.QueryContext(ctx, `SELECT id, name, COALESCE(kind, 'pan115'), COALESCE(is_default, 0), COALESCE(created_at, '') FROM cloud_drive_instance`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make([]v6CloudDrive, 0)
	for rows.Next() {
		var d v6CloudDrive
		var def int
		if err := rows.Scan(&d.ID, &d.Name, &d.Kind, &def, &d.CreatedAt); err == nil {
			d.IsDefault = def != 0
			out = append(out, d)
		}
	}
	return out, rows.Err()
}

func readV6PathMappings(ctx context.Context, src *sql.DB) ([]v6PathMap, error) {
	rows, err := src.QueryContext(ctx, `SELECT drive_id, rule_id, emby_path, cloud_path FROM path_mapping`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make([]v6PathMap, 0)
	for rows.Next() {
		var m v6PathMap
		if err := rows.Scan(&m.DriveID, &m.RuleID, &m.EmbyPath, &m.CloudPath); err == nil {
			out = append(out, m)
		}
	}
	return out, rows.Err()
}

func readV6DeadLinks(ctx context.Context, src *sql.DB) ([]v6DeadLink, error) {
	out := make([]v6DeadLink, 0)
	if rows, err := src.QueryContext(ctx,
		`SELECT share_hash, COALESCE(permanent_state, 'share_expired') FROM resource_item WHERE permanent_state IS NOT NULL AND permanent_state != ''`,
	); err == nil {
		defer rows.Close()
		for rows.Next() {
			var d v6DeadLink
			if err := rows.Scan(&d.ShareHash, &d.Reason); err == nil && d.ShareHash != "" {
				out = append(out, d)
			}
		}
	}
	if rows, err := src.QueryContext(ctx,
		`SELECT url_hash, COALESCE(state, 'invalid') FROM resource_link_health WHERE state IN ('expired', 'invalid', 'deleted', 'permanent_invalid')`,
	); err == nil {
		defer rows.Close()
		for rows.Next() {
			var d v6DeadLink
			if err := rows.Scan(&d.ShareHash, &d.Reason); err == nil && d.ShareHash != "" {
				out = append(out, d)
			}
		}
	}
	return out, nil
}

func readV6TaskCounts(ctx context.Context, src *sql.DB) (completed, active int) {
	_ = src.QueryRowContext(ctx, `SELECT COUNT(*) FROM pipeline_task WHERE state = 'completed'`).Scan(&completed)
	_ = src.QueryRowContext(ctx, `SELECT COUNT(*) FROM pipeline_task WHERE state NOT IN ('completed', 'cancelled', 'adopted')`).Scan(&active)
	return completed, active
}

func normalizeMediaType(kind string) string {
	if strings.EqualFold(strings.TrimSpace(kind), "movie") {
		return "movie"
	}
	return "tv"
}
