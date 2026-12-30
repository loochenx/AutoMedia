// Package catalogrecovery restores *visibility*, never authorization to transfer.
// Source: explicit native, dated v6 subscription metadata. No file paths, URLs,
// account information, provider requests or state transitions are involved.
package catalogrecovery

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"time"

	"automedia/internal/pipeline"
	"automedia/internal/storage/schema"
	_ "modernc.org/sqlite"
)

type Episode struct {
	Sub, Work, Title, Air, Created string
	Season, Number                 int
}
type Coordinate struct {
	SubscriptionID, WorkID string
	Season, Episode        int
	AirDate                string
}
type Report struct {
	Missing                                        []Coordinate `json:"missing,omitempty"`
	Eligible, CatalogOnly, DatedInventory, Skipped int
	DryRun                                         bool
}

var ErrNoCatalog = errors.New("v6 episode metadata schema unavailable; no recovery performed")

func OpenSnapshot(ctx context.Context, path, mode string) (*sql.DB, error) {
	p, e := filepath.Abs(path)
	if e != nil {
		return nil, e
	}
	u := url.URL{Scheme: "file", Path: p}
	q := u.Query()
	q.Set("mode", mode)
	// Only offline, consolidated snapshots qualify. immutable=1 avoids
	// creating WAL/SHM sidecars, but would ignore uncheckpointed frames.
	for _, suffix := range []string{"-wal", "-journal"} {
		info, err := os.Stat(p + suffix)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		if err == nil && info.Size() != 0 {
			return nil, errors.New("检测到未合并的 WAL/事务日志；请使用 SQLite Backup 生成的离线一致副本")
		}
	}
	if mode == "ro" {
		q.Set("immutable", "1")
	}
	q.Add("_pragma", "busy_timeout(5000)")
	u.RawQuery = q.Encode()
	d, e := sql.Open("sqlite", u.String())
	if e != nil {
		return nil, e
	}
	if e = d.PingContext(ctx); e != nil {
		d.Close()
		return nil, e
	}
	return d, nil
}

