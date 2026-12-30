// The operator repair and the full shadow migration are deliberately separate.
// Only this file is used by --catalog-only. Its only mutation is an explicitly
// approved INSERT with hold=1; no DDL, backfill, jobs, assets or provider I/O.
package catalogrecovery

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	"automedia/internal/storage/schema"
)

type MissingManifestRow struct {
	Subscription       string `json:"subscription_id"`
	Created            string `json:"subscription_created_utc"`
	Work               string `json:"work_id"`
	Season             int    `json:"season"`
	Episode            int    `json:"episode"`
	CurrentEpisodeID   string `json:"current_episode_id"`
	CurrentAirDate     string `json:"current_air_date"`
	SubscriptionSeason *int64 `json:"subscription_season"`
	Start              int    `json:"subscription_start_episode"`
	Air                string `json:"air_date"`
	Title              string `json:"episode_title"`
}
type MissingManifest struct {
	Format       string               `json:"format"`
	SourceSHA256 string               `json:"v6_snapshot_sha256"`
	Cutoff       string               `json:"backup_cutoff_utc"`
	Rows         []MissingManifestRow `json:"missing_only"`
}

func (m MissingManifest) Bytes() ([]byte, error) {
	raw, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return nil, err
	}
	return append(raw, '\n'), nil
}

type MissingOptions struct {
	Expected       int
	Approved       []byte // exact reviewed manifest bytes, not just a count or file path
	ApprovedSHA256 string // approved digest pinned separately by the operator
}
type MissingReport struct {
	Manifest        MissingManifest `json:"manifest"`
	ManifestSHA256  string          `json:"manifest_sha256"`
	Eligible        int             `json:"source_eligible"`
	ActiveSkipped   int             `json:"active_skipped"`
	WouldInsert     int             `json:"planned_inserts"`
	Inserted        int             `json:"inserted"`
	AlreadyRestored int             `json:"already_restored"`
	DryRun          bool            `json:"dry_run"`
}

func digest(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }
func fileDigest(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err = io.Copy(h, f); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}
func (o MissingOptions) validate(dry bool) error {
	if o.Expected < 1 {
		return errors.New("必须指定独立核准的缺集记录数")
	}
	if len(o.Approved) == 0 && o.ApprovedSHA256 == "" && dry {
		return nil
	}
	if len(o.Approved) == 0 || digest(o.Approved) != o.ApprovedSHA256 {
		return errors.New("缺少已核准的清单与 SHA-256，或文件摘要不匹配")
	}
	return nil
}

