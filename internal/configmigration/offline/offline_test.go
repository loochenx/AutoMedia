package offline

import (
	"automedia/internal/configmigration"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"automedia/internal/storage/schema"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func bytesFile(t *testing.T, p string) []byte {
	t.Helper()
	b, e := os.ReadFile(p)
	if e != nil {
		t.Fatal(e)
	}
	return b
}
func put(t *testing.T, p string, b []byte) {
	t.Helper()
	if e := os.WriteFile(p, b, 0600); e != nil {
		t.Fatal(e)
	}
}
func jsonFile(t *testing.T, p string, v any) string {
	t.Helper()
	b, e := json.Marshal(v)
	if e != nil {
		t.Fatal(e)
	}
	put(t, p, b)
	return sum(b)
}
func query(t *testing.T, d *sql.DB, q string) int {
	t.Helper()
	var n int
	if e := d.QueryRow(q).Scan(&n); e != nil {
		t.Fatal(e)
	}
	return n
}
func fixture(t *testing.T) (Inputs, Manifest) {
	t.Helper()
	tmp := t.TempDir()
	ctx := context.Background()
	in := Inputs{V7Instance: sum([]byte("fixture-target")), V6DB: filepath.Join(tmp, "previous.frozen.db"), V7DB: filepath.Join(tmp, "next.frozen.db"), Config: filepath.Join(tmp, "config.json"), CredentialIndex: filepath.Join(tmp, "credential-presence.json"), Manifest: filepath.Join(tmp, "manifest.json")}
	old, e := sql.Open("sqlite", in.V6DB)
	if e != nil {
		t.Fatal(e)
	}
	_, e = old.Exec(`CREATE TABLE telegram_channel(id,channel_id,title,username,kind,category,trust_score,enabled);
 INSERT INTO telegram_channel VALUES('old-ch','12345','sample',NULL,'private',NULL,75,1);
 CREATE TABLE external_source(id,name,kind,enabled,credential_ref,token_configured,enclosure_enabled);
 INSERT INTO external_source VALUES('old-feed','sample','rss',1,'opaque-ref',0,0);
 CREATE TABLE automation_schedule(id,cron,enabled);CREATE TABLE asset_scan_schedule(root_id,interval_seconds,enabled)`)
	if e != nil {
		t.Fatal(e)
	}
	if old.Close() != nil {
		t.Fatal("close")
	}
	next, e := sql.Open("sqlite", in.V7DB)
	if e != nil {
		t.Fatal(e)
	}
	next.SetMaxOpenConns(1)
	if _, e = next.Exec(schema.CoreV1 + "\n" + schema.HistoryCatalog + "\n" + schema.HistoryHold); e != nil {
		t.Fatal(e)
	}
	_, e = next.Exec(`INSERT INTO app_config(section,key,value_json,updated_at) VALUES('telegram_session','current','{"session":"PRIVATE-fake-session"}','before'),('cloud_drive','v6_imported','{"marker":"private-fake-115"}','before'),('player_subscriptions','settings','{"enabled":false}','before');
 WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<32) INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) SELECT 'fake-sub','before','fake-tv',1,n,'2020-01-01',1 FROM x;`)
	if e != nil {
		t.Fatal(e)
	}
	pool := db.NewSingleWriterPool("memory-source", next, next, 1)
	st, e := settings.New(pool).Bootstrap(ctx, func(k string) (string, bool) {
		if k == "AUTOMEDIA_CLOUD_TEMP_ROOT" {
			return "/MediaTemp", true
		}
		return "", false
	})
	if e != nil {
		t.Fatal(e)
	}
	if e = pool.Close(ctx); e != nil {
		t.Fatal(e)
	}
	cfg := []byte(`{"logBufferSize":5000,"tempDir":"/MediaTemp","enableTgIntake":true}`)
	put(t, in.Config, cfg)
	refs := map[string]bool{"telegram.bot.token": true}
	rh := jsonFile(t, in.CredentialIndex, refs)
	m := Manifest{Format: "automedia-v68-recovery-copy/1", CredentialIndexFileSHA256: rh, V6: configmigration.Evidence{SourceInstance: sum([]byte("old")), Cutoff: time.Date(2026, 12, 28, 15, 10, 54, 0, time.UTC), ConfigSHA256: sum(cfg), DatabaseSHA256: sum(bytesFile(t, in.V6DB)), CredentialIndexSHA256: rh}, V7Instance: in.V7Instance, V7DatabaseSHA256: sum(bytesFile(t, in.V7DB)), V7Revision: st.Revision, V6Zone: "Asia/Shanghai", V7Zone: "Asia/Shanghai", VerifiedCollections: map[string]bool{"telegram_channels": true, "external_sources": true}}
	in.ManifestSHA256 = jsonFile(t, in.Manifest, m)
	return in, m
}
func TestOnlyNewCopyAndRepeatReceipt(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	before := sum(bytesFile(t, in.V7DB))
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer func() {
		if c.sql != nil {
			_, _ = c.Close(false)
		}
	}()
	p, e := c.Preview(ctx)
	if e != nil {
		t.Fatal(e)
	}
	keys := []string{"logBufferSize", "telegram_channels:" + sum([]byte("old-ch")), "external_sources:" + sum([]byte("old-feed"))}
	if p.Counts[configmigration.DisabledDraft] != 2 || p.Counts[configmigration.Recover] != 1 {
		t.Fatal(p.Counts)
	}
	if _, e = c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, []string{"enableTgIntake"}); !errors.Is(e, configmigration.ErrSelection) {
		t.Fatal("activation accepted", e)
	}
	rc, e := c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, keys)
	if e != nil || rc.Already || rc.Before != 1 || rc.After != 2 || rc.Scalars != 1 || rc.Drafts != 2 {
		t.Fatal(rc, e)
	}
	if query(t, c.sql, `SELECT COUNT(*) FROM app_config WHERE section IN ('telegram_channels','external_sources','operation_schedule','inventory_schedule')`) != 0 {
		t.Fatal("live collection touched")
	}
	if query(t, c.sql, `SELECT COUNT(*) FROM migration_episode_evidence WHERE hold=1`) != 32 {
		t.Fatal("altered held records")
	}
	if query(t, c.sql, `SELECT COUNT(*) FROM app_config WHERE section IN ('cloud_drive','player_subscriptions','telegram_session') AND updated_at='before'`) != 3 {
		t.Fatal("changed protected state")
	}
	if query(t, c.sql, `SELECT COUNT(*) FROM app_config WHERE section='v6_recovery_disabled_drafts' AND (json_type(value_json,'$.enabled') IS NOT NULL OR json_type(value_json,'$.token') IS NOT NULL)`) != 0 {
		t.Fatal("draft executable or credential-bearing")
	}
	rc, e = c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, []string{keys[2], keys[1], keys[0]})
	if e != nil || !rc.Already || rc.After != 2 {
		t.Fatal("not idempotent", e)
	}
	if _, e = c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, keys[:1]); !errors.Is(e, ErrApproval) {
		t.Fatal("reused approval for different selection")
	}
	if query(t, c.sql, `SELECT COUNT(*) FROM app_config WHERE section='v6_recovery_copy_receipts'`) != 1 {
		t.Fatal("receipt duplication")
	}
	output, e := c.Close(true)
	if e != nil || output == in.V7DB {
		t.Fatal("unsafe output")
	}
	t.Cleanup(func() { _ = os.RemoveAll(filepath.Dir(output)) })
	st, e := os.Stat(output)
	if e != nil || st.Mode().Perm() != 0600 {
		t.Fatal("public copy")
	}
	if before != sum(bytesFile(t, in.V7DB)) || m.V6.DatabaseSHA256 != sum(bytesFile(t, in.V6DB)) {
		t.Fatal("input changed")
	}
}
func TestFailedReceiptRollsBackAndStaleCollectionRejects(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close(false)
	p, e := c.Preview(ctx)
	if e != nil {
		t.Fatal(e)
	}
	// Simulated fault after scalar write + draft insert, before commit.
	if _, e = c.sql.Exec("CREATE TRIGGER fail_receipt BEFORE INSERT ON app_config WHEN NEW.section='v6_recovery_copy_receipts' BEGIN SELECT RAISE(ABORT,'SENSITIVE-fake'); END;"); e != nil {
		t.Fatal(e)
	}
	ks := []string{"logBufferSize", "telegram_channels:" + sum([]byte("old-ch"))}
	if _, e = c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, ks); e == nil || strings.Contains(e.Error(), "SENSITIVE") {
		t.Fatal("injected write failure/leak")
	}
	if query(t, c.sql, `SELECT json_extract(value_json,'$.revision') FROM app_config WHERE key='v7-registry-meta'`) != 1 || query(t, c.sql, `SELECT count(*) FROM app_config WHERE section IN ('v6_recovery_copy_receipts','v6_recovery_disabled_drafts')`) != 0 {
		t.Fatal("partial commit")
	}
	_, e = c.sql.Exec(`DROP TRIGGER fail_receipt; INSERT INTO app_config VALUES('telegram_channels','other','{"channelId":"12345"}','later')`)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, ks); !errors.Is(e, configmigration.ErrChanged) {
		t.Fatal("stale collection", e)
	}
}
func TestRejectLiveWrongProofAndMissingDeletionEvidence(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	for _, change := range []func(*Inputs){func(i *Inputs) { i.V7DB = filepath.Join(filepath.Dir(i.V7DB), "core.db") }, func(i *Inputs) { i.CredentialIndex = filepath.Join(filepath.Dir(i.Manifest), "secrets.json") }, func(i *Inputs) { i.ManifestSHA256 = sum([]byte("wrong")) }, func(i *Inputs) { i.V7Instance = sum([]byte("other")) }} {
		bad := in
		change(&bad)
		if _, e := New(ctx, bad); e == nil {
			t.Fatal("accepted unsafe input")
		}
	}
	put(t, in.V6DB+"-wal", nil)
	if _, e := New(ctx, in); e == nil {
		t.Fatal("accepted live WAL")
	}
	if os.Remove(in.V6DB+"-wal") != nil {
		t.Fatal("cleanup")
	}
	m.VerifiedCollections = nil
	in.ManifestSHA256 = jsonFile(t, in.Manifest, m)
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close(false)
	p, e := c.Preview(ctx)
	if e != nil || p.Counts[configmigration.DisabledDraft] != 0 || p.Counts[configmigration.Recover] != 1 {
		t.Fatalf("missing tombstone coverage must allow scalar only: %v %v", p.Counts, e)
	}
}
