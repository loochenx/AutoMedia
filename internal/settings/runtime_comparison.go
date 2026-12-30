package settings

import (
	"context"
	"database/sql"
	"encoding/json"
	"sort"
)

// EffectiveDiffKeys compares what runtime consumers actually receive, not
// source/state metadata. Persisting the implicit default is still a real
// desired-state revision but needs no service restart.
func (s Snapshot) EffectiveDiffKeys(other Snapshot) []string {
	var keys []string
	for k := range fields {
		a, b := s.effective(k), other.effective(k)
		if k == "embyMediaRoot" {
			a, b = s.String(k), other.String(k)
		}
		if a != b {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	return keys
}

// CheckTelegramClearPairTx also accepts a matching empty pair so an explicit
// logout can remove an orphaned legacy session. Callers use this only for an
// existing row, in the same transaction as its deletion. Save/restore require
// the stricter nonempty identity guard.
func CheckTelegramClearPairTx(ctx context.Context, tx *sql.Tx, effective Snapshot) error {
	if tx == nil || effective.Revision < 1 {
		return ErrUninitialized
	}
	st, done, err := load(ctx, tx)
	if err != nil {
		return safeErr(err)
	}
	if !done {
		return ErrUninitialized
	}
	if !sameTelegramPair(effective, st) {
		return ErrConflict
	}
	return nil
}

// ValidateDiagnosticValue reuses durable endpoint validation without a write
// (a diagnostic must not update desired state or contact any provider).
func ValidateDiagnosticValue(key, value string) error {
	switch key {
	case "pansouAPIAddress", "tmdbAPIBaseURL", "httpProxy":
	default:
		return ErrInvalid
	}
	return ValidateScalar(key, value)
}

// ValidateScalar checks a current (not legacy) value without persisting it.
func ValidateScalar(key string, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return ErrInvalid
	}
	_, err = decode(key, raw, false)
	return err
}
