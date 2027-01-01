package settings

import (
	"automedia/internal/storage/db"
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"sort"
	"strings"
	"time"
)

type Store struct{ core *db.SingleWriterPool }

func New(core *db.SingleWriterPool) *Store { return &Store{core} }

const rawKey = "v7"
const metaKey = "v7-registry-meta"
const observeKey = "observeSubscriptionAiring"
const observeStorageKey = "v72-airing-rollout"

type rolloutSwitch struct {
	Value  *bool  `json:"value"`
	Source string `json:"source"`
}

type metadata struct {
	Schema     int                  `json:"schema"`
	Revision   int64                `json:"revision"`
	SHA256     string               `json:"sha256"`
	Attributes map[string]attribute `json:"attributes"`
	Skipped    []string             `json:"bootstrapSkipped,omitempty"`
}
type queryer interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func fingerprint(b []byte) string { sum := sha256.Sum256(b); return hex.EncodeToString(sum[:]) }
func load(ctx context.Context, q queryer) (Snapshot, bool, error) {
	out := Snapshot{values: map[string]any{}, attrs: map[string]attribute{}}
	rows, e := q.QueryContext(ctx, "SELECT key,value_json FROM app_config WHERE section='runtime_settings' AND key IN (?,?,?)", rawKey, metaKey, observeStorageKey)
	if e != nil {
		return Snapshot{}, false, e
	}
	defer rows.Close()
	var data, meta, rollout []byte
	var mirror int64
	for rows.Next() {
		var k string
		var raw []byte
		if e = rows.Scan(&k, &raw); e != nil {
			return Snapshot{}, false, e
		}
		if len(raw) == 0 {
			return Snapshot{}, false, ErrCorrupt
		}
		if k == rawKey {
			data = raw
		} else if k == observeStorageKey {
			rollout = raw
		} else {
			meta = raw
		}
	}
	if e = rows.Err(); e != nil {
		return Snapshot{}, false, e
	}
	if data != nil {
		obj, e := ParseObject(data)
		if e != nil {
			return Snapshot{}, false, ErrCorrupt
		}
		flags := map[string]bool{}
		for k, b := range obj {
			if k == "_registryRevision" {
				if json.Unmarshal(b, &mirror) != nil || mirror < 1 {
					return Snapshot{}, false, ErrCorrupt
				}
				continue
			}
			if key, flag := legacyClear[k]; flag {
				var v bool
				if string(b) == "null" || json.Unmarshal(b, &v) != nil {
					return Snapshot{}, false, ErrCorrupt
				}
				flags[key] = v
				continue
			}
			if _, ok := fields[k]; !ok {
				return Snapshot{}, false, ErrCorrupt
			}
			if string(b) == "null" || string(b) == `""` {
				if fields[k].kind == "bool" || fields[k].kind == "capacity" || fields[k].kind == "days" {
					return Snapshot{}, false, ErrCorrupt
				}
				out.attrs[k] = attribute{"cleared", "legacy-v7"}
				continue
			}
			v, e := decode(k, b, true)
			if e != nil {
				return Snapshot{}, false, ErrCorrupt
			}
			out.attrs[k] = attribute{"stored", "legacy-v7"}
			out.values[k] = v
		}
		for k, cleared := range flags {
			if cleared {
				delete(out.values, k)
				out.attrs[k] = attribute{"cleared", "legacy-v7"}
			}
		}
	}
	if meta == nil {
		if mirror != 0 || rollout != nil {
			return Snapshot{}, false, ErrCorrupt
		}
		return out, false, nil
	}
	if data == nil {
		return Snapshot{}, false, ErrCorrupt
	}
	if _, e := ParseObject(meta); e != nil {
		return Snapshot{}, false, ErrCorrupt
	}
	d := json.NewDecoder(bytes.NewReader(meta))
	d.DisallowUnknownFields()
	var m metadata
	if d.Decode(&m) != nil || m.Schema != SchemaVersion || m.Revision < 1 || m.Revision != mirror || m.Attributes == nil || m.SHA256 != fingerprint(data) {
		return Snapshot{}, false, ErrCorrupt
	}
	for k, a := range out.attrs {
		if ma, ok := m.Attributes[k]; !ok || a.State != ma.State {
			return Snapshot{}, false, ErrCorrupt
		}
	}
	for k, a := range m.Attributes {
		if _, ok := fields[k]; !ok || !validSource(a.Source) {
			return Snapshot{}, false, ErrCorrupt
		}
		switch a.State {
		case "stored":
			if _, ok := out.values[k]; !ok {
				return Snapshot{}, false, ErrCorrupt
			}
		case "cleared":
			if _, ok := out.values[k]; ok {
				return Snapshot{}, false, ErrCorrupt
			}
		default:
			return Snapshot{}, false, ErrCorrupt
		}
	}
	for _, k := range m.Skipped {
		if _, ok := fields[k]; !ok {
			return Snapshot{}, false, ErrCorrupt
		}
	}
	out.attrs = m.Attributes
	// v7.1 rejects unknown keys in its revisioned JSON. Keep the opt-in
	// outside that blob but in the same app_config transaction/revision so a
	// rollback can boot, edit settings and return without losing this selection.
	if rollout != nil {
		v, err := ParseObject(rollout)
		if err != nil || len(v) != 2 || v["source"] == nil || v["value"] == nil {
			return Snapshot{}, false, ErrCorrupt
		}
		var sw rolloutSwitch
		if json.Unmarshal(rollout, &sw) != nil || sw.Source != SourceUser {
			return Snapshot{}, false, ErrCorrupt
		}
		state := "cleared"
		if sw.Value != nil {
			state = "stored"
			out.values[observeKey] = *sw.Value
		}
		out.attrs[observeKey] = attribute{state, sw.Source}
	}

	out.Revision = m.Revision
	out.skipped = m.Skipped
	if err := validateCloudRoots(out); err != nil {
		return Snapshot{}, false, err
	}
	return out, true, nil
}
func validSource(s string) bool      { return s == "legacy-v7" || s == "legacy-env" || validWriteSource(s) }
func validWriteSource(s string) bool { return s == SourceUser || s == SourceImport || s == SourceV6 }
func (s *Store) Read(ctx context.Context) (Snapshot, error) {
	if s == nil || s.core == nil || s.core.ReadDB() == nil {
		return Snapshot{}, db.ErrClosed
	}
	snap, done, e := load(ctx, s.core.ReadDB())
	if e == nil && !done {
		e = ErrUninitialized
	}
	if e != nil {
		return Snapshot{}, safeErr(e)
	}
	return snap, nil
}
func persist(ctx context.Context, tx *sql.Tx, s Snapshot) error {
	// Legacy readers still recognize existing values and the three historical clear bits.
	obj := make(map[string]any, len(s.values)+4)
	obj["_registryRevision"] = s.Revision
	for k, v := range s.values {
		if k != observeKey {
			obj[k] = v
		}
	}
	for flag, k := range legacyClear {
		if s.State(k) == "cleared" {
			obj[flag] = true
		}
	}
	raw, e := json.Marshal(obj)
	if e != nil {
		return ErrInvalid
	}
	attrs := make(map[string]attribute, len(s.attrs))
	for k, a := range s.attrs {
		if k != observeKey {
			attrs[k] = a
		}
	}
	m, e := json.Marshal(metadata{SchemaVersion, s.Revision, fingerprint(raw), attrs, s.skipped})
	if e != nil {
		return ErrInvalid
	}
	const stmt = "INSERT INTO app_config(section,key,value_json,updated_at) VALUES('runtime_settings',?,?,?) ON CONFLICT(section,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at"
	now := time.Now().UTC().Format(time.RFC3339Nano)
	if a, ok := s.attrs[observeKey]; ok {
		var val *bool
		if a.State == "stored" {
			v := s.Bool(observeKey)
			val = &v
		}
		if a.Source != SourceUser {
			return ErrInvalid
		}
		b, err := json.Marshal(rolloutSwitch{val, a.Source})
		if err != nil {
			return err
		}
		if _, err = tx.ExecContext(ctx, stmt, observeStorageKey, string(b), now); err != nil {
			return err
		}
	}
	if _, e = tx.ExecContext(ctx, stmt, rawKey, string(raw), now); e != nil {
		return e
	}
	_, e = tx.ExecContext(ctx, stmt, metaKey, string(m), now)
	return e
}