// Read requires an exact native TMDB identity. Cross-series mappings and
// conflicting or withdrawn evidence are deliberately not inferred.
func Read(ctx context.Context, source *sql.DB, now time.Time) ([]Episode, error) {
	var n int
	if err := source.QueryRowContext(ctx, `SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN
 ('tmdb_episode_cache','tmdb_subscription_schedule','episode_external_series','episode_series','episode_external_alias','episode_identity','subscription')`).Scan(&n); err != nil {
		return nil, err
	}
	if n != 7 {
		return nil, ErrNoCatalog
	}
	cutoff := schema.CanonicalCreationTime(now.UTC().Format(time.RFC3339Nano))
	if cutoff == "" {
		return nil, errors.New("缺少明确的备份时间")
	}
	// Critical timestamps exist throughout supported v6.8. Additional
	// identity timestamps are fenced when available (older synthetic fixtures
	// may contain only their identity relations).
	optional := []struct{ table, column, alias string }{
		{"episode_series", "created_at", "es"}, {"episode_series", "updated_at", "es"},
		{"episode_external_series", "created_at", "x"},
	}
	identityTimeSQL := ""
	for _, f := range optional {
		var n int
		if err := source.QueryRowContext(ctx, "SELECT count(*) FROM pragma_table_info(?) WHERE name=?", f.table, f.column).Scan(&n); err != nil {
			return nil, err
		}
		if n > 0 {
			identityTimeSQL += " AND am_creation_utc(CAST(" + f.alias + "." + f.column + " AS TEXT))<=(SELECT cutoff FROM capture)"
		}
	}
	// The optional identity schema columns are present in real v6.8. Never
	// trust an identity revision made after the declared snapshot capture.
	if n, err := hasColumn(ctx, source, "episode_external_series", "evidence_kind"); err != nil {
		return nil, err
	} else if n {
		identityTimeSQL += " AND x.evidence_kind='native'"
	}
	aliasTimes := ""
	if n, err := hasColumn(ctx, source, "episode_external_alias", "updated_at"); err != nil {
		return nil, err
	} else if n {
		aliasTimes += " OR coalesce(am_creation_utc(CAST(a.updated_at AS TEXT))<=(SELECT cutoff FROM capture),0)=0"
	}
	identityTimes := ""
	if n, err := hasColumn(ctx, source, "episode_identity", "created_at"); err != nil {
		return nil, err
	} else if n {
		identityTimes += " AND am_creation_utc(CAST(i.created_at AS TEXT))<=(SELECT cutoff FROM capture)"
	}
	rows, err := source.QueryContext(ctx, `WITH capture(cutoff) AS(VALUES(?)) SELECT s.id, 'tv:'||s.tmdb_id, e.season,e.episode,e.air_date,min(coalesce(e.title,'')),CAST(s.created_at AS TEXT)
 FROM subscription s JOIN tmdb_episode_cache e ON e.tmdb_id=s.tmdb_id
 JOIN episode_external_series x ON x.tmdb_id=s.tmdb_id
 JOIN episode_series es ON es.id=x.series_id AND es.primary_tmdb_id=s.tmdb_id
 LEFT JOIN tmdb_subscription_schedule sc ON sc.tmdb_id=s.tmdb_id
 WHERE s.kind='tv' AND s.enabled=1 AND coalesce(s.archived_at,'')='' AND s.reconcile_token IS NULL
 AND am_creation_utc(CAST(s.created_at AS TEXT))<=(SELECT cutoff FROM capture) AND am_creation_utc(CAST(e.fetched_at AS TEXT))<=(SELECT cutoff FROM capture)
 AND e.season>0 AND e.episode>=max(1,coalesce(s.start_episode,1))
 AND (e.season=s.season OR (s.season IS NULL AND (sc.tmdb_id IS NOT NULL AND am_creation_utc(CAST(sc.fetched_at AS TEXT))<=(SELECT cutoff FROM capture) AND json_valid(sc.season_counts_json) AND EXISTS
    (SELECT 1 FROM json_each(sc.season_counts_json) WHERE key=cast(e.season AS text)))))
 AND NOT EXISTS (SELECT 1 FROM episode_external_series other WHERE other.tmdb_id=s.tmdb_id AND other.series_id!=es.id)
 AND (SELECT count(DISTINCT a.episode_id) FROM episode_external_alias a WHERE a.tmdb_id=s.tmdb_id AND a.season=e.season AND a.episode=e.episode)<=1
 AND e.air_date IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tmdb_episode_cache alt WHERE alt.tmdb_id=e.tmdb_id AND alt.season=e.season AND alt.episode=e.episode AND alt.air_date IS NOT e.air_date)
 AND NOT EXISTS (
   SELECT 1 FROM episode_external_alias a WHERE a.tmdb_id=s.tmdb_id AND a.season=e.season AND a.episode=e.episode
   AND (a.state!='active' OR NOT EXISTS (SELECT 1 FROM episode_identity i
     WHERE i.id=a.episode_id AND i.series_id=es.id AND i.kind='main'`+identityTimes+`) `+aliasTimes+` OR EXISTS(SELECT 1 FROM episode_external_alias b WHERE b.episode_id=a.episode_id
    AND b.tmdb_id=s.tmdb_id AND b.state='active' AND (b.season!=e.season OR b.episode!=e.episode))))
  `+identityTimeSQL+` GROUP BY s.id,s.tmdb_id,e.season,e.episode,e.air_date,s.created_at ORDER BY s.id,e.season,e.episode`, cutoff)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	today := now.In(time.FixedZone("UTC+8", 8*3600)).Format(time.DateOnly)
	var result []Episode
	for rows.Next() {
		var e Episode
		if err := rows.Scan(&e.Sub, &e.Work, &e.Season, &e.Number, &e.Air, &e.Title, &e.Created); err != nil {
			return nil, err
		}
		if _, err := time.Parse(time.DateOnly, e.Air); err == nil && e.Air >= "0001-01-01" && e.Air <= today {
			result = append(result, e)
		}
	}
	return result, rows.Err()
}

// The v6 Python parse_iso helper explicitly interprets naive datetime values
// as UTC. The Go migration may either copy them unchanged or serialize a
// SQLite DATETIME as RFC3339Nano. Match instants, not string formatting.
// Reject date-only values, timezone names, invalid offsets, truncated precision
// and unknown-offset -00:00, rather than guessing creation identity.
func hasColumn(ctx context.Context, d *sql.DB, table, column string) (bool, error) {
	var n int
	err := d.QueryRowContext(ctx, "SELECT count(*) FROM pragma_table_info(?) WHERE name=?", table, column).Scan(&n)
	return n > 0, err
}
func sameCreationInstant(src, dst string) bool {
	a, b := schema.CanonicalCreationTime(src), schema.CanonicalCreationTime(dst)
	return a != "" && a == b
}

