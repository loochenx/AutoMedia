package main

import (
	"automedia/internal/settings"
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	sqlite "modernc.org/sqlite"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	tdcrypto "github.com/gotd/td/crypto"
	"github.com/gotd/td/session"
)

const itemSec = "v6_manual_disabled_items_v1"
const rcptSec = "v6_manual_disabled_receipts_v1"

var denied = errors.New("target changed or unproved")
var hexDigest = regexp.MustCompile("^[0-9a-f]{64}$")
var stableID = regexp.MustCompile("^[a-zA-Z0-9_.:-]{1,150}$")
var peerID = regexp.MustCompile("^-?[0-9]+$")
var backupRef = regexp.MustCompile("^external[.][a-f0-9]{32}$")

type projection struct {
	Scope    json.RawMessage `json:"scope"`
	Records  json.RawMessage `json:"records"`
	Approval string          `json:"approval"`
}
type binding struct {
	Format, SourceDb, FrozenDb, Derivation, SourceConfig, SourceInstance, Records, TargetInstance, Witness, Zone string
	Keys                                                                                                         []string
}

type projectedRecord struct {
	Group, SourceID, Title, Peer, Username, Category, SourceKind, BackupReference, ReferenceDigest, Cron, Zone string
	HistoricallyEnabled, Enabled                                                                               *bool
	EditVersion, IntervalSeconds, Trust                                                                        int
}

func validLabel(s string, max int, allowEmpty bool) bool {
	return (allowEmpty || strings.TrimSpace(s) != "") && utf8.ValidString(s) && utf8.RuneCountInString(s) <= max && strings.IndexFunc(s, unicode.IsControl) == -1
}

func hash(b []byte) string { v := sha256.Sum256(b); return hex.EncodeToString(v[:]) }
func checkRows(p projection) (map[string]string, binding, error) {
	var b binding
	var rows map[string]json.RawMessage
	scope, err := settings.ParseObject(p.Scope)
	if err != nil || len(scope) != 11 || json.Unmarshal(p.Scope, &b) != nil || b.Format != "recreate-disabled/2" || b.Zone != "Asia/Shanghai" || b.Records != hash(p.Records) {
		return nil, b, denied
	}
	for _, d := range []string{b.SourceDb, b.FrozenDb, b.Derivation, b.SourceConfig, b.SourceInstance, b.TargetInstance, b.Witness} {
		if !hexDigest.MatchString(d) {
			return nil, b, denied
		}
	}
	if rows, err = settings.ParseObject(p.Records); err != nil || len(rows) != 28 || len(b.Keys) != 28 {
		return nil, b, denied
	}
	keys := []string{}
	counts := map[string]int{}
	out := map[string]string{}
	historical := 0
	peers, aliases, refs, operations := map[string]bool{}, map[string]bool{}, map[string]bool{}, map[string]bool{}
	for key, row := range rows {
		v, e := settings.ParseObject(row)
		var r projectedRecord
		if e != nil || json.Unmarshal(row, &r) != nil || !validLabel(r.Title, 240, false) || !stableID.MatchString(r.SourceID) || key != hash([]byte(r.Group+"\x00"+r.SourceID)) || r.Enabled == nil || *r.Enabled || r.EditVersion != 1 || r.HistoricallyEnabled == nil {
			return nil, b, denied
		}
		groups := map[string]string{"telegram_channels": "peer username category sourceKind trust", "external_sources": "sourceKind backupReference referenceDigest", "operation_schedule": "cron zone", "inventory_schedule": "intervalSeconds"}
		allowed, ok := groups[r.Group]
		if !ok {
			return nil, b, denied
		}
		expected := strings.Fields("group sourceId title historicallyEnabled enabled editVersion " + allowed)
		if len(v) != len(expected) {
			return nil, b, denied
		}
		for _, k := range expected {
			if v[k] == nil || string(v[k]) == "null" {
				return nil, b, denied
			}
		}
		switch r.Group {
		case "telegram_channels":
			a := strings.TrimPrefix(strings.ToLower(r.Username), "@")
			if !peerID.MatchString(r.Peer) || peers[r.Peer] || (a != "" && aliases[a]) || !validLabel(r.Username, 128, true) || !validLabel(r.Category, 160, true) || r.Trust < 0 || r.Trust > 100 || r.SourceKind != "public" {
				return nil, b, denied
			}
			peers[r.Peer], aliases[a] = true, true
			if *r.HistoricallyEnabled {
				historical++
			}
		case "external_sources":
			if r.SourceKind != "rss" || !backupRef.MatchString(r.BackupReference) || !hexDigest.MatchString(r.ReferenceDigest) || refs[r.BackupReference] || !*r.HistoricallyEnabled {
				return nil, b, denied
			}
			refs[r.BackupReference] = true
		case "operation_schedule":
			cron, ok := map[string]string{"subscription.reconcile": "*/30 * * * *", "resource.refresh": "15 */12 * * *", "temp.organize": "40 4 * * *"}[r.SourceID]
			if !ok || operations[r.SourceID] || r.Cron != cron || r.Zone != b.Zone || !*r.HistoricallyEnabled {
				return nil, b, denied
			}
			operations[r.SourceID] = true
		case "inventory_schedule":
			if r.IntervalSeconds != 900 || !*r.HistoricallyEnabled {
				return nil, b, denied
			}
		}
		counts[r.Group]++
		keys = append(keys, key)
		v["sourceDigest"], _ = json.Marshal(b.SourceDb)
		v["originalTitle"] = v["title"]
		v["provenance"] = json.RawMessage(`"manual-v6-recreation"`)
		enc, e := json.Marshal(v)
		if e != nil {
			return nil, b, e
		}
		out[key] = string(enc)
	}
	sort.Strings(keys)
	if strings.Join(keys, "|") != strings.Join(b.Keys, "|") || counts["telegram_channels"] != 19 || historical != 17 || counts["external_sources"] != 5 || counts["operation_schedule"] != 3 || counts["inventory_schedule"] != 1 {
		return nil, b, denied
	}
	return out, b, nil
}