// ExistingMissing must be run against quiescent, consolidated databases.
// Rebuild the complete missing candidate set before the first insert. A
// deferred SQLite transaction cannot promote a stale read snapshot to a write:
// a concurrent modification aborts, never silently changing what is committed.
func ExistingMissing(ctx context.Context, v6, dir string, dry bool, captured time.Time, opts MissingOptions) (MissingReport, error) {
	if err := opts.validate(dry); err != nil {
		return MissingReport{}, err
	}
	if captured.IsZero() || captured.After(time.Now()) {
		return MissingReport{}, errors.New("需要已知且非未来的备份时间")
	}
	path := filepath.Join(dir, "core.db")
	a, err := os.Stat(v6)
	if err != nil {
		return MissingReport{}, err
	}
	b, err := os.Stat(path)
	if err != nil {
		return MissingReport{}, err
	}
	if os.SameFile(a, b) {
		return MissingReport{}, errors.New("source and target must differ")
	}
	src, err := OpenSnapshot(ctx, v6, "ro")
	if err != nil {
		return MissingReport{}, err
	}
	defer src.Close()
	checksum, err := fileDigest(v6)
	if err != nil {
		return MissingReport{}, err
	}
	eps, err := Read(ctx, src, captured)
	if err != nil {
		return MissingReport{}, err
	}
	mode := "ro"
	if !dry {
		mode = "rw"
	}
	dst, err := OpenSnapshot(ctx, path, mode)
	if err != nil {
		return MissingReport{}, err
	}
	defer dst.Close()
	tx, err := dst.BeginTx(ctx, nil)
	if err != nil {
		return MissingReport{}, err
	}
	defer tx.Rollback()
	r, err := repairMissing(ctx, tx, eps, dry, captured, checksum, opts)
	if err != nil {
		return MissingReport{}, err
	}
	if err = tx.Commit(); err != nil {
		return MissingReport{}, err
	}
	return r, nil
}
func repairMissing(ctx context.Context, tx *sql.Tx, eps []Episode, dry bool, cutoff time.Time, sum string, opts MissingOptions) (MissingReport, error) {
	r := MissingReport{DryRun: dry, Eligible: len(eps), Manifest: MissingManifest{Format: "automedia/missing-only/v1", SourceSHA256: sum, Cutoff: schema.CanonicalCreationTime(cutoff.UTC().Format(time.RFC3339Nano))}}
	var table bool
	if err := tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name='migration_episode_evidence')").Scan(&table); err != nil {
		return r, err
	}
	if !table && !dry {
		return r, errors.New("缺少历史目录表；请先按发布流程升级，不在修复时建表")
	}
	type target struct {
		work            string
		season, episode int
	}
	seen := map[target]bool{}
	var pending []MissingManifestRow
	for _, e := range eps {
		scope, eligible, err := currentScope(ctx, tx, e)
		if err != nil {
			return r, err
		}
		if !eligible {
			continue
		}
		if scope.conflictingAsset {
			return r, errors.New("有活跃资产关联此分集但作品不符；未执行")
		}
		if scope.present {
			r.ActiveSkipped++
			continue
		}
		// A known native date takes precedence in the UI. A differing
		// (including future or malformed) date is not proof of an aired gap.
		// The empty string is the explicit unknown native date.
		if scope.episodeAir != "" && scope.episodeAir != e.Air {
			return r, errors.New("当前分集播出日与历史证据不符；未执行")
		}
		key := target{e.Work, e.Season, e.Number}
		if seen[key] {
			return r, errors.New("清单含重复作品季集；未执行")
		}
		seen[key] = true
		row := MissingManifestRow{Subscription: e.Sub, Created: scope.created, Work: e.Work, Season: e.Season, Episode: e.Number, CurrentEpisodeID: scope.episodeID, CurrentAirDate: scope.episodeAir, Start: scope.start, Air: e.Air, Title: e.Title}
		if scope.season.Valid {
			s := scope.season.Int64
			row.SubscriptionSeason = &s
		}
		r.Manifest.Rows = append(r.Manifest.Rows, row)
		if table {
			var n, exact int
			err = tx.QueryRowContext(ctx, `SELECT count(*),count(CASE WHEN am_creation_utc(subscription_created)=? AND air_date=? AND title=? AND hold=1 THEN 1 END)
FROM migration_episode_evidence WHERE subscription_id=? AND work_id=? AND season_number=? AND episode_number=?`, row.Created, row.Air, row.Title, row.Subscription, row.Work, row.Season, row.Episode).Scan(&n, &exact)
			if err != nil {
				return r, err
			}
			if n == 1 && exact == 1 {
				r.AlreadyRestored++
				continue
			}
			if n != 0 {
				return r, errors.New("已有历史记录与该缺集证据不一致；未执行")
			}
		}
		pending = append(pending, row)
	}
	if len(r.Manifest.Rows) != opts.Expected {
		return r, fmt.Errorf("缺集清单数量不符：预期 %d，实际 %d；未执行", opts.Expected, len(r.Manifest.Rows))
	}
	raw, err := r.Manifest.Bytes()
	if err != nil {
		return r, err
	}
	r.ManifestSHA256 = digest(raw)
	if err = opts.validate(dry); err != nil {
		return r, err
	}
	if len(opts.Approved) > 0 && !bytes.Equal(raw, opts.Approved) {
		return r, errors.New("重新核验的缺集清单与已核准版本不一致；未执行")
	}
	r.WouldInsert = len(pending)
	if dry {
		return r, nil
	}
	var before, after int64
	if err = tx.QueryRowContext(ctx, "SELECT total_changes()").Scan(&before); err != nil {
		return r, err
	}
	for _, v := range pending {
		result, err := tx.ExecContext(ctx, `INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,title,hold) VALUES(?,?,?,?,?,?,?,1)`, v.Subscription, v.Created, v.Work, v.Season, v.Episode, v.Air, v.Title)
		if err != nil {
			return r, err
		}
		n, err := result.RowsAffected()
		if err != nil {
			return r, err
		}
		if n != 1 {
			return r, errors.New("单项目录写入与核准数量不符；回滚")
		}
		r.Inserted++
	}
	if err = tx.QueryRowContext(ctx, "SELECT total_changes()").Scan(&after); err != nil {
		return r, err
	}
	if after-before != int64(len(pending)) {
		return r, errors.New("检测到核准清单以外的数据库变更；回滚")
	}
	return r, nil
}