// Project checks current destination identity/scope before inserting only
// missing catalog metadata. Never changes a canonical episode, asset or order.
func Project(ctx context.Context, tx *sql.Tx, eps []Episode, dry bool) (Report, error) {
	r := Report{Eligible: len(eps), DryRun: dry}
	var table bool
	if err := tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name='migration_episode_evidence')").Scan(&table); err != nil {
		return r, err
	}
	if !dry && !table {
		return r, fmt.Errorf("target catalog schema unavailable")
	}
	for _, e := range eps {
		var destinationCreated string
		var present bool
		err := tx.QueryRowContext(ctx, `SELECT CAST(s.created_at AS TEXT),EXISTS(SELECT 1 FROM media_episode m JOIN media_asset a
 ON a.episode_id=m.id AND a.work_id=m.work_id AND a.status='active'
 WHERE m.work_id=w.id AND m.season_number=? AND m.episode_number=?) FROM subscription s JOIN media_work w ON w.id=s.work_id
 WHERE s.id=? AND w.id=? AND w.id='tv:'||w.primary_tmdb_id AND w.media_type='tv' AND s.status='active'
 AND json_valid(s.quality_policy_json) AND (s.season_number IS NULL OR s.season_number=?) AND ?>=`+pipeline.ScopeStartSQL+`
 AND NOT EXISTS(SELECT 1 FROM work_external_anchor a WHERE a.provider='tmdb_alias' AND a.external_id=cast(w.primary_tmdb_id AS text) AND a.primary_work_id!=w.id AND a.state='active')`, e.Season, e.Number, e.Sub, e.Work, e.Season, e.Number).Scan(&destinationCreated, &present)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return r, err
		}
		eligible := err == nil && sameCreationInstant(e.Created, destinationCreated)
		destinationCreated = schema.CanonicalCreationTime(destinationCreated)
		if eligible && table {
			var exists bool
			err = tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM migration_episode_evidence WHERE subscription_id=? AND am_creation_utc(subscription_created)=? AND work_id=? AND season_number=? AND episode_number=?)`, e.Sub, destinationCreated, e.Work, e.Season, e.Number).Scan(&exists)
			if err != nil {
				return r, err
			}
			eligible = !exists
		}
		if !eligible {
			r.Skipped++
			continue
		}
		if !dry {
			if _, err = tx.ExecContext(ctx, `INSERT INTO migration_episode_evidence (subscription_id,subscription_created,work_id,season_number,episode_number,air_date,title,hold) VALUES(?,?,?,?,?,?,?,?)`, e.Sub, destinationCreated, e.Work, e.Season, e.Number, e.Air, e.Title, !present); err != nil {
				return r, err
			}
		}
		if present {
			r.DatedInventory++
		} else {
			r.CatalogOnly++
			r.Missing = append(r.Missing, Coordinate{e.Sub, e.Work, e.Season, e.Number, e.Air})
		}
	}
	return r, nil
}

// Existing repairs only core.db; unlike full shadow migration this never
// opens runtime.db or replays config, subscriptions, assets or task histories.
func Existing(ctx context.Context, v6, dir string, dry bool, captured time.Time) (Report, error) {
	if captured.IsZero() || captured.After(time.Now()) {
		return Report{}, errors.New("需要已知且非未来的备份时间")
	}
	path := filepath.Join(dir, "core.db")
	a, e := os.Stat(v6)
	if e != nil {
		return Report{}, e
	}
	b, e := os.Stat(path)
	if e != nil {
		return Report{}, e
	}
	if os.SameFile(a, b) {
		return Report{}, errors.New("source and target must differ")
	}
	src, e := OpenSnapshot(ctx, v6, "ro")
	if e != nil {
		return Report{}, e
	}
	defer src.Close()
	episodes, e := Read(ctx, src, captured)
	if e != nil {
		return Report{}, e
	}
	mode := "ro"
	if !dry {
		mode = "rw"
	}
	dst, e := OpenSnapshot(ctx, path, mode)
	if e != nil {
		return Report{}, e
	}
	defer dst.Close()
	tx, e := dst.BeginTx(ctx, nil)
	if e != nil {
		return Report{}, e
	}
	defer tx.Rollback()
	if !dry {
		if _, e = tx.ExecContext(ctx, schema.HistoryCatalog+"\n"+schema.HistoryHold); e != nil {
			return Report{}, e
		}
	}
	r, e := Project(ctx, tx, episodes, dry)
	if e != nil {
		return Report{}, e
	}
	if e = tx.Commit(); e != nil {
		return Report{}, e
	}
	return r, nil
}
