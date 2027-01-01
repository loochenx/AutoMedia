// Package resourcehealth reads local observations. It never probes a provider.
// Keys deliberately match the v7 persisted exact share URL (including a code/query);
// a different link, account login failure, or ambiguous legacy hash is not evidence.
package resourcehealth

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

const Dead = "permanent_invalid"
const active = "expires_at IS NULL OR julianday(expires_at) IS NULL OR julianday(expires_at) > julianday('now')"
const activeState = "CASE WHEN " + active + " THEN 'permanent_invalid' ELSE 'unchecked' END"

// StateExpr is for a SELECT over discovered_resource. An expired entry overrides
// its older denormalized dead label. No entry preserves explicit legacy marks.
const StateExpr = "COALESCE((SELECT CASE WHEN " + active + " THEN 'permanent_invalid' WHEN discovered_resource.link_state='permanent_invalid' THEN 'unchecked' ELSE discovered_resource.link_state END FROM link_negative_cache WHERE canonical_link_key=discovered_resource.share_url),(SELECT 'permanent_invalid' FROM discovered_resource legacy WHERE legacy.work_id=discovered_resource.work_id AND legacy.share_url=discovered_resource.share_url AND legacy.link_state='permanent_invalid' LIMIT 1),discovered_resource.link_state)"

type Reader interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func IsDead(ctx context.Context, q Reader, link, workID string) (bool, error) {
	link = strings.TrimSpace(link)
	var state string
	err := q.QueryRowContext(ctx, "SELECT COALESCE((SELECT "+activeState+" FROM link_negative_cache WHERE canonical_link_key=?),(SELECT 'permanent_invalid' FROM discovered_resource WHERE work_id=? AND share_url=? AND link_state='permanent_invalid' LIMIT 1),'unchecked')", link, workID, link).Scan(&state)
	return state == Dead, err
}
func MarkDead(ctx context.Context, tx *sql.Tx, link, reason string) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO link_negative_cache (canonical_link_key,reason_code,expires_at,created_at) VALUES(?,?,NULL,?) ON CONFLICT(canonical_link_key) DO UPDATE SET reason_code=excluded.reason_code,expires_at=NULL,created_at=excluded.created_at`, link, reason, time.Now().UTC().Format(time.RFC3339Nano))
	if err != nil {
		return err
	}
	_, err = tx.ExecContext(ctx, "UPDATE discovered_resource SET link_state='permanent_invalid' WHERE share_url=?", link)
	return err
}

// Version fences a recheck against a newer observation of the same share.
type Version struct {
	Reason, Created string
	Expires         sql.NullString
}

func Snapshot(ctx context.Context, q Reader, link string) (v Version, err error) {
	err = q.QueryRowContext(ctx, "SELECT reason_code,created_at,expires_at FROM link_negative_cache WHERE canonical_link_key=?", link).Scan(&v.Reason, &v.Created, &v.Expires)
	if errors.Is(err, sql.ErrNoRows) {
		err = nil
	}
	return
}

// Observe only accepts a result after the caller matched its exact requested URL.
// A negative is global to that exact share, never to a drive, channel, or work.
// Only an explicit, fresh, single-resource recheck can undo a prior rejection.
func Observe(ctx context.Context, tx *sql.Tx, link, id, state string, cacheHit bool, before *Version) (string, error) {
	v, err := Snapshot(ctx, tx, link)
	if err != nil {
		return "", err
	}
	var old string
	err = tx.QueryRowContext(ctx, "SELECT "+StateExpr+" FROM discovered_resource WHERE id=? AND share_url=?", id, link).Scan(&old)
	if err != nil {
		return "", err
	}
	switch strings.ToLower(strings.TrimSpace(state)) {
	case "bad", "invalid", "dead":
		if err := MarkDead(ctx, tx, link, "pansou_dead"); err != nil {
			return "", err
		}
		state = Dead
	case "ok", "valid", "available":
		if old == Dead {
			if before == nil || cacheHit || v != *before {
				return old, nil
			}
			if _, err := tx.ExecContext(ctx, "UPDATE discovered_resource SET link_state='available' WHERE share_url=?", link); err != nil {
				return "", err
			}
			if _, err := tx.ExecContext(ctx, "DELETE FROM link_negative_cache WHERE canonical_link_key=?", link); err != nil {
				return "", err
			}
		}
		state = "available"
	case "locked", "uncertain":
		if old == Dead {
			return old, nil
		}
		state = "suspected"
	default:
		if old == Dead {
			return old, nil
		}
		state = "unchecked"
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	_, err = tx.ExecContext(ctx, "UPDATE discovered_resource SET link_state=?, checked_at=?, updated_at=? WHERE id=? AND share_url=?", state, now, now, id, link)
	return state, err
}

// DeadSet takes bounded, indexed read snapshots for discovery rather than
// opening a query for each search hit. It is not a submission permit: a worker
// must read the live fact again before dispatch and at the receive boundary.
func DeadSet(ctx context.Context, q *sql.DB, workID string, links []string) (map[string]bool, error) {
	out := make(map[string]bool)
	for len(links) > 0 {
		n := min(200, len(links))
		raw, e := json.Marshal(links[:n])
		if e != nil {
			return nil, e
		}
		links = links[n:]
		rows, e := q.QueryContext(ctx, `WITH keys AS (
 SELECT value AS link FROM json_each(?)
 ) SELECT keys.link FROM keys WHERE COALESCE(
 (SELECT `+activeState+` FROM link_negative_cache WHERE canonical_link_key=keys.link),
 (SELECT 'permanent_invalid' FROM discovered_resource WHERE work_id=? AND share_url=keys.link AND link_state='permanent_invalid' LIMIT 1),'unchecked')='permanent_invalid'`, string(raw), workID)
		if e != nil {
			return nil, e
		}
		for rows.Next() {
			var key string
			if e = rows.Scan(&key); e != nil {
				rows.Close()
				return nil, e
			}
			out[key] = true
		}
		if e = rows.Err(); e != nil {
			rows.Close()
			return nil, e
		}
		if e = rows.Close(); e != nil {
			return nil, e
		}
	}
	return out, nil
}