// Bootstrap commits a marker and only fills missing scalar settings from explicitly
// supplied legacy environment. Call once at startup, never during a failed read.
func (s *Store) Bootstrap(ctx context.Context, lookup func(string) (string, bool)) (Snapshot, error) {
	if s == nil || s.core == nil || s.core.ReadDB() == nil {
		return Snapshot{}, db.ErrClosed
	}
	var out Snapshot
	e := s.core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		st, done, e := load(c, tx)
		if e != nil {
			return e
		}
		if done {
			out = st
			return nil
		}
		if lookup != nil {
			if e = bootstrapEnv(&st, lookup); e != nil {
				return e
			}
		}
		if e = validateCloudRoots(st); e != nil {
			return e
		}
		if e = CheckVersionRestoreIdleTx(c, tx); e != nil {
			return e
		}
		st.Revision = 1
		if e = persist(c, tx, st); e != nil {
			return e
		}
		out = st
		return nil
	})
	if e != nil {
		return Snapshot{}, safeErr(e)
	}
	return out, nil
}

var endpointCredentials = [][2]string{{"tmdbAPIBaseURL", "tmdbAPIKey"}, {"pansouAPIAddress", "pansouToken"}, {"embyURL", "embyAPIKey"}}

func bootstrapEnv(s *Snapshot, op func(string) (string, bool)) error {
	lookup := func(k string) (string, bool) {
		var val string
		for _, n := range fields[k].env {
			if v, ok := op(n); ok && strings.TrimSpace(v) != "" {
				v = strings.TrimSpace(v)
				if val != "" && val != v {
					return "", false
				}
				val = v
			}
		}
		return val, val != ""
	}
	// Never synthesize a binding from a legacy DB identity and another source's
	// cookie or UA. An incomplete environment binding is reported, not activated.
	credentials := []string{"pan115DriveId", "pan115Cookie", "pan115UserAgent"}
	drive, _ := lookup(credentials[0])
	cookie, _ := lookup(credentials[1])
	anyStored := false
	for _, k := range credentials {
		if s.State(k) != "unset" {
			anyStored = true
		}
	}
	// A missing key isn't carte blanche to send its environment credential
	// to a persisted endpoint (or a stored credential to a novel endpoint).
	skip := map[string]bool{}
	for _, pair := range endpointCredentials {
		address, secret := pair[0], pair[1]
		envURL, hasURL := lookup(address)
		if !hasURL {
			envURL, _ = fields[address].def.(string)
		}
		if _, hasSecret := lookup(secret); hasSecret && s.State(secret) == "unset" && s.State(address) != "unset" && origin(s.String(address)) != origin(envURL) {
			skip[secret] = true
		}
		if hasURL && s.State(address) == "unset" && s.State(secret) == "stored" && origin(s.String(address)) != origin(envURL) {
			return invalid(address) // no proven origin for the stored credential
		}
	}
	for k, f := range fields {
		if s.State(k) != "unset" {
			continue
		}
		if len(f.env) > 1 {
			var prev string
			for _, n := range f.env {
				if v, ok := op(n); ok && strings.TrimSpace(v) != "" {
					v = strings.TrimSpace(v)
					if prev != "" && prev != v {
						return invalid(k)
					}
					prev = v
				}
			}
		}
		v, ok := lookup(k)
		if !ok {
			continue
		}
		if skip[k] || (strings.HasPrefix(k, "pan115") && (anyStored || drive == "" || cookie == "")) {
			s.skipped = append(s.skipped, k)
			continue
		}
		var b json.RawMessage
		if f.kind == "bool" {
			switch strings.ToLower(v) {
			case "true", "1":
				b = json.RawMessage("true")
			case "false", "0":
				b = json.RawMessage("false")
			default:
				return invalid(k)
			}
		} else {
			b, _ = json.Marshal(v)
		}
		typed, e := decode(k, b, true)
		if e != nil {
			return e
		}
		s.values[k] = typed
		s.attrs[k] = attribute{"stored", "legacy-env"}
	}
	sort.Strings(s.skipped)
	return nil
}
func (s *Store) Apply(ctx context.Context, expected int64, changes []Change) (Snapshot, error) {
	if s == nil || s.core == nil || s.core.ReadDB() == nil {
		return Snapshot{}, db.ErrClosed
	}
	var out Snapshot
	e := s.core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		var e error
		out, e = ApplyTx(c, tx, expected, changes, SourceUser)
		return e
	})
	if e != nil {
		return Snapshot{}, safeErr(e)
	}
	return out, nil
}

