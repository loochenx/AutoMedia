package api

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"automedia/internal/settings"
)

// Portable settings never include identity, credentials, sessions, custom provider URLs,
// integration activation or collection membership. Missing keys are not resets.
const manifestFormat = "automedia.settings.v1"

var portable = map[string]bool{"tempDir": true, "targetDir": true, "recycleDir": true, "localMediaRoot": true, "embyMediaRoot": true, "logBufferSize": true, "tmdbUseProxy": true, "tmdbAPIBaseURL": true, "playBaseURL": true}

func portableKeys(fields map[string]settings.PublicField) []string {
	v := make([]string, 0, len(portable))
	for k := range portable {
		if !fields[k].Supported || fields[k].Sensitive {
			continue
		}
		v = append(v, k)
	}
	sort.Strings(v)
	return v
}

func (s *Server) registerConfigTransferRoutes() {
	s.mux.HandleFunc("GET /api/v1/settings/export", s.withV6Auth(s.exportSettings))
	s.mux.HandleFunc("POST /api/v1/settings/import/preview", s.withV6Auth(s.previewSettings))
	s.mux.HandleFunc("POST /api/v1/settings/import/apply", s.withV6Auth(s.applySettings))
}
func (s *Server) exportSettings(w http.ResponseWriter, r *http.Request) {
	snap, ok := s.getDesired(w, r)
	if !ok {
		return
	}
	values := map[string]any{}
	omitted := []portableOmission{}
	for k, f := range snap.Public() {
		if f.State == "unset" {
			continue
		}
		var reason string
		switch {
		case f.Sensitive:
			reason = "private"
		case !f.Supported:
			reason = "unsupported"
		case f.State == "cleared":
			reason = "cleared"
		case !portable[k] || !portableValue(k, f.Value):
			reason = "not_portable"
		default:
			values[k] = f.Value
			continue
		}
		omitted = append(omitted, portableOmission{k, f.Configured, reason})
	}
	sort.Slice(omitted, func(i, j int) bool { return omitted[i].Key < omitted[j].Key })
	w.Header().Set("Content-Disposition", `attachment; filename="automedia-settings.json"`)
	WriteJSON(w, 200, map[string]any{"format": manifestFormat, "settings": values, "omissions": omitted})
}

type portableOmission struct {
	Key        string `json:"key"`
	Configured bool   `json:"configured"`
	Reason     string `json:"reason"`
}

func portableValue(k string, v any) bool {
	if !portable[k] || settings.ValidateScalar(k, v) != nil {
		return false
	}
	switch k {
	case "tmdbAPIBaseURL":
		return v == defaultTMDBBaseURL || v == altTMDBBaseURL
	case "playBaseURL":
		return v == "/proxy/play"
	default:
		return true
	}
}

// Informational metadata cannot affect a write. Reject arbitrary fields (including
// secret values), unknown IDs, or a field represented as both changed and omitted.
func validOmissions(raw json.RawMessage, present map[string]bool) bool {
	var list []json.RawMessage
	if json.Unmarshal(raw, &list) != nil || list == nil {
		return false
	}
	known := (settings.Snapshot{}).Public()
	seen := map[string]bool{}
	if len(list) > len(known) {
		return false
	}
	for _, b := range list {
		m, e := settings.ParseObject(b)
		if e != nil || len(m) != 3 || !configKeys(m, "key", "reason", "configured") {
			return false
		}
		var k, why string
		if json.Unmarshal(m["key"], &k) != nil || json.Unmarshal(m["reason"], &why) != nil || known[k].Source == "" || seen[k] || present[k] {
			return false
		}
		switch string(m["configured"]) {
		case "true", "false":
		default:
			return false
		}
		switch why {
		case "private", "unsupported", "not_portable", "cleared":
		default:
			return false
		}
		seen[k] = true
	}
	return true
}

type previewEntry struct {
	changes                     []settings.Change
	rev                         int64
	owner, sourceDigest, digest string
	nonce                       string
	until                       time.Time
}

// Never marshal settings.Change itself: its redacting Marshaler deliberately
// rejects serialization. Only these validated nonsecret values enter the hash;
// neither the serialization nor the input manifest is persisted or displayed.
type previewBindingChange struct {
	Key   string          `json:"key"`
	Value json.RawMessage `json:"value"`
	Clear bool            `json:"clear"`
}

func (p previewEntry) bindingDigest() (string, error) {
	selected := make([]previewBindingChange, 0, len(p.changes))
	for _, c := range p.changes {
		selected = append(selected, previewBindingChange{Key: c.Key, Value: c.Value, Clear: c.Clear})
	}
	encoded, err := json.Marshal(struct {
		Format, SourceDigest, Owner string
		Revision, ExpiresAt         int64
		Selected                    []previewBindingChange
	}{
		Format: manifestFormat, SourceDigest: p.sourceDigest, Owner: p.owner,
		Revision: p.rev, ExpiresAt: p.until.UnixNano(), Selected: selected,
	})
	if err != nil {
		return "", err
	}
	return digestConfig(string(encoded)), nil
}

