package configmigration

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	_ "modernc.org/sqlite"
	"strings"
	"testing"
)

func TestReadV68ColdProjectionWithRestrictedColumns(t *testing.T) {
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`CREATE TABLE telegram_channel(id TEXT,channel_id TEXT,title TEXT,username TEXT,kind TEXT,category TEXT,trust_score INTEGER,enabled BOOLEAN,last_message_id INTEGER,access_state TEXT);
 INSERT INTO telegram_channel VALUES ('ch1','871','PRIVATE title',NULL,'private','cat',91,1,99999,'available');
 CREATE TABLE external_source(id TEXT,name TEXT,kind TEXT,enabled INT,credential_ref TEXT,token_configured INT,enclosure_enabled INT,address TEXT);
 INSERT INTO external_source VALUES ('rss1','PRIVATE feed','rss',1,'PRIVATE.ref',0,1,'https://PRIVATE.oldhost');
 CREATE TABLE automation_schedule(id TEXT,cron TEXT,enabled BOOLEAN,next_run_at TEXT);
 INSERT INTO automation_schedule VALUES('resource.refresh','0 */6 * * *',1,'never-copy');
 CREATE TABLE asset_scan_schedule(root_id TEXT,interval_seconds INTEGER,enabled INTEGER,next_scan_at TEXT);
 INSERT INTO asset_scan_schedule VALUES('r1',900,1,'never-copy');
 PRAGMA query_only=ON;`)
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	tx, err := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	s, tgt := baseline()
	cfg := []byte(`{"tempDir":"/MediaTemp","httpProxy":"http://PRIVATE-pass@local","enableTgIntake":true,"consolePassword":"PRIVATE-password"}`)
	refs := map[string]bool{"pansou.api_token": true, "telegram.bot.token": true, "unknown_private_key": true}
	wantRefs := map[string]bool{"pansou.api_token": true, "telegram.bot.token": true}
	rb, _ := json.Marshal(wantRefs)
	ev := s.Evidence
	ev.ConfigSHA256 = hash(cfg)
	ev.CredentialIndexSHA256 = hash(rb)
	src, err := ReadSource(ctx, tx, cfg, refs, ev, "Asia/Shanghai")
	if err != nil {
		t.Fatal(err)
	}
	if len(src.Channels) != 1 || len(src.Feeds) != 1 || len(src.Schedules) != 1 || len(src.Inventories) != 1 || !src.Feeds[0].HasPrivateReference || src.Feeds[0].TokenConfigured || src.Channels[0].Trust != 91 {
		t.Fatal("source projection wrong")
	}
	if src.Config["consolePassword"] != nil || string(src.Config["httpProxy"]) != `"configured"` {
		t.Fatal("copied forbidden config")
	}
	p, err := Preview(src, tgt)
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(p)
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{"PRIVATE", "never-copy", "99999", "https://", "871\""} {
		if strings.Contains(string(data), bad) {
			t.Fatal("source detail exposed")
		}
	}
	srcJSON, _ := json.Marshal(src)
	for _, bad := range []string{"PRIVATE.ref", "PRIVATE-pass", "PRIVATE-password", "PRIVATE.oldhost", "never-copy", "99999", "unknown_private_key"} {
		if strings.Contains(string(srcJSON), bad) {
			t.Fatal("forbidden source evidence accessed")
		}
	}
	ev.ConfigSHA256 = hash([]byte("wrong"))
	if _, err := ReadSource(ctx, tx, cfg, refs, ev, "UTC"); !errors.Is(err, ErrEvidence) {
		t.Fatal("config digest unverified")
	}
	ev.ConfigSHA256 = hash(cfg)
	ev.CredentialIndexSHA256 = hash([]byte("wrong"))
	if _, err := ReadSource(ctx, tx, cfg, refs, ev, "UTC"); !errors.Is(err, ErrEvidence) {
		t.Fatal("index digest unverified")
	}
	if _, err := tx.ExecContext(ctx, `UPDATE telegram_channel SET enabled=0`); err == nil {
		t.Fatal("fixture not read-only")
	}
}
func TestEnvelopeRejectsAmbiguousSecretsAndOversize(t *testing.T) {
	s, target := baseline()
	b, _ := json.Marshal(struct {
		Source Source
		Target Target
	}{s, target})
	if _, _, e := ReadEnvelope(strings.NewReader(string(b))); e != nil {
		t.Fatal(e)
	}
	for _, raw := range []string{
		`{"Source":{},"Source":{}}`, `{"Source":{"Config":{"tempDir":1,"tempDir":2}}}`,
		`{"Source":{"CredentialPresence":{"strm-sign.key":true}}}`,
		`{"Source":{"Config":{"adminPassword":"PRIVATE"}}}`,
		`{"Source":{"SecretFile":"/data/secrets.json"}}`, `{} {}`, strings.Repeat(" ", maxProjectionBytes+1),
	} {
		if _, _, e := ReadEnvelope(strings.NewReader(raw)); !errors.Is(e, ErrInput) {
			t.Fatal("invalid envelope accepted")
		}
	}
}