// Uses the same base64 decoding and gotd session loader as the product, without
// connecting to Telegram. The local key being structurally valid says nothing
// about remote account membership or current provider authorization.
func validStoredSession(ctx context.Context, v string) bool {
	if strings.TrimSpace(v) == "" || len(v) > 2<<20 {
		return false
	}
	raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(v))
	if err != nil || len(raw) == 0 {
		return false
	}
	var store session.StorageMemory
	if err = store.StoreSession(ctx, raw); err != nil {
		return false
	}
	d, err := (&session.Loader{Storage: &store}).Load(ctx)
	if err != nil || d == nil || d.DC < 1 || d.Bot || len(d.AuthKey) != 256 || len(d.AuthKeyID) != 8 {
		return false
	}
	var key tdcrypto.Key
	copy(key[:], d.AuthKey)
	id := key.ID()
	return !key.Zero() && bytes.Equal(id[:], d.AuthKeyID)
}

func targetTicket(ctx context.Context, tx *sql.Tx, scope, extra []byte) (string, int64, error) {
	var n int
	// A candidate collection is only accepted on the verified empty native
	// namespace. Refuse unexpected triggers (including unrelated side effects).
	if e := tx.QueryRowContext(ctx, "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND lower(tbl_name)='app_config'").Scan(&n); e != nil || n != 0 {
		return "", 0, denied
	}
	if e := tx.QueryRowContext(ctx, "SELECT count(*) FROM app_config WHERE section NOT IN (?,?,?,?,?,?)", itemSec, rcptSec, "runtime_settings", "telegram_session", "cloud_drive", "player_subscriptions").Scan(&n); e != nil || n != 0 {
		return "", 0, denied
	}
	var rev int64
	if e := tx.QueryRowContext(ctx, `SELECT json_extract(value_json,'$.revision') FROM app_config WHERE section='runtime_settings' AND key='v7-registry-meta'`).Scan(&rev); e != nil {
		return "", 0, denied
	}
	snap, e := settings.ApplyTx(ctx, tx, rev, nil, settings.SourceV6)
	if e != nil || snap.State("telegramAPIId") != "stored" || snap.State("telegramAPIHash") != "stored" || settings.CheckTelegramPairTx(ctx, tx, snap) != nil {
		return "", 0, denied
	}
	r, e := tx.QueryContext(ctx, `SELECT section,key,value_json FROM app_config WHERE section IN ('runtime_settings','telegram_session','cloud_drive','player_subscriptions') ORDER BY section,key`)
	if e != nil {
		return "", 0, e
	}
	defer r.Close()
	h := sha256.New()
	h.Write(scope)
	h.Write([]byte{0})
	h.Write(extra)
	var session bool
	for r.Next() {
		var a, k, v string
		if r.Scan(&a, &k, &v) != nil {
			return "", 0, denied
		}
		if a == "telegram_session" && k == "mtproto" {
			session = validStoredSession(ctx, v)
		}
		t, _ := json.Marshal([]string{a, k, v})
		h.Write(t)
	}
	if r.Err() != nil || !session {
		return "", 0, denied
	}
	return hex.EncodeToString(h.Sum(nil)), rev, nil
}