func previewID(nonce, digest string) string {
	return digestConfig("config-preview-id-v1\x00" + nonce + "\x00" + digest)
}

type previewCache struct {
	mu   sync.Mutex
	data map[string]previewEntry
}

const previewTTL = 10 * time.Minute
const maxPreviews = 128

func digestConfig(s string) string { d := sha256.Sum256([]byte(s)); return hex.EncodeToString(d[:]) }
func configOwner(r *http.Request) string {
	session, ok := r.Context().Value(consoleContextKey{}).(v6Session)
	if !ok || session.Token == "" {
		return ""
	}
	return digestConfig("config-import-owner\x00" + session.Token)
}
func (c *previewCache) put(p previewEntry, now time.Time) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.data == nil {
		c.data = map[string]previewEntry{}
	}
	for k, v := range c.data {
		if !now.Before(v.until) {
			delete(c.data, k)
		}
	}
	if len(c.data) >= maxPreviews {
		return "", false
	}
	var rnd [32]byte
	if _, e := rand.Read(rnd[:]); e != nil {
		return "", false
	}
	// The opaque random ID binds to the exact normalized manifest, selection, actor,
	// target revision and expiration (digest is never a substitute for authentication).
	p.nonce = hex.EncodeToString(rnd[:])
	id := previewID(p.nonce, p.digest)
	c.data[id] = p
	return id, true
}
func (c *previewCache) get(id, owner string, now time.Time) (previewEntry, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	p, ok := c.data[id]
	if !ok || !now.Before(p.until) || p.owner != owner {
		return previewEntry{}, false
	}
	digest, err := p.bindingDigest()
	if err != nil || digest != p.digest || previewID(p.nonce, digest) != id {
		return previewEntry{}, false
	}
	return p, true
}
func parseManifest(body map[string]json.RawMessage) ([]settings.Change, []settings.Change, bool) {
	raw, hasRaw := body["manifest"]
	str, hasText := body["manifestText"]
	if hasRaw == hasText {
		return nil, nil, false
	}
	if hasText {
		var t string
		if json.Unmarshal(str, &t) != nil {
			return nil, nil, false
		}
		raw = []byte(t)
	}
	m, e := settings.ParseObject(raw)
	if e != nil || !configKeys(m, "format", "settings", "omissions") {
		return nil, nil, false
	}
	var format string
	if json.Unmarshal(m["format"], &format) != nil || format != manifestFormat {
		return nil, nil, false
	}
	all, e := getChanges(m["settings"])
	if e != nil {
		return nil, nil, false
	}
	options := map[string]bool{}
	for _, c := range all {
		if !portable[c.Key] || c.Clear {
			return nil, nil, false
		}
		if c.Key == "tmdbAPIBaseURL" || c.Key == "playBaseURL" {
			var v string
			if json.Unmarshal(c.Value, &v) != nil || !portableValue(c.Key, v) {
				return nil, nil, false
			}
		}
		options[c.Key] = true
	}
	if o, ok := m["omissions"]; ok && !validOmissions(o, options) {
		return nil, nil, false
	}
	v, has := body["selectedKeys"]
	if !has {
		return all, all, true
	}
	var selected []string
	if json.Unmarshal(v, &selected) != nil || selected == nil {
		return nil, nil, false
	}
	want := map[string]bool{}
	for _, k := range selected {
		if !options[k] || want[k] {
			return nil, nil, false
		}
		want[k] = true
	}
	subset := []settings.Change{}
	for _, c := range all {
		if want[c.Key] {
			subset = append(subset, c)
		}
	}
	return all, subset, true
}

