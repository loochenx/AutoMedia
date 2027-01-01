package migration

import (
	"automedia/internal/catalogrecovery"
	"automedia/internal/settings"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"automedia/internal/storage/db"
	"automedia/internal/storage/schema"
	_ "modernc.org/sqlite"
)

var (
	reAssetTMDB = regexp.MustCompile(`\{tmdb-(\d+)\}`)
	reAssetEp   = regexp.MustCompile(`(?i)S(\d{1,2})E(\d{1,4})`)
)

// ShadowReport summarizes a read-only audit or shadow migration from a v6.8 SQLite DB.
type ShadowReport struct {
	V6Path             string   `json:"v6_path"`
	DryRun             bool     `json:"dry_run"`
	V7DataDir          string   `json:"v7_data_dir,omitempty"`
	CatalogOnlyAdded   int      `json:"historical_missing_added"`
	DatedInventory     int      `json:"historical_inventory_dates_added"`
	WorksMigrated      int      `json:"works_migrated"`
	SubscriptionsFound int      `json:"subscriptions_found"`
	SiblingsMigrated   int      `json:"siblings_migrated"`
	SeasonAliasesFound int      `json:"season_aliases_found"`
	CloudDrivesFound   int      `json:"cloud_drives_found"`
	MediaAssetsSeen    int      `json:"media_assets_seen"`
	AssetsMigrated     int      `json:"assets_migrated"`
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
	StartEpisode  int
	Season        sql.NullInt64
	Kind          string
	Enabled       bool
	Archived      bool
	BestVersion   bool
	Resolution    sql.NullString
	PosterPath    sql.NullString
	Year          int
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

type v6PresentAsset struct {
	Remote  string
	ID      string
	Path    string
	TMDBID  int
	Season  int
	Episode int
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
// audits all subscriptions, siblings, cloud drives, media assets, path mappings, task counts, and permanent dead links,
// and optionally materializes them into a fresh v7.0 DualStore without touching v6.8.
func RunV6ShadowMigration(ctx context.Context, v6DBPath, v7DataDir string, dryRun bool) (ShadowReport, error) {
	return ImportV6(ctx, v6DBPath, v7DataDir, dryRun, nil)
}

// ImportV6 optionally validates signed paths on an offline media mount.
// Without the mount the original inventory remains readable but it cannot
// authorize a cloud write using a local STRM as the remote video.
func ImportV6(ctx context.Context, v6DBPath, v7DataDir string, dryRun bool, media *MediaPaths) (ShadowReport, error) {
	return ImportV6At(ctx, v6DBPath, v7DataDir, dryRun, media, time.Time{})
}

// ImportV6At uses the supplied source capture cutoff, never the clock of a later repair.
// Old call sites without a known snapshot timestamp can still migrate core assets but
// must use an explicit offline catalog-only preview to recover historical schedules.
func ImportV6At(ctx context.Context, v6DBPath, v7DataDir string, dryRun bool, media *MediaPaths, captured time.Time) (ShadowReport, error) {
	report := ShadowReport{
		V6Path:    v6DBPath,
		DryRun:    dryRun,
		V7DataDir: v7DataDir,
		Warnings:  make([]string, 0),
	}

	// A full import may write settings, cloud accounts, subscriptions and assets.
	// Never use it as a substitute for a scoped repair on an existing store.
	if !dryRun {
		for _, name := range []string{"core.db", "runtime.db"} {
			if _, e := os.Lstat(filepath.Join(v7DataDir, name)); e == nil {
				return report, fmt.Errorf("目标已存在 %s；已有实例只能用 --catalog-only --missing-only 恢复历史目录", name)
			} else if !errors.Is(e, os.ErrNotExist) {
				return report, e
			}
		}
	}
	roDSN := "file:" + filepath.ToSlash(v6DBPath) + "?mode=ro&_pragma=busy_timeout(5000)"
	var src *sql.DB
	var err error
	if !captured.IsZero() {
		src, err = catalogrecovery.OpenSnapshot(ctx, v6DBPath, "ro")
	} else {
		src, err = sql.Open("sqlite", roDSN)
	}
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

	catalogYears := readV6CatalogYears(ctx, src)
	for i := range subs {
		if subs[i].Year == 0 {
			if y, ok := catalogYears[subs[i].TMDBID]; ok {
				subs[i].Year = y
			}
		}
	}

	siblings, _ := readV6Siblings(ctx, src)
	report.SiblingsMigrated = len(siblings)

	drives, _ := readV6CloudDrives(ctx, src)
	report.CloudDrivesFound = len(drives)

	_ = src.QueryRowContext(ctx, `SELECT COUNT(*) FROM season_alias`).Scan(&report.SeasonAliasesFound)

	presentAssets := readV6PresentAssets(ctx, src)
	report.MediaAssetsSeen = len(presentAssets)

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

	// Deduplicate works by (media_type, primary_tmdb_id) and index by tmdb_id for asset attachment.
	workMap := make(map[string]v6Sub)
	workByTMDB := make(map[int]string)
	for _, s := range subs {
		if s.TMDBID <= 0 {
			report.Warnings = append(report.Warnings, fmt.Sprintf("subscription %s (%s) missing valid tmdb_id", s.ID, s.Title))
			continue
		}
		mediaType := normalizeMediaType(s.Kind)
		workID := fmt.Sprintf("%s:%d", mediaType, s.TMDBID)
		if _, exists := workMap[workID]; !exists {
			workMap[workID] = s
			workByTMDB[s.TMDBID] = workID
		}
	}
	report.WorksMigrated = len(workMap)

	// Filter assets belonging to migrated works.
	matchedAssets := make([]v6PresentAsset, 0)
	for _, a := range presentAssets {
		if _, ok := workByTMDB[a.TMDBID]; ok {
			matchedAssets = append(matchedAssets, a)
		}
	}
	report.AssetsMigrated = len(matchedAssets)
	if len(matchedAssets) > 0 {
		if media == nil {
			report.Warnings = append(report.Warnings, "未提供媒体目录，历史 STRM 尚未核实云端路径")
		} else if err := media.verify(matchedAssets); err != nil {
			return report, err
		}
	}
	categories := map[string]string{}
	if rows, err := src.QueryContext(ctx, `SELECT id,category FROM subscription WHERE category IN ('电影','剧集','动漫','综艺')`); err == nil {
		for rows.Next() {
			var id, category string
			if err := rows.Scan(&id, &category); err != nil {
				rows.Close()
				return report, err
			}
			categories[id] = category
		}
		rows.Close()
		if err := rows.Err(); err != nil {
			return report, err
		}
	}

	var episodes []catalogrecovery.Episode
	if !captured.IsZero() {
		if captured.After(time.Now()) {
			return report, fmt.Errorf("备份时间不能在未来")
		}
		var readErr error
		episodes, readErr = catalogrecovery.Read(ctx, src, captured)
		if errors.Is(readErr, catalogrecovery.ErrNoCatalog) {
			report.Warnings = append(report.Warnings, readErr.Error())
		} else if readErr != nil {
			return report, readErr
		}
	} else {
		report.Warnings = append(report.Warnings, "未提供快照时间：未导入历史播出目录，可独立运行 --catalog-only 核验")
	}
	if !dryRun && strings.TrimSpace(v7DataDir) == "" {
		return report, fmt.Errorf("v7DataDir is required when dryRun=false")
	}

	var ds *db.DualStore
	if !dryRun {
		ds, err = db.OpenDualStore(ctx, v7DataDir)
		if err != nil {
			return report, fmt.Errorf("open v7 dual store: %w", err)
		}
		defer ds.Close(ctx)
	}
	nowStr := time.Now().UTC().Format(time.RFC3339)

	// 1. Seed core.db: media_work, subscription, tmdb_sibling, media_episode, media_asset, and app_config.
	seedCore := func(ctx context.Context, tx *sql.Tx) error {
		if e := settings.CheckVersionRestoreIdleTx(ctx, tx); e != nil {
			return e
		}

		for workID, w := range workMap {
			mediaType := normalizeMediaType(w.Kind)
			var yearVal any
			if w.Year > 0 {
				yearVal = w.Year
			}
			if _, err := tx.ExecContext(ctx,
				`INSERT OR IGNORE INTO media_work (id, media_type, primary_tmdb_id, title, original_title, year, poster_path, updated_at)
				 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
				workID, mediaType, w.TMDBID, w.Title, w.OriginalTitle, yearVal, w.PosterPath.String, nowStr,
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
				"category":   categories[s.ID], "start_episode": max(1, s.StartEpisode),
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

		for _, a := range matchedAssets {
			workID := workByTMDB[a.TMDBID]
			epID := fmt.Sprintf("%s:S%02dE%02d", workID, a.Season, a.Episode)
			if _, err := tx.ExecContext(ctx,
				`INSERT OR IGNORE INTO media_episode (id, work_id, season_number, episode_number, title)
				 VALUES (?, ?, ?, ?, ?)`,
				epID, workID, a.Season, a.Episode, fmt.Sprintf("第 %d 集", a.Episode),
			); err != nil {
				return fmt.Errorf("insert media_episode %s: %w", epID, err)
			}
			if _, err := tx.ExecContext(ctx,
				`INSERT OR IGNORE INTO media_asset (id, work_id, episode_id, provider, remote_id, remote_path, strm_path, status, created_at, updated_at)
				 VALUES (?, ?, ?, 'pan115', ?, ?, ?, 'active', ?, ?)`,
				a.ID, workID, epID, a.ID, a.Remote, a.Path, nowStr, nowStr,
			); err != nil {
				return fmt.Errorf("insert media_asset %s: %w", a.ID, err)
			}
		}

		rec, err := catalogrecovery.Project(ctx, tx, episodes, false)
		if err != nil {
			return err
		}
		report.CatalogOnlyAdded = rec.CatalogOnly
		report.DatedInventory = rec.DatedInventory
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
	}
	if dryRun {
		if len(episodes) == 0 {
			return report, nil
		}
		preview, err := sql.Open("sqlite", ":memory:")
		if err != nil {
			return report, err
		}
		defer preview.Close()
		if _, err = preview.ExecContext(ctx, schema.CoreV1+"\n"+schema.HistoryCatalog+"\n"+schema.HistoryHold); err != nil {
			return report, err
		}
		tx, err := preview.BeginTx(ctx, nil)
		if err != nil {
			return report, err
		}
		defer tx.Rollback()
		err = seedCore(ctx, tx)
		return report, err
	}
	if err := ds.Core.Write(ctx, seedCore); err != nil {
		return report, err
	}
	// Preview history may only come from an explicitly captured cold source.
	// Existing runtime copies are handled by the separate offline importer.
	if !captured.IsZero() {
		history, err := CollectManualHistory(ctx, src)
		if err != nil {
			return report, err
		}
		if len(history) > 0 {
			if err = ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { return ApplyManualHistory(c, tx, history) }); err != nil {
				return report, err
			}
		}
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

func parseYear(dateStr string) int {
	s := strings.TrimSpace(dateStr)
	if len(s) < 4 {
		return 0
	}
	y, err := strconv.Atoi(s[:4])
	if err != nil || y < 1900 || y > 2100 {
		return 0
	}
	return y
}

func readV6CatalogYears(ctx context.Context, src *sql.DB) map[int]int {
	out := make(map[int]int)
	rows, err := src.QueryContext(ctx, `SELECT tmdb_id, COALESCE(first_air_date, release_date, '') FROM catalog_media`)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var tid int
		var dt string
		if rows.Scan(&tid, &dt) == nil && tid > 0 {
			if y := parseYear(dt); y > 0 {
				out[tid] = y
			}
		}
	}
	return out
}

func readV6PresentAssets(ctx context.Context, src *sql.DB) []v6PresentAsset {
	out := make([]v6PresentAsset, 0)
	rows, err := src.QueryContext(ctx, `SELECT id, path FROM media_asset WHERE state = 'present'`)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var id, p string
		if rows.Scan(&id, &p) != nil {
			continue
		}
		m := reAssetTMDB.FindStringSubmatch(p)
		if len(m) < 2 {
			continue
		}
		tid, err := strconv.Atoi(m[1])
		if err != nil || tid <= 0 {
			continue
		}
		season, episode := 0, 0
		if em := reAssetEp.FindStringSubmatch(p); len(em) >= 3 {
			season, _ = strconv.Atoi(em[1])
			episode, _ = strconv.Atoi(em[2])
		}
		out = append(out, v6PresentAsset{
			ID:      id,
			Path:    p,
			TMDBID:  tid,
			Season:  season,
			Episode: episode,
		})
	}
	return out
}

func readV6Subscriptions(ctx context.Context, src *sql.DB) ([]v6Sub, []string, error) {
	starts := map[string]int{}
	var hasStart int
	if err := src.QueryRowContext(ctx, "SELECT count(*) FROM pragma_table_info('subscription') WHERE name='start_episode'").Scan(&hasStart); err != nil {
		return nil, nil, err
	}
	if hasStart > 0 {
		bounds, e := src.QueryContext(ctx, "SELECT id,max(1,coalesce(start_episode,1)) FROM subscription")
		if e != nil {
			return nil, nil, e
		}
		for bounds.Next() {
			var id string
			var start int
			if e = bounds.Scan(&id, &start); e != nil {
				bounds.Close()
				return nil, nil, e
			}
			starts[id] = start
		}
		e = bounds.Err()
		bounds.Close()
		if e != nil {
			return nil, nil, e
		}
	}

	rows, err := src.QueryContext(ctx,
		`SELECT id, title, COALESCE(original_title, ''), tmdb_id, season, kind, enabled,
		        CASE WHEN archived_at IS NOT NULL AND archived_at != '' THEN 1 ELSE 0 END,
		        COALESCE(best_version, 0), resolution, poster_path,
		        COALESCE(first_air_date, release_date, ''), created_at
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
		var dateStr string
		var created sql.NullString
		if rich {
			if err := rows.Scan(&s.ID, &s.Title, &s.OriginalTitle, &s.TMDBID, &s.Season, &s.Kind, &enabledInt, &archivedInt, &bestInt, &s.Resolution, &s.PosterPath, &dateStr, &created); err != nil {
				warnings = append(warnings, "skipped malformed subscription row: "+err.Error())
				continue
			}
			s.Archived = archivedInt != 0
			s.BestVersion = bestInt != 0
			s.Year = parseYear(dateStr)
		} else {
			if err := rows.Scan(&s.ID, &s.Title, &s.TMDBID, &s.Season, &s.Kind, &enabledInt, &created); err != nil {
				warnings = append(warnings, "skipped malformed subscription row: "+err.Error())
				continue
			}
		}
		s.StartEpisode = starts[s.ID]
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