// ApplyTx lets config+owner-scoped migration share one existing core writer transaction.
// v6 imports must only fill previously unknown keys; portable files never set secrets.
func ApplyTx(ctx context.Context, tx *sql.Tx, expected int64, changes []Change, source string) (Snapshot, error) {
	if tx == nil || !validWriteSource(source) {
		return Snapshot{}, ErrInvalid
	}
	if e := CheckVersionRestoreIdleTx(ctx, tx); e != nil {
		return Snapshot{}, e
	}

	st, done, e := load(ctx, tx)
	if e != nil {
		return Snapshot{}, safeErr(e)
	}
	if !done {
		return Snapshot{}, ErrUninitialized
	}
	if st.Revision != expected {
		return Snapshot{}, ErrConflict
	}
	next, e := st.preview(changes, source)
	if e != nil {
		return Snapshot{}, safeErr(e)
	}
	if e = checkSession(ctx, tx, st, next); e != nil {
		return Snapshot{}, safeErr(e)
	}
	if next.Revision != st.Revision {
		if e = persist(ctx, tx, next); e != nil {
			return Snapshot{}, safeErr(e)
		}
	}
	return next, nil
}
func (s Snapshot) Preview(changes []Change) (Snapshot, error) { return s.preview(changes, SourceUser) }
func (s Snapshot) preview(changes []Change, source string) (Snapshot, error) {
	if s.Revision < 1 {
		return Snapshot{}, ErrUninitialized
	}
	ns := Snapshot{Revision: s.Revision, attrs: map[string]attribute{}, values: map[string]any{}, skipped: append([]string(nil), s.skipped...)}
	for k, v := range s.values {
		ns.values[k] = v
	}
	for k, v := range s.attrs {
		ns.attrs[k] = v
	}
	seen := map[string]bool{}
	changed := false
	for _, c := range changes {
		f, ok := fields[c.Key]
		if !ok || seen[c.Key] || (c.Key == observeKey && source != SourceUser) {
			return Snapshot{}, invalid(c.Key)
		}
		seen[c.Key] = true
		if source == SourceV6 && s.State(c.Key) != "unset" {
			return Snapshot{}, ErrConflict
		}
		if (source == SourceImport || source == SourceV6) && (f.sensitive || s.Public()[c.Key].Sensitive || c.Clear || f.unsupported) {
			return Snapshot{}, invalid(c.Key)
		}
		if c.Clear {
			if len(c.Value) != 0 {
				return Snapshot{}, invalid(c.Key)
			}
			if ns.State(c.Key) == "cleared" {
				continue
			}
			delete(ns.values, c.Key)
			ns.attrs[c.Key] = attribute{"cleared", source}
		} else {
			v, e := decode(c.Key, c.Value, false)
			if e != nil {
				return Snapshot{}, safeErr(e)
			}
			if ns.State(c.Key) == "stored" && ns.values[c.Key] == v {
				continue
			}
			ns.values[c.Key] = v
			ns.attrs[c.Key] = attribute{"stored", source}
		}
		changed = true
	}
	// An address change is not permission to send existing credentials to a
	// different origin. Also guard Clear (it can select a different built-in URL).
	for _, pair := range endpointCredentials {
		address, token := pair[0], pair[1]
		if seen[address] && origin(s.String(address)) != origin(ns.String(address)) && s.String(token) != "" && ns.String(token) != "" && (!seen[token] || ns.String(token) == s.String(token)) {
			return Snapshot{}, invalid(address)
		}
	}
	if ns.String("pan115Cookie") != "" && (seen["pan115Cookie"] || seen["pan115DriveId"] || seen["pan115UserAgent"]) {
		if !seen["pan115DriveId"] || (s.String("pan115DriveId") != "" && s.String("pan115DriveId") != ns.String("pan115DriveId") && s.State("pan115UserAgent") == "stored" && !seen["pan115UserAgent"]) {
			return Snapshot{}, invalid("pan115DriveId")
		}
		if ns.String("pan115DriveId") == "" || (ns.String("pan115DriveId") != s.String("pan115DriveId") && (!seen["pan115Cookie"] || ns.String("pan115Cookie") == s.String("pan115Cookie"))) {
			return Snapshot{}, invalid("pan115DriveId")
		}
	}
	if seen["telegramAPIId"] || seen["telegramAPIHash"] {
		id, hash := ns.String("telegramAPIId"), ns.String("telegramAPIHash")
		if (id == "") != (hash == "") || (id != "" && id != s.String("telegramAPIId") && s.String("telegramAPIHash") != "" && hash == s.String("telegramAPIHash")) {
			return Snapshot{}, invalid("telegramAPIId")
		}
	}
	if e := validateCloudRoots(ns); e != nil {
		return Snapshot{}, e
	}
	if changed {
		if ns.Revision == math.MaxInt64 {
			return Snapshot{}, ErrCorrupt
		}
		ns.Revision++
	}
	return ns, nil
}

