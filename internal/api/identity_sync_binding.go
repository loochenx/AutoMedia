package api

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strconv"
)

// Native TMDB coordinates are always written to the requested TV record. The
// alias relationship may authorize viewing the member beside its primary, but
// must never cause the member's episode list to overwrite the primary list.
type identitySyncBinding struct {
	NativeExists                     bool
	AnchorID, PrimaryWorkID, Updated string
	Revision                         int
}
type identitySyncQueries interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func readIdentitySyncBinding(c context.Context, q identitySyncQueries, id int) (identitySyncBinding, error) {
	var b identitySyncBinding
	native := fmt.Sprintf("tv:%d", id)
	var work, kind string
	var tid int
	err := q.QueryRowContext(c, `SELECT id,media_type,primary_tmdb_id FROM media_work WHERE id=? OR primary_tmdb_id=? LIMIT 1`, native, id).Scan(&work, &kind, &tid)
	if err == nil {
		if work != native || kind != "tv" || tid != id {
			return b, tmdbSyncBindingError
		}
		b.NativeExists = true
	} else if !errors.Is(err, sql.ErrNoRows) {
		return b, err
	}
	var count int
	if err = q.QueryRowContext(c, `SELECT count(*) FROM media_work WHERE id=? OR primary_tmdb_id=?`, native, id).Scan(&count); err != nil {
		return b, err
	}
	if count > 1 {
		return b, tmdbSyncBindingError
	}
	// Numeric equivalent aliases with noncanonical formatting are conflicts,
	// not an opportunity to guess a binding. Existing canonical aliases must
	// have exactly one valid TV principal, distinct from the native member.
	rows, err := q.QueryContext(c, `SELECT a.id,a.primary_work_id,a.external_id,a.revision,a.updated_at,w.media_type,w.primary_tmdb_id
  FROM work_external_anchor a LEFT JOIN media_work w ON w.id=a.primary_work_id
  WHERE a.provider='tmdb_alias' AND a.state='active' AND trim(a.external_id)<>'' AND trim(a.external_id) NOT GLOB '*[^0-9]*' AND CAST(trim(a.external_id) AS INTEGER)=?`, id)
	if err != nil {
		return b, err
	}
	var ext, pKind string
	var primary int
	for rows.Next() {
		if b.AnchorID != "" {
			rows.Close()
			return b, tmdbSyncBindingError
		}
		if err := rows.Scan(&b.AnchorID, &b.PrimaryWorkID, &ext, &b.Revision, &b.Updated, &pKind, &primary); err != nil {
			rows.Close()
			return b, err
		}
		if ext != strconv.Itoa(id) || b.AnchorID == "" || b.Revision <= 0 || primary <= 0 || primary == id || pKind != "tv" || b.PrimaryWorkID != fmt.Sprintf("tv:%d", primary) {
			rows.Close()
			return b, tmdbSyncBindingError
		}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return b, err
	}
	rows.Close()
	if b.AnchorID != "" {
		var ambiguous bool
		err := q.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM work_external_anchor WHERE provider='tmdb_alias' AND state='active' AND
  (primary_work_id=? OR (trim(external_id)<>'' AND trim(external_id) NOT GLOB '*[^0-9]*' AND CAST(trim(external_id) AS INTEGER)=?)))`, native, primary).Scan(&ambiguous)
		if err != nil {
			return b, err
		}
		if ambiguous {
			return b, tmdbSyncBindingError
		}
	}
	return b, nil
}

var tmdbSyncBindingError = errors.New("TMDB 原生作品或别名归属存在冲突，请先核对编号")
