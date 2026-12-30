package offline

import (
	"automedia/internal/settings"
	"context"
	"database/sql"
	"encoding/json"
	"math"
	"strings"
)

// Only hashes and redacted counts are retained beyond the local transaction.
// The private copy cannot be reopened; a fresh invocation rehearses anew.
type committedProof struct {
	receipt Receipt
	post    string
}

func afterDigest(ctx context.Context, tx *sql.Tx, snap settings.Snapshot, keys []string, rec Receipt) (string, error) {
	after := rec.Before
	if rec.Scalars > 0 {
		if after == math.MaxInt64 {
			return "", ErrGuard
		}
		after++
	}
	if rec.After != after || snap.Revision != after {
		return "", ErrGuard
	}
	fields := snap.Public()
	images := make(map[string]string, len(keys))
	scalars, drafts := 0, 0
	for _, key := range keys {
		if kind, _, found := strings.Cut(key, ":"); found {
			if !knownKind(kind) {
				return "", ErrGuard
			}
			var raw []byte
			if err := tx.QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section=? AND key=?", draftSection, key).Scan(&raw); err != nil {
				return "", ErrGuard
			}
			var d staged
			if strict(raw, &d) != nil || d.Kind != kind || d.Kind+":"+sum([]byte(d.SourceID)) != key || d.ManifestSHA256 != rec.ManifestSHA256 {
				return "", ErrGuard
			}
			images[key] = sum(raw)
			drafts++
		} else {
			f, ok := fields[key]
			if !ok || f.State != "stored" || f.Source != settings.SourceV6 || f.Sensitive || !f.Supported {
				return "", ErrGuard
			}
			raw, e := json.Marshal(f)
			if e != nil {
				return "", ErrGuard
			}
			images[key] = sum(raw)
			scalars++
		}
	}
	if rec.Scalars != scalars || rec.Drafts != drafts {
		return "", ErrGuard
	}
	b, e := json.Marshal(images)
	if e != nil {
		return "", ErrGuard
	}
	return sum(b), nil
}