type recoveryReceipt struct {
	Format      string `json:"format"`
	Scope       string `json:"scope"`
	Records     string `json:"records"`
	Ticket      string `json:"ticket"`
	TargetProof string `json:"targetProof"`
	Revision    int64  `json:"revision"`
	Count       int    `json:"count"`
}

func compareRow(want, got string) bool {
	a, e := settings.ParseObject([]byte(want))
	b, err := settings.ParseObject([]byte(got))
	if e != nil || err != nil || len(a) != len(b) {
		return false
	}
	var title string
	var v int
	if json.Unmarshal(b["title"], &title) != nil || !validLabel(title, 240, false) || json.Unmarshal(b["editVersion"], &v) != nil || v < 1 {
		return false
	}
	if v == 1 && string(a["title"]) != string(b["title"]) {
		return false
	}
	// A user rename is allowed; all source identity/protection fields and
	// original name must be immutable, and the row must still be disabled.
	delete(a, "title")
	delete(b, "title")
	delete(a, "editVersion")
	delete(b, "editVersion")
	x, _ := json.Marshal(a)
	y, _ := json.Marshal(b)
	return bytes.Equal(x, y)
}

func compareExisting(ctx context.Context, tx *sql.Tx, entries map[string]string, scopeID, records string) (*recoveryReceipt, error) {
	r, e := tx.QueryContext(ctx, "SELECT section,key,value_json FROM app_config WHERE section IN (?,?)", itemSec, rcptSec)
	if e != nil {
		return nil, e
	}
	defer r.Close()
	n := 0
	var receipt *recoveryReceipt
	for r.Next() {
		var s, k, v string
		if r.Scan(&s, &k, &v) != nil {
			return nil, denied
		}
		if s == itemSec {
			if want, ok := entries[k]; !ok || !compareRow(want, v) {
				return nil, denied
			}
			n++
		} else {
			if receipt != nil || k != scopeID {
				return nil, denied
			}
			var a recoveryReceipt
			obj, e := settings.ParseObject([]byte(v))
			if e != nil || len(obj) != 7 || json.Unmarshal([]byte(v), &a) != nil || a.Format != "manual-disabled/2" || a.Scope != scopeID || a.Records != records || !hexDigest.MatchString(a.Ticket) || !hexDigest.MatchString(a.TargetProof) || a.Revision < 1 || a.Count != len(entries) {
				return nil, denied
			}
			receipt = &a
		}
	}
	if r.Err() != nil || (n != 0 || receipt != nil) && (n != len(entries) || receipt == nil) {
		return nil, denied
	}
	return receipt, nil
}

type applied struct {
	ticket         string
	revision       int64
	wrote, already bool
}