func (s *Server) previewSettings(w http.ResponseWriter, r *http.Request) {
	before, ok := s.getDesired(w, r)
	if !ok {
		return
	}
	body, ok := configBody(w, r)
	if !ok {
		return
	}
	rev, ok := expectedRevision(w, body)
	if !ok {
		return
	}
	if !configKeys(body, "expectedRevision", "manifest", "manifestText", "selectedKeys") {
		configError(w, settings.ErrInvalid)
		return
	}
	if before.Revision != rev {
		configError(w, settings.ErrConflict)
		return
	}
	all, changes, ok := parseManifest(body)
	if !ok {
		configError(w, settings.ErrInvalid)
		return
	}
	// Validate unselected fields too. A later subset must not launder corrupt input.
	if _, e := s.configStore.Preview(r.Context(), rev, all, settings.SourceImport); e != nil {
		configError(w, e)
		return
	}
	after, e := s.configStore.Preview(r.Context(), rev, changes, settings.SourceImport)
	if e != nil {
		configError(w, e)
		return
	}
	keys := after.DiffKeys(before)
	if keys == nil {
		keys = []string{}
	}
	beforePublic, afterPublic := before.Public(), after.Public()
	needsRestart := map[string]bool{}
	for _, key := range s.pendingKeys(after) {
		needsRestart[key] = true
	}
	delta := []map[string]any{}
	for _, k := range keys {
		f, prior := afterPublic[k], beforePublic[k]
		// A custom URL may legally contain a private host or a path token even
		// without userinfo/query. Use the same positive value allowlist as export.
		beforeValue := prior.Value
		redacted := prior.Sensitive || !portableValue(k, beforeValue)
		if redacted {
			beforeValue = nil
		}
		row := map[string]any{"key": k, "before": beforeValue, "after": f.Value, "supported": f.Supported, "restartRequired": needsRestart[k]}
		if redacted {
			row["beforeRedacted"] = true
		}
		delta = append(delta, row)
	}
	owner := configOwner(r)
	if owner == "" {
		configFailure(w, 401, "请先登录")
		return
	}
	now := time.Now().UTC()
	until := now.Add(previewTTL)
	// Commit to the entire validated request (including unselected keys and
	// omissions), plus the exact validated selected changes, actor, version and TTL.
	bind, e := json.Marshal(body)
	if e != nil {
		configError(w, settings.ErrInvalid)
		return
	}
	p := previewEntry{changes: changes, rev: rev, owner: owner, sourceDigest: digestConfig(string(bind)), until: until}
	p.digest, e = p.bindingDigest()
	if e != nil {
		configError(w, settings.ErrInvalid)
		return
	}
	id, ok := s.configPreviews.put(p, now)
	if !ok {
		configFailure(w, 429, "预览过多，请稍后再试")
		return
	}
	WriteJSON(w, 200, map[string]any{"expectedRevision": rev, "expiresAt": until.Format(time.RFC3339Nano), "previewId": id, "changedKeys": keys, "changes": delta})
}

type configReceipt struct {
	Revision  int64  `json:"revision"`
	ExpiresAt int64  `json:"expiresAt"`
	Digest    string `json:"digest"`
	Nonce     string `json:"nonce"`
}

var errPreviewGone = errors.New("preview unavailable")

func (s *Server) applySettings(w http.ResponseWriter, r *http.Request) {
	if _, ok := s.getDesired(w, r); !ok {
		return
	}
	body, ok := configBody(w, r)
	if !ok {
		return
	}
	var id string
	var yes bool
	if !configKeys(body, "previewId", "confirm") || json.Unmarshal(body["previewId"], &id) != nil || len(id) != 64 || json.Unmarshal(body["confirm"], &yes) != nil || !yes {
		configError(w, settings.ErrInvalid)
		return
	}
	if _, e := hex.DecodeString(id); e != nil || id != strings.ToLower(id) {
		configError(w, settings.ErrInvalid)
		return
	}
	owner := configOwner(r)
	if owner == "" {
		configFailure(w, 401, "请先登录")
		return
	}
	receiptKey := digestConfig("import-receipt\x00" + owner + "\x00" + id)
	var revision int64
	var replayed bool
	if s.store == nil || s.store.Core == nil {
		configError(w, settings.ErrUninitialized)
		return
	}
	e := s.store.Core.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		now := time.Now().UTC()
		var raw string
		e := tx.QueryRowContext(c, "SELECT value_json FROM app_config WHERE section='config_import_receipts' AND key=?", receiptKey).Scan(&raw)
		if e == nil {
			var receipt configReceipt
			if json.Unmarshal([]byte(raw), &receipt) != nil || receipt.Revision < 1 || len(receipt.Digest) != 64 || len(receipt.Nonce) != 64 || previewID(receipt.Nonce, receipt.Digest) != id {
				return settings.ErrCorrupt
			}
			if receipt.ExpiresAt <= now.UnixNano() {
				return errPreviewGone
			}
			revision, replayed = receipt.Revision, true
			return nil
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		p, ok := s.configPreviews.get(id, owner, now)
		if !ok {
			return errPreviewGone
		}
		snap, e := settings.ApplyTx(c, tx, p.rev, p.changes, settings.SourceImport)
		if e != nil {
			return e
		}
		revision = snap.Revision
		rawReceipt, e := json.Marshal(configReceipt{Revision: revision, ExpiresAt: p.until.UnixNano(), Digest: p.digest, Nonce: p.nonce})
		if e != nil {
			return e
		}
		// Epoch seconds are stored in updated_at only for this section, for bounded cleanup.
		if _, e = tx.ExecContext(c, "DELETE FROM app_config WHERE section='config_import_receipts' AND CAST(updated_at AS INTEGER) < ?", now.Add(-previewTTL-time.Minute).Unix()); e != nil {
			return e
		}
		_, e = tx.ExecContext(c, "INSERT INTO app_config(section,key,value_json,updated_at) VALUES('config_import_receipts',?,?,?)", receiptKey, string(rawReceipt), now.Unix())
		return e
	})
	if errors.Is(e, errPreviewGone) {
		configFailure(w, 410, "预览已失效，请重新预览")
		return
	}
	if e != nil {
		configError(w, e)
		return
	}
	WriteJSON(w, 200, map[string]any{"status": "ok", "revision": revision, "replayed": replayed})
}
