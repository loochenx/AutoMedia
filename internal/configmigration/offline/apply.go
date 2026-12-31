package offline

import (
	"automedia/internal/configmigration"
	"automedia/internal/settings"
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"sort"
	"time"
)

const draftSection = "v6_recovery_disabled_drafts"
const receiptSection = "v6_recovery_copy_receipts"

type Receipt struct {
	PlanID         string `json:"planId"`
	ManifestSHA256 string `json:"manifestDigest"`
	Instance       string `json:"targetInstance"`
	Selection      string `json:"selectionDigest"`
	Before         int64  `json:"beforeRevision"`
	After          int64  `json:"afterRevision"`
	Scalars        int    `json:"scalarCount"`
	Drafts         int    `json:"disabledDraftCount"`
	Already        bool   `json:"alreadyApplied,omitempty"`
}
type staged struct {
	Kind                      string `json:"kind"`
	SourceID                  string `json:"sourceId"`
	Peer                      string `json:"peer,omitempty"`
	SourceKind                string `json:"sourceKind,omitempty"`
	Trust                     int    `json:"trust,omitempty"`
	EverySeconds              int    `json:"everySeconds,omitempty"`
	Cron                      string `json:"cron,omitempty"`
	Zone                      string `json:"zone,omitempty"`
	LegacyScheduleNeedsReview bool   `json:"legacyScheduleNeedsReview,omitempty"`
	// The source pointer plus manifest can recover private labels later. Never
	// store display names, full URLs, credentials or enabled/next-run state here.
	ManifestSHA256 string `json:"manifestDigest"`
}

func (c *Copy) target(ctx context.Context, tx *sql.Tx) (configmigration.Target, error) {
	m := c.manifest
	t := configmigration.Target{Instance: m.V7Instance, Complete: true, ScheduleZone: m.V7Zone, PeerIDs: map[string]bool{}, BoundRoots: map[string]bool{}, Collections: map[string]map[string]configmigration.Origin{}, UncertainCollections: map[string]bool{}}
	for _, g := range groupNames {
		t.Collections[g] = map[string]configmigration.Origin{}
		t.UncertainCollections[g] = !m.VerifiedCollections[g]
		for _, id := range m.Tombstones[g] {
			t.Collections[g][id] = configmigration.Cleared
		}
	}
	for _, k := range m.VerifiedRoots {
		t.BoundRoots[k] = true
	}
	// Read only primary keys and peer identity, never a live session/owner value,
	// full feed endpoint, access hash, cursor or unrelated config.
	rows, e := tx.QueryContext(ctx, `SELECT section,key,CASE
 WHEN section='telegram_channels' AND json_valid(value_json) THEN COALESCE(json_extract(value_json,'$.channelId'),'') ELSE '' END
 FROM app_config WHERE section IN ('telegram_channels','external_sources','operation_schedule','inventory_schedule')`)
	if e != nil {
		return t, ErrGuard
	}
	for rows.Next() {
		var g, k, peer string
		if e := rows.Scan(&g, &k, &peer); e != nil {
			rows.Close()
			return t, ErrGuard
		}
		if t.Collections[g][k] == configmigration.Cleared {
			rows.Close()
			return t, ErrGuard
		}
		t.Collections[g][k] = configmigration.Stored
		if g == "telegram_channels" {
			if peer == "" {
				t.UncertainCollections[g] = true
			} else {
				t.PeerIDs[peer] = true
			}
		}
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return t, ErrGuard
	}
	rows, e = tx.QueryContext(ctx, `SELECT key FROM app_config WHERE section='telegram_channel_owner'`)
	if e != nil {
		return t, ErrGuard
	}
	for rows.Next() {
		var id string
		if rows.Scan(&id) != nil {
			rows.Close()
			return t, ErrGuard
		}
		if _, ok := t.Collections["telegram_channels"][id]; !ok {
			t.UncertainCollections["telegram_channels"] = true
		}
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return t, ErrGuard
	}
	rows, e = tx.QueryContext(ctx, "SELECT value_json FROM app_config WHERE section=?", draftSection)
	if e != nil {
		return t, ErrGuard
	}
	defer rows.Close()
	for rows.Next() {
		var raw []byte
		var draft staged
		if rows.Scan(&raw) != nil || strict(raw, &draft) != nil || !knownKind(draft.Kind) || draft.SourceID == "" {
			return t, ErrGuard
		}
		if _, exists := t.Collections[draft.Kind][draft.SourceID]; !exists {
			t.Collections[draft.Kind][draft.SourceID] = configmigration.Stored
		}
		if draft.Kind == "telegram_channels" && draft.Peer != "" {
			t.PeerIDs[draft.Peer] = true
		}
	}
	if rows.Err() != nil {
		return t, ErrGuard
	}
	return t, nil
}
func (c *Copy) previewTx(ctx context.Context, tx *sql.Tx) (configmigration.Plan, settings.Snapshot, configmigration.Target, error) {
	t, err := c.target(ctx, tx)
	if err != nil {
		return configmigration.Plan{}, settings.Snapshot{}, t, err
	}
	// With zero changes, ApplyTx only reads/validates the initialized registry,
	// including the revision mirror; no bootstrap or env lookup is possible.
	snap, err := settings.ApplyTx(ctx, tx, c.manifest.V7Revision, nil, settings.SourceV6)
	if err != nil {
		return configmigration.Plan{}, settings.Snapshot{}, t, configmigration.ErrChanged
	}
	p, err := configmigration.RegistryPreview(c.source, snap, t)
	if err != nil {
		return p, snap, t, err
	}
	// Bind the paired physical cold file digest AND all operator attestations.
	p.Binding.PlanID = sum([]byte("offline-copy:v1:" + c.pinned + ":" + p.Binding.PlanID))
	return p, snap, t, nil
}
func (c *Copy) Preview(ctx context.Context) (configmigration.Plan, error) {
	if c == nil {
		return configmigration.Plan{}, ErrGuard
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.sql == nil {
		return configmigration.Plan{}, ErrGuard
	}
	tx, err := c.sql.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return configmigration.Plan{}, ErrGuard
	}
	defer tx.Rollback()
	p, _, _, err := c.previewTx(ctx, tx)
	return p, err
}
func selection(keys []string) (string, error) {
	if len(keys) == 0 || len(keys) > 20000 {
		return "", ErrApproval
	}
	ks := append([]string(nil), keys...)
	sort.Strings(ks)
	for i, k := range ks {
		if k == "" || len(k) > 256 || (i > 0 && k == ks[i-1]) {
			return "", ErrApproval
		}
	}
	b, _ := json.Marshal(ks)
	return sum(b), nil
}
func writeRow(ctx context.Context, tx *sql.Tx, section, key string, v any) error {
	b, e := json.Marshal(v)
	if e != nil {
		return ErrGuard
	}
	_, e = tx.ExecContext(ctx, "INSERT INTO app_config(section,key,value_json,updated_at) VALUES(?,?,?,?)", section, key, string(b), time.Now().UTC().Format(time.RFC3339Nano))
	if e != nil {
		return ErrGuard
	}
	return nil
}