func applyBound(ctx context.Context, d *sql.DB, p projection, proof []byte) (applied, error) {
	entries, b, e := checkRows(p)
	if e != nil {
		return applied{}, e
	}
	tx, e := d.BeginTx(ctx, nil)
	if e != nil {
		return applied{}, e
	}
	defer tx.Rollback()
	ticket, revision, e := targetTicket(ctx, tx, p.Scope, proof)
	if e != nil {
		return applied{}, e
	}
	scopeID := hash(p.Scope)
	exists, e := compareExisting(ctx, tx, entries, scopeID, b.Records)
	if e != nil {
		return applied{}, e
	}
	if exists != nil {
		// Exact installed scope, including a renamed row: never recreate or
		// overwrite it. An old authorized ticket is a no-op, not a new approval.
		if p.Approval != "" && p.Approval != exists.Ticket {
			return applied{}, denied
		}
		return applied{ticket: exists.Ticket, revision: revision, already: true}, nil
	}
	if p.Approval == "" {
		return applied{ticket: ticket, revision: revision}, nil
	}
	if p.Approval != ticket {
		return applied{}, denied
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	rc, _ := json.Marshal(recoveryReceipt{Format: "manual-disabled/2", Scope: scopeID, Records: b.Records, Ticket: ticket, TargetProof: hash(proof), Revision: revision, Count: len(entries)})
	insert := "INSERT INTO app_config(section,key,value_json,updated_at) VALUES(?,?,?,?)"
	for k, v := range entries {
		if _, e = tx.ExecContext(ctx, insert, itemSec, k, v, now); e != nil {
			return applied{}, e
		}
	}
	if _, e = tx.ExecContext(ctx, insert, rcptSec, scopeID, string(rc), now); e != nil {
		return applied{}, e
	}
	if e = tx.Commit(); e != nil {
		return applied{}, e
	}
	return applied{ticket: ticket, revision: revision, wrote: true}, nil
}
func conserved(d *sql.DB) (string, error) {
	h := sha256.New()
	schema, e := d.Query("SELECT type,name,tbl_name,COALESCE(sql,'') FROM sqlite_master ORDER BY type,name")
	if e != nil {
		return "", e
	}
	for schema.Next() {
		var t, n, tbl, stmt string
		if e := schema.Scan(&t, &n, &tbl, &stmt); e != nil {
			schema.Close()
			return "", e
		}
		b, _ := json.Marshal([]string{t, n, tbl, stmt})
		h.Write(b)
	}
	if schema.Err() != nil || schema.Close() != nil {
		return "", denied
	}
	for _, name := range []string{"application_id", "user_version"} {
		var v int
		if e := d.QueryRow("PRAGMA " + name).Scan(&v); e != nil {
			return "", e
		}
		b, _ := json.Marshal([]any{name, v})
		h.Write(b)
	}
	rows, e := d.Query("select name from sqlite_master where type='table' order by name")
	if e != nil {
		return "", e
	}
	var tables []string
	for rows.Next() {
		var n string
		if rows.Scan(&n) != nil {
			rows.Close()
			return "", denied
		}
		tables = append(tables, n)
	}
	if rows.Err() != nil || rows.Close() != nil {
		return "", denied
	}
	for _, n := range tables {
		q := "SELECT * FROM \"" + strings.ReplaceAll(n, "\"", "\"\"") + "\""
		args := []any{}
		if n == "app_config" {
			q += " WHERE section NOT IN (?,?)"
			args = []any{itemSec, rcptSec}
		}
		r, e := d.Query(q, args...)
		if e != nil {
			return "", e
		}
		cols, e := r.Columns()
		if e != nil {
			r.Close()
			return "", e
		}
		sums := []string{}
		for r.Next() {
			v := make([]any, len(cols))
			ptr := make([]any, len(v))
			for i := range ptr {
				ptr[i] = &v[i]
			}
			if r.Scan(ptr...) != nil {
				r.Close()
				return "", denied
			}
			b, e := json.Marshal(v)
			if e != nil {
				r.Close()
				return "", e
			}
			sums = append(sums, hash(b))
		}
		if r.Err() != nil || r.Close() != nil {
			return "", denied
		}
		sort.Strings(sums)
		h.Write([]byte(n + "\x00" + strings.Join(sums, "")))
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func integrity(d *sql.DB) error {
	var quality string
	if d.QueryRow("PRAGMA integrity_check").Scan(&quality) != nil || quality != "ok" {
		return denied
	}
	fk, e := d.Query("PRAGMA foreign_key_check")
	if e != nil {
		return e
	}
	dirty := fk.Next() || fk.Err() != nil
	if fk.Close() != nil || dirty {
		return denied
	}
	return nil
}

func readProjection(in io.Reader) (projection, error) {
	var p projection
	b, e := io.ReadAll(io.LimitReader(in, (256<<10)+1))
	if e != nil || len(b) > 256<<10 {
		return p, denied
	}
	if _, e = settings.ParseObject(b); e != nil {
		return p, denied
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if dec.Decode(&p) != nil || dec.Decode(new(any)) != io.EOF {
		return p, denied
	}
	return p, nil
}

func target(ctx context.Context, path string, in io.Reader, out io.Writer) error {
	p, e := readProjection(in)
	if e != nil {
		return e
	}
	return targetProjection(ctx, path, p, out)
}

func targetProjection(ctx context.Context, path string, p projection, out io.Writer) error {
	pathCanon, e := filepath.EvalSymlinks(path)
	if e != nil || pathCanon != path || !filepath.IsAbs(path) {
		return denied
	}
	dir, e := os.MkdirTemp("", "automedia-disabled-rehearsal-")
	if e != nil {
		return e
	}
	defer os.RemoveAll(dir)
	temp := filepath.Join(dir, "copy.db")
	f, e := os.OpenFile(temp, os.O_EXCL|os.O_CREATE|os.O_WRONLY, 0600)
	if e != nil {
		return e
	}
	f.Close()
	u := url.URL{Scheme: "file", Path: path, RawQuery: "mode=ro&_pragma=query_only(1)&_pragma=trusted_schema(0)&_pragma=busy_timeout(2000)"}
	source, e := sql.Open("sqlite", u.String())
	if e != nil {
		return e
	}
	defer source.Close()
	cn, e := source.Conn(ctx)
	if e != nil {
		return e
	}
	defer cn.Close()
	v := url.URL{Scheme: "file", Path: temp, RawQuery: "mode=rw&_pragma=trusted_schema(0)&_pragma=foreign_keys(1)"}
	e = cn.Raw(func(driver any) error {
		w, ok := driver.(interface {
			NewBackup(string) (*sqlite.Backup, error)
		})
		if !ok {
			return denied
		}
		bk, e := w.NewBackup(v.String())
		if e != nil {
			return e
		}
		_, e = bk.Step(-1)
		finish := bk.Finish()
		if e != nil {
			return e
		}
		return finish
	})
	if e != nil {
		return e
	}
	d, e := sql.Open("sqlite", v.String())
	if e != nil {
		return e
	}
	defer d.Close()
	d.SetMaxOpenConns(1)
	before, e := conserved(d)
	if e != nil {
		return e
	}
	if e = integrity(d); e != nil {
		return e
	}
	a, e := applyBound(ctx, d, p, []byte("online-disposable"))
	if e != nil {
		return e
	}
	result := map[string]any{"ticket": a.ticket, "targetRevision": a.revision, "productionWrite": false}
	if p.Approval != "" {
		if !a.wrote && !a.already {
			return denied
		}
		replay, e := applyBound(ctx, d, p, []byte("online-disposable"))
		if e != nil || replay.wrote || !replay.already {
			return denied
		}
		after, e := conserved(d)
		if e != nil || before != after {
			return denied
		}
		if e = integrity(d); e != nil {
			return e
		}
		result["recreatedDisabled"] = 0
		if a.wrote {
			result["recreatedDisabled"] = 28
		}
		result["newActiveConfigurations"] = 0
		result["unchangedOtherContents"] = true
		result["replayWrites"] = 0
		result["integrity"] = "ok"
		result["FK"] = "ok"
		for table, where := range map[string]string{"media_asset": "", "media_episode": "", "migration_episode_evidence": " WHERE hold=1", "acquisition_order": "", "transfer_execution": "", "discovered_resource": ""} {
			var n int
			if d.QueryRow("select count(*) from "+table+where).Scan(&n) == nil {
				result[table] = n
			}
		}
	}
	return json.NewEncoder(out).Encode(result)
}