// Keep DB driver/trigger text, which could contain actual configuration, out of any UI or log.
var ErrUnavailable = errors.New("settings storage unavailable")

func safeErr(err error) error {
	for _, safe := range []error{ErrUnsafeCloudRoots, ErrTelegramSessionActive, ErrInvalid, ErrCorrupt, ErrConflict, ErrUninitialized, ErrUnavailable, db.ErrClosed, db.ErrWriteQueueFull, context.Canceled, context.DeadlineExceeded} {
		if errors.Is(err, safe) {
			return safe
		}
	}
	return ErrUnavailable
}
func (s *Store) Preview(ctx context.Context, expected int64, changes []Change, source string) (Snapshot, error) {
	if !validWriteSource(source) {
		return Snapshot{}, ErrInvalid
	}
	st, e := s.Read(ctx)
	if e != nil {
		return Snapshot{}, e
	}
	if st.Revision != expected {
		return Snapshot{}, ErrConflict
	}
	next, e := st.preview(changes, source)
	if e != nil {
		return Snapshot{}, e
	}
	if e := checkSession(ctx, s.core.ReadDB(), st, next); e != nil {
		return Snapshot{}, safeErr(e)
	}
	return next, nil
}
func (s Snapshot) DiffKeys(other Snapshot) []string {
	var keys []string
	for k := range fields {
		if s.State(k) != other.State(k) || s.values[k] != other.values[k] {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	return keys
}

func validateCloudRoots(s Snapshot) error {
	roots := []string{s.String("tempDir"), s.String("targetDir"), s.String("recycleDir")}
	for i, a := range roots {
		if a == "/" || !validPath(a) {
			return ErrUnsafeCloudRoots
		}
		for _, b := range roots[i+1:] {
			if a == b || strings.HasPrefix(a, b+"/") || strings.HasPrefix(b, a+"/") {
				return ErrUnsafeCloudRoots
			}
		}
	}
	return nil
}

type rowQueryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func sameTelegramPair(a, b Snapshot) bool {
	return a.String("telegramAPIId") == b.String("telegramAPIId") && a.String("telegramAPIHash") == b.String("telegramAPIHash")
}
func checkSession(ctx context.Context, q rowQueryer, before, after Snapshot) error {
	if sameTelegramPair(before, after) {
		return nil
	}
	var exists bool
	if e := q.QueryRowContext(ctx, "SELECT EXISTS (SELECT 1 FROM app_config WHERE section='telegram_session' AND key='mtproto')").Scan(&exists); e != nil {
		return safeErr(e)
	}
	if exists {
		return ErrTelegramSessionActive
	}
	return nil
}

// CheckTelegramPairTx fences a delayed provider callback against the latest saved
// identity in the *same* core transaction that will write or remove its session.
func CheckTelegramPairTx(ctx context.Context, tx *sql.Tx, effective Snapshot) error {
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
	if st.String("telegramAPIId") == "" || st.String("telegramAPIHash") == "" || !sameTelegramPair(effective, st) {
		return ErrConflict
	}
	return nil
}

// CheckVersionRestoreIdleTx protects configuration edits and offline
// configuration migration from changing the effective account/paths while
// a local version exchange has not been reconciled. Old offline schema
// versions have no restore table; they cannot hold such an operation.
func CheckVersionRestoreIdleTx(ctx context.Context, tx *sql.Tx) error {
	var kind string
	e := tx.QueryRowContext(ctx, "SELECT type FROM sqlite_master WHERE name='asset_restore_operation'").Scan(&kind)
	if errors.Is(e, sql.ErrNoRows) {
		return nil
	}
	if e != nil {
		return safeErr(e)
	}
	if kind != "table" {
		return ErrCorrupt
	}
	var pending bool
	if e = tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review'))").Scan(&pending); e != nil {
		return safeErr(e)
	}
	if pending {
		return ErrConflict
	}
	return nil
}