// Apply changes only the private copy created by New. PlanID, separately
// pinned manifest, revision, target identity and explicit key selection are
// all mandatory. Nothing here can enable jobs or alter the original file.
func (c *Copy) Apply(ctx context.Context, approved string, revision int64, instance string, keys []string) (Receipt, error) {
	if c == nil {
		return Receipt{}, ErrGuard
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.sql == nil || !validDigest.MatchString(approved) || revision != c.manifest.V7Revision || instance != c.manifest.V7Instance {
		return Receipt{}, ErrApproval
	}
	sel, err := selection(keys)
	if err != nil {
		return Receipt{}, err
	}
	tx, err := c.sql.BeginTx(ctx, nil)
	if err != nil {
		return Receipt{}, ErrGuard
	}
	defer tx.Rollback()
	var raw []byte
	err = tx.QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section=? AND key=?", receiptSection, approved).Scan(&raw)
	proof, witnessed := c.committed[approved]
	if err == nil {
		// Exact stored bytes enforce every required field, including zero counts.
		// A receipt inherited from an input DB is not a commit made by this copy.
		expected, e := json.Marshal(proof.receipt)
		prev := proof.receipt
		if !witnessed || e != nil || !bytes.Equal(raw, expected) || prev.Selection != sel || prev.Instance != instance || prev.ManifestSHA256 != c.pinned || prev.Before != revision {
			return Receipt{}, ErrApproval
		}
		snap, e := settings.ApplyTx(ctx, tx, prev.After, nil, settings.SourceV6)
		if e != nil {
			return Receipt{}, ErrApproval
		}
		digest, e := afterDigest(ctx, tx, snap, keys, prev)
		if e != nil || digest != proof.post {
			return Receipt{}, ErrApproval
		}
		prev.Already = true
		return prev, nil
	}
	if witnessed || !errors.Is(err, sql.ErrNoRows) {
		return Receipt{}, ErrGuard
	}
	p, snap, t, err := c.previewTx(ctx, tx)
	if err != nil {
		return Receipt{}, err
	}
	if approved != p.Binding.PlanID {
		return Receipt{}, configmigration.ErrChanged
	}
	original, err := configmigration.RegistryPreview(c.source, snap, t)
	if err != nil {
		return Receipt{}, err
	}
	changes, drafts, err := configmigration.ResolveRegistry(c.source, snap, t, original.Binding, keys)
	if err != nil {
		return Receipt{}, err
	}
	next, err := settings.ApplyTx(ctx, tx, revision, changes, settings.SourceV6)
	if err != nil {
		return Receipt{}, configmigration.ErrChanged
	}
	for _, d := range drafts {
		k := d.Kind + ":" + sum([]byte(d.SourceID))
		v := staged{Kind: d.Kind, SourceID: d.SourceID, Peer: d.Peer, SourceKind: d.SourceKind, Trust: d.Trust, EverySeconds: d.EverySeconds, Cron: d.Cron, Zone: d.Zone, LegacyScheduleNeedsReview: d.LegacyScheduleNeedsReview, ManifestSHA256: c.pinned}
		if err := writeRow(ctx, tx, draftSection, k, v); err != nil {
			return Receipt{}, err
		}
	}
	rec := Receipt{PlanID: approved, ManifestSHA256: c.pinned, Instance: instance, Selection: sel, Before: revision, After: next.Revision, Scalars: len(changes), Drafts: len(drafts)}
	post, err := afterDigest(ctx, tx, next, keys, rec)
	if err != nil {
		return Receipt{}, err
	}
	if err := writeRow(ctx, tx, receiptSection, approved, rec); err != nil {
		return Receipt{}, err
	}
	check, err := tx.QueryContext(ctx, "PRAGMA foreign_key_check")
	if err != nil {
		return Receipt{}, ErrGuard
	}
	bad := check.Next() || check.Err() != nil
	check.Close()
	if bad {
		return Receipt{}, ErrGuard
	}
	if err = tx.Commit(); err != nil {
		return Receipt{}, ErrGuard
	}
	if c.committed == nil {
		c.committed = make(map[string]committedProof)
	}
	c.committed[approved] = committedProof{rec, post}
	return rec, nil
}
