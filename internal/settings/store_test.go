package settings

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"automedia/internal/storage/db"
)

func openStore(t *testing.T, dir string) (*Store, *db.DualStore) {
	t.Helper()
	ds, e := db.OpenDualStore(context.Background(), dir)
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() {
		if e := ds.Close(context.Background()); e != nil {
			t.Error(e)
		}
	})
	return New(ds.Core), ds
}
func sqlWrite(t *testing.T, ds *db.DualStore, stm string, args ...any) {
	t.Helper()
	if e := ds.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, stm, args...); return e }); e != nil {
		t.Fatal(e)
	}
}
func str(c, v string) Change { b, _ := json.Marshal(v); return Change{Key: c, Value: b} }
func env(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}
func boot(t *testing.T, s *Store, env func(string) (string, bool)) Snapshot {
	t.Helper()
	st, e := s.Bootstrap(context.Background(), env)
	if e != nil {
		t.Fatal(e)
	}
	return st
}
func scalar(t *testing.T, ds *db.DualStore, q string, a ...any) string {
	t.Helper()
	var v string
	if e := ds.Core.ReadDB().QueryRow(q, a...).Scan(&v); e != nil {
		t.Fatal(e)
	}
	return v
}
func TestLegacyBootstrapRestartAndBackup(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	s, ds := openStore(t, dir)
	const ins = "INSERT INTO app_config(section,key,value_json,updated_at) VALUES(?,?,?,'before')"
	sqlWrite(t, ds, ins, "runtime_settings", "v7", `{"telegramAPIId":"123","telegramAPIHash":"FAKE-HASH","tmdbAPIKeyCleared":true,"jobRetentionDays":0,"tmdbUseProxy":false,"targetDir":"/formal","resourcePrewarmScope":"enabled"}`)
	sqlWrite(t, ds, ins, "telegram_session", "current", `{"session":"FAKE-SESSION"}`)
	sqlWrite(t, ds, ins, "player_subscriptions", "settings", `{"enabled":false,"name":"kept"}`)
	sqlWrite(t, ds, `WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<32) INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) SELECT 'fake-sub','before','fake-tv',1,n,'2020-01-01',1 FROM x`)
	lookup := env(map[string]string{"AUTOMEDIA_TMDB_API_KEY": "FAKE-ENV-KEY", "AUTOMEDIA_TMDB_USE_PROXY": "true", "AUTOMEDIA_CLOUD_MEDIA_ROOT": "/wrong", "AUTOMEDIA_LOCAL_STRM_ROOT": "/nas", "AUTOMEDIA_PANSOU_TOKEN": "FAKE-PS", "AUTOMEDIA_PAN115_COOKIE": "loose-cookie"})
	st := boot(t, s, lookup)
	if st.String("targetDir") != "/formal" || st.String("localMediaRoot") != "/nas" || st.String("embyMediaRoot") != "/nas" || st.String("tmdbAPIKey") != "" || st.State("tmdbAPIKey") != "cleared" || st.Bool("tmdbUseProxy") || st.Int("jobRetentionDays") != 0 || st.String("telegramAPIHash") != "FAKE-HASH" || st.String("pan115Cookie") != "" || !slices.Contains(st.BootstrapSkipped(), "pan115Cookie") || st.State("tempDir") != "unset" || st.Source("pansouToken") != "legacy-env" || st.Public()["resourcePrewarmScope"].Supported {
		t.Fatal("precedence/virtual default/legacy state mismatch")
	}
	got, e := s.Apply(ctx, st.Revision, []Change{{Key: "pansouToken", Clear: true}, str("tempDir", "/stage")})
	if e != nil {
		t.Fatal(e)
	}
	if got.State("pansouToken") != "cleared" || got.Revision != 2 {
		t.Fatal("clear missing")
	}
	if e = ds.Close(ctx); e != nil {
		t.Fatal(e)
	}
	s, ds = openStore(t, dir)
	now := boot(t, s, func(string) (string, bool) { t.Fatal("second startup consulted environment"); return "", false })
	if now.String("pansouToken") != "" || now.String("tempDir") != "/stage" || now.Revision != got.Revision {
		t.Fatal("restart lost saved values/clear/revision")
	}
	name, _, e := ds.BackupCore(ctx, t.TempDir(), time.Now(), 1)
	if e != nil {
		t.Fatal(e)
	}
	restore := t.TempDir()
	b, e := os.ReadFile(name)
	if e != nil {
		t.Fatal(e)
	}
	if e = os.WriteFile(filepath.Join(restore, "core.db"), b, 0600); e != nil {
		t.Fatal(e)
	}
	rs, rd := openStore(t, restore)
	restored, e := rs.Read(ctx)
	if e != nil || restored.Revision != 2 || restored.String("telegramAPIHash") != "FAKE-HASH" || restored.State("pansouToken") != "cleared" {
		t.Fatal("restored config mismatch", e)
	}
	for _, d := range []*db.DualStore{ds, rd} {
		if scalar(t, d, "SELECT count(*) FROM migration_episode_evidence WHERE hold=1") != "32" || scalar(t, d, "SELECT count(*) FROM historical_episode_protection") != "32" || scalar(t, d, "SELECT updated_at FROM app_config WHERE section='telegram_session'") != "before" || scalar(t, d, "SELECT value_json FROM app_config WHERE section='player_subscriptions'") != `{"enabled":false,"name":"kept"}` {
			t.Fatal("unrelated historical/owner state changed")
		}
	}
}
func TestConcurrentCASAndNoLostFields(t *testing.T) {
	ctx := context.Background()
	s, _ := openStore(t, t.TempDir())
	old := boot(t, s, nil)
	ch := make(chan bool, 12)
	var wg sync.WaitGroup
	for i := range 12 {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			_, e := s.Apply(ctx, old.Revision, []Change{str("localMediaRoot", fmt.Sprintf("/nas%d", i))})
			if e != nil && !errors.Is(e, ErrConflict) {
				t.Error(e)
			}
			ch <- e == nil
		}(i)
	}
	wg.Wait()
	close(ch)
	success := 0
	for ok := range ch {
		if ok {
			success++
		}
	}
	if success != 1 {
		t.Fatalf("winners %d", success)
	}
	cur, e := s.Read(ctx)
	if e != nil {
		t.Fatal(e)
	}
	next, e := s.Apply(ctx, cur.Revision, []Change{str("targetDir", "/formal")})
	if e != nil || next.String("localMediaRoot") != cur.String("localMediaRoot") {
		t.Fatal("partial mutation replaced unrelated key", e)
	}
	same, e := s.Apply(ctx, next.Revision, []Change{str("targetDir", "/formal")})
	if e != nil || same.Revision != next.Revision {
		t.Fatal("no-op consumed revision", e)
	}
}
func TestInvalidInputAtomicAndPublicRedaction(t *testing.T) {
	ctx := context.Background()
	s, d := openStore(t, t.TempDir())
	sqlWrite(t, d, "INSERT INTO app_config VALUES('runtime_settings','v7',?,'before')", `{"pansouAPIAddress":"https://example.test/search?token=FAKE-QUERY","telegramAPIHash":"FAKE-HASH","telegramAPIId":"123"}`)
	st := boot(t, s, env(map[string]string{"HTTP_PROXY": "http://u:FAKE-PRIVATE@proxy.example:8888", "AUTOMEDIA_TMDB_API_KEY": "FAKE-TMDB", "AUTOMEDIA_PAN115_COOKIE": "FAKE-COOKIE", "AUTOMEDIA_PAN115_DRIVE_ID": "FAKE-DRIVE"}))
	b, _ := json.Marshal(st.Public())
	logOutput := string(b) + fmt.Sprintf("%+v %#v %s", st, st, str("tmdbAPIKey", "FAKE-LOG"))
	if strings.Contains(logOutput, "FAKE-") {
		t.Fatal("public view/log contained private data")
	}
	if v, _ := json.Marshal(st); strings.Contains(string(v), "FAKE-") {
		t.Fatal("snapshot serialization leaked")
	}
	if _, e := json.Marshal(str("tmdbAPIKey", "FAKE-X")); e == nil {
		t.Fatal("mutation value can be serialized")
	}
	for _, bad := range []string{`{"a":1,"a":2}`, `{"a":{"b":0,"b":1}}`, `{}{}`, `[]`, `null`, `{"a":}`} {
		if _, e := ParseObject([]byte(bad)); e == nil {
			t.Errorf("invalid JSON accepted %s", bad)
		}
	}
	for _, bad := range [][]Change{
		{{Key: "FAKE-UNKNOWN", Value: json.RawMessage("1")}},
		{str("tempDir", "/stage"), {Key: "tempDir", Clear: true}},
		{{Key: "tmdbUseProxy", Value: json.RawMessage(" null ")}},
		{{Key: "jobRetentionDays", Value: json.RawMessage(`"1"`)}},
		{{Key: "logBufferSize", Value: json.RawMessage("99")}},
		{str("tempDir", "/a/../b")}, {str("targetDir", "/MediaTemp/sub")},
		{{Key: "pansouToken", Clear: true, Value: json.RawMessage(`"FAKE-X"`)}},
		{str("telegramAPIId", "456")}, {str("pan115DriveId", "wrong-other")}, {str("pan115Cookie", "FAKE-NEW")},
		{str("redirectBaseURL", "https://example.test/?token=FAKE-SIGNED")},
	} {
		_, e := s.Apply(ctx, st.Revision, bad)
		if !errors.Is(e, ErrInvalid) || strings.Contains(e.Error(), "FAKE-") {
			t.Fatal("invalid request was not rejected safely")
		}
	}
	now, e := s.Read(ctx)
	if e != nil || now.Revision != st.Revision || len(now.DiffKeys(st)) != 0 {
		t.Fatal("rejected edit changed data", e)
	}
}
func TestDuplicateNestedOrDamagedRowNeverOverwritten(t *testing.T) {
	ctx := context.Background()
	for _, bad := range []string{`{`, `{"tmdbUseProxy":"false"}`, `{"logBufferSize":100,"logBufferSize":1000}`, `null`, `{"futureField":"do not remove"}`} {
		s, d := openStore(t, t.TempDir())
		sqlWrite(t, d, "INSERT INTO app_config VALUES('runtime_settings','v7',?,'before')", bad)
		if _, e := s.Bootstrap(ctx, nil); !errors.Is(e, ErrCorrupt) {
			t.Fatal("bad legacy row not rejected", e)
		}
		if scalar(t, d, "SELECT value_json FROM app_config WHERE key='v7'") != bad || scalar(t, d, "SELECT count(*) FROM app_config") != "1" {
			t.Fatal("failed bootstrap mutated legacy rows")
		}
	}
	for _, stmt := range []string{"DELETE FROM app_config WHERE key='v7-registry-meta'", "DELETE FROM app_config WHERE key='v7'", "UPDATE app_config SET value_json='{}' WHERE key='v7'", "UPDATE app_config SET value_json='null' WHERE key='v7-registry-meta'"} {
		s, d := openStore(t, t.TempDir())
		st := boot(t, s, nil)
		sqlWrite(t, d, stmt)
		if _, e := s.Read(ctx); !errors.Is(e, ErrCorrupt) {
			t.Fatal("bad pair read", e)
		}
		if _, e := s.Apply(ctx, st.Revision, []Change{str("tempDir", "/new")}); !errors.Is(e, ErrCorrupt) {
			t.Fatal("overwrite damaged config", e)
		}
		if _, e := s.Bootstrap(ctx, env(map[string]string{"AUTOMEDIA_LOCAL_STRM_ROOT": "/other"})); !errors.Is(e, ErrCorrupt) {
			t.Fatal("corruption re-bootstrapped", e)
		}
	}
}
func TestPartialFailureAndMigrationBoundaries(t *testing.T) {
	ctx := context.Background()
	s, d := openStore(t, t.TempDir())
	if _, e := s.Bootstrap(ctx, env(map[string]string{"AUTOMEDIA_LOCAL_STRM_ROOT": "/x", "AUTOMEDIA_LOCAL_MEDIA_ROOT": "/y"})); !errors.Is(e, ErrInvalid) {
		t.Fatal("divergent aliases silently merged", e)
	}
	if n := scalar(t, d, "SELECT count(*) FROM app_config"); n != "0" {
		t.Fatal("partial bootstrap committed")
	}
	st := boot(t, s, env(map[string]string{"AUTOMEDIA_LOCAL_STRM_ROOT": "/x"}))
	try := func(src string, c []Change) error {
		return d.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, e := ApplyTx(ctx, tx, st.Revision, c, src); return e })
	}
	if e := try(SourceV6, []Change{str("localMediaRoot", "/old")}); !errors.Is(e, ErrConflict) {
		t.Fatal("legacy would overwrite current env", e)
	}
	if e := try(SourceImport, []Change{str("tmdbAPIKey", "FAKE-X")}); !errors.Is(e, ErrInvalid) {
		t.Fatal("portable import accepted secret", e)
	}
	if e := try(SourceImport, []Change{{Key: "tempDir", Clear: true}}); !errors.Is(e, ErrInvalid) {
		t.Fatal("portable import allowed explicit deletion", e)
	}
	changed := []Change{str("tempDir", "/old-stage")}
	preview, e := s.Preview(ctx, st.Revision, changed, SourceV6)
	if e != nil || preview.Source("tempDir") != SourceV6 || !slices.Equal(preview.DiffKeys(st), []string{"tempDir"}) {
		t.Fatal("preview", e)
	}
	if r, _ := s.Read(ctx); r.Revision != st.Revision {
		t.Fatal("preview mutated DB")
	}
	if e = try(SourceV6, changed); e != nil {
		t.Fatal(e)
	}
	cur, _ := s.Read(ctx)
	sqlWrite(t, d, "CREATE TRIGGER fail_meta BEFORE UPDATE ON app_config WHEN NEW.key='v7-registry-meta' BEGIN SELECT RAISE(ABORT,'FAKE-SECRET'); END")
	if _, e = s.Apply(ctx, cur.Revision, []Change{str("tmdbAPIKey", "FAKE-TMDB")}); !errors.Is(e, ErrUnavailable) || strings.Contains(e.Error(), "FAKE-") {
		t.Fatal("storage failure not safely reported")
	}
	if r, e := s.Read(ctx); e != nil || r.Revision != cur.Revision || r.State("tmdbAPIKey") != "unset" {
		t.Fatal("raw+metadata were not atomic", e)
	}
}

func TestChangingProviderOriginNeverBorrowsExistingSecret(t *testing.T) {
	ctx := context.Background()
	s, _ := openStore(t, t.TempDir())
	st := boot(t, s, env(map[string]string{"AUTOMEDIA_PANSOU_URL": "https://example.test", "AUTOMEDIA_PANSOU_TOKEN": "FAKE-OLD"}))
	change := str("pansouAPIAddress", "https://other.test")
	for _, patch := range [][]Change{{change}, {change, str("pansouToken", "FAKE-OLD")}} {
		if _, e := s.Apply(ctx, st.Revision, patch); !errors.Is(e, ErrInvalid) {
			t.Fatal("shared private token with different origin")
		}
	}
	st, e := s.Apply(ctx, st.Revision, []Change{str("pansouAPIAddress", "https://EXAMPLE.test:443/api")})
	if e != nil {
		t.Fatal(e)
	}
	st, e = s.Apply(ctx, st.Revision, []Change{change, {Key: "pansouToken", Clear: true}})
	if e != nil || st.String("pansouToken") != "" {
		t.Fatal("explicit clear failed", e)
	}
}

func TestBootstrapWillNotCrossBindLegacyEndpointOrDrive(t *testing.T) {
	s, d := openStore(t, t.TempDir())
	sqlWrite(t, d, "INSERT INTO app_config VALUES('runtime_settings','v7',?,'before')", `{"pansouAPIAddress":"https://chosen.test","pan115DriveId":"owned-2"}`)
	st := boot(t, s, env(map[string]string{"AUTOMEDIA_PANSOU_URL": "https://different.test", "AUTOMEDIA_PANSOU_TOKEN": "FAKE-ONLY-FOR-DIFFERENT", "AUTOMEDIA_PAN115_DRIVE_ID": "owned-1", "AUTOMEDIA_PAN115_COOKIE": "FAKE-ONLY-FOR-1"}))
	if st.String("pansouToken") != "" || st.String("pan115Cookie") != "" || !slices.Contains(st.BootstrapSkipped(), "pansouToken") {
		t.Fatal("bootstrap cross-bound credentials")
	}
}

func TestAllEffectiveRootValidationStopsBeforeActivation(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		raw string
		env map[string]string
	}{
		{`{"targetDir":"/Archive"}`, map[string]string{"AUTOMEDIA_CLOUD_TEMP_ROOT": "/Archive/stage"}},
		{`{"tempDir":"/"}`, nil},
		{`{"targetDir":"/MediaTemp"}`, nil},
		{`{"recycleDir":"/Archive"}`, map[string]string{"AUTOMEDIA_CLOUD_MEDIA_ROOT": "/Archive/lib"}},
	} {
		s, d := openStore(t, t.TempDir())
		sqlWrite(t, d, "INSERT INTO app_config VALUES('runtime_settings','v7',?,'before')", tc.raw)
		if _, e := s.Bootstrap(ctx, env(tc.env)); !errors.Is(e, ErrUnsafeCloudRoots) {
			t.Fatal("unsafe bootstrap", e)
		}
		if scalar(t, d, "SELECT value_json FROM app_config WHERE key='v7'") != tc.raw || scalar(t, d, "SELECT count(*) FROM app_config") != "1" {
			t.Fatal("unsafe bootstrap modified old data")
		}
		if _, e := s.Apply(ctx, 0, []Change{str("targetDir", "/new-media")}); e == nil {
			t.Fatal("unsafe uninitialized data editable")
		}
	}
	s, d := openStore(t, t.TempDir())
	st := boot(t, s, nil)
	// Simulate a matched, previously written but semantically unsafe pair.
	st.values["tempDir"] = "/"
	st.attrs["tempDir"] = attribute{"stored", SourceUser}
	if e := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { return persist(c, tx, st) }); e != nil {
		t.Fatal(e)
	}
	if _, e := s.Read(ctx); !errors.Is(e, ErrUnsafeCloudRoots) {
		t.Fatal("unsafe stored config read", e)
	}
	if _, e := s.Apply(ctx, st.Revision, []Change{str("targetDir", "/new-media")}); !errors.Is(e, ErrUnsafeCloudRoots) {
		t.Fatal("unsafe stored config modified", e)
	}
}
func TestTGSessionFenceRechecksPairInsideWriter(t *testing.T) {
	ctx := context.Background()
	s, d := openStore(t, t.TempDir())
	st := boot(t, s, nil)
	st, e := s.Apply(ctx, st.Revision, []Change{str("telegramAPIId", "11"), str("telegramAPIHash", "FAKE-OLD")})
	if e != nil {
		t.Fatal(e)
	}
	before := st
	sqlWrite(t, d, "INSERT INTO app_config VALUES('telegram_session','mtproto','FAKE-SESSION','keep')")
	ch := []Change{str("telegramAPIId", "22"), str("telegramAPIHash", "FAKE-NEW")}
	if _, e = s.Preview(ctx, st.Revision, ch, SourceUser); !errors.Is(e, ErrTelegramSessionActive) {
		t.Fatal("preview didn't flag active identity", e)
	}
	if _, e = s.Apply(ctx, st.Revision, ch); !errors.Is(e, ErrTelegramSessionActive) {
		t.Fatal("pair rotated with active session", e)
	}
	if scalar(t, d, "SELECT updated_at FROM app_config WHERE section='telegram_session'") != "keep" {
		t.Fatal("session modified")
	}
	st, e = s.Apply(ctx, st.Revision, []Change{str("tempDir", "/different")})
	if e != nil {
		t.Fatal(e)
	}
	txCheck := func(snapshot Snapshot) error {
		return d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { return CheckTelegramPairTx(c, tx, snapshot) })
	}
	if e = txCheck(before); e != nil {
		t.Fatal("unrelated config prevented session", e)
	}
	sqlWrite(t, d, "DELETE FROM app_config WHERE section='telegram_session'")
	st, e = s.Apply(ctx, st.Revision, ch)
	if e != nil {
		t.Fatal(e)
	}
	if e = txCheck(before); !errors.Is(e, ErrConflict) {
		t.Fatal("late old-pair session write allowed", e)
	}
	if e = txCheck(st); e != nil {
		t.Fatal(e)
	}
}

func TestProxyIsValidForAllConsumersBeforeBootstrapAndSave(t *testing.T) {
	ctx := context.Background()
	for _, bad := range []string{"http://x/path", "socks5://x/?", "https://x/?token=FAKE-PROXY", "http://x/#", "https://x/#frag", "http://x:0", "http://x:65536", "http://x:", "ftp://x"} {
		s, d := openStore(t, t.TempDir())
		_, e := s.Bootstrap(ctx, env(map[string]string{"HTTPS_PROXY": bad}))
		if e == nil || strings.Contains(e.Error(), "FAKE-") {
			t.Fatal("invalid proxy migrated or echoed")
		}
		if scalar(t, d, "SELECT count(*) FROM app_config") != "0" {
			t.Fatal("failed proxy bootstrap changed DB")
		}
		st := boot(t, s, nil)
		if _, e := s.Apply(ctx, st.Revision, []Change{str("httpProxy", bad)}); !errors.Is(e, ErrInvalid) {
			t.Fatal("invalid proxy saved")
		}
	}
	for _, valid := range []string{"http://proxy.test:80", "https://user:FAKE-PASS@proxy.test:443/", "socks5://[::1]:1080"} {
		s, _ := openStore(t, t.TempDir())
		st := boot(t, s, env(map[string]string{"HTTP_PROXY": valid, "HTTPS_PROXY": valid}))
		if st.Public()["httpProxy"].Value != nil || st.String("httpProxy") != valid {
			t.Fatal("proxy changed or private value exposed")
		}
		st, e := s.Apply(ctx, st.Revision, []Change{{Key: "httpProxy", Clear: true}})
		if e != nil || st.String("httpProxy") != "" {
			t.Fatal("explicit direct state not honored", e)
		}
	}
}

func TestBootstrapLegacyProxyCaseAliasesPreserveSingleTruth(t *testing.T) {
	ctx := context.Background()
	const valid = "http://user:fixture-only@127.0.0.1:23456"
	for _, envs := range []map[string]string{
		{"http_proxy": valid},
		{"https_proxy": valid},
		{"HTTP_PROXY": " ", "https_proxy": valid},
		{"HTTP_PROXY": valid, "HTTPS_PROXY": valid, "https_proxy": " " + valid + " ", "http_proxy": valid},
	} {
		s, _ := openStore(t, t.TempDir())
		st := boot(t, s, env(envs))
		if st.String("httpProxy") != valid || st.State("httpProxy") != "stored" || st.Source("httpProxy") != "legacy-env" || !st.Public()["httpProxy"].Configured || st.Public()["httpProxy"].Value != nil {
			t.Fatal("case alias lost, changed or exposed")
		}
		changed, e := s.Apply(ctx, st.Revision, []Change{{Key: "httpProxy", Clear: true}})
		if e != nil {
			t.Fatal(e)
		}
		again := boot(t, s, func(string) (string, bool) { t.Fatal("clear must never consult deployment aliases"); return "", false })
		if again.String("httpProxy") != "" || again.State("httpProxy") != "cleared" || again.Revision != changed.Revision {
			t.Fatal("clear was overridden after bootstrap")
		}
	}
	for _, envs := range []map[string]string{
		{"HTTP_PROXY": valid, "https_proxy": "http://user:conflict-only@127.0.0.1:12345"},
		{"http_proxy": valid, "https_proxy": "http://user:conflict-only@127.0.0.1:12345"},
	} {
		s, ds := openStore(t, t.TempDir())
		if _, e := s.Bootstrap(ctx, env(envs)); !errors.Is(e, ErrInvalid) || strings.Contains(e.Error(), "fixture-only") || strings.Contains(e.Error(), "conflict-only") {
			t.Fatal("conflicting aliases must fail without leaking values")
		}
		if scalar(t, ds, "SELECT count(*) FROM app_config") != "0" {
			t.Fatal("proxy conflict partially persisted")
		}
	}
	for _, legacy := range []string{"", valid} {
		s, ds := openStore(t, t.TempDir())
		raw, _ := json.Marshal(map[string]string{"httpProxy": legacy})
		sqlWrite(t, ds, "INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('runtime_settings','v7',?,'old')", string(raw))
		// Existing DB data, including a clear, wins even if old deployment
		// values conflict. The persisted owner is the sole source of truth.
		st := boot(t, s, env(map[string]string{"HTTP_PROXY": valid, "https_proxy": "http://127.0.0.1:9999"}))
		if st.String("httpProxy") != legacy || st.Source("httpProxy") != "legacy-v7" {
			t.Fatal("legacy setting overwritten by deployment aliases")
		}
		if legacy == "" && st.State("httpProxy") != "cleared" {
			t.Fatal("legacy clear lost")
		}
	}
}

func TestAiringOptInReopensWithoutChangingV71ConfigShape(t *testing.T) {
	s, d := openStore(t, t.TempDir())
	st := boot(t, s, nil)
	if st.Bool(observeKey) {
		t.Fatal("unexpected opt in")
	}
	st, e := s.Apply(context.Background(), st.Revision, []Change{{Key: observeKey, Value: json.RawMessage("true")}})
	if e != nil {
		t.Fatal(e)
	}
	if !boot(t, New(d.Core), nil).Bool(observeKey) {
		t.Fatal("lost opt in")
	}
	for _, k := range []string{rawKey, metaKey} {
		if strings.Contains(scalar(t, d, "SELECT value_json FROM app_config WHERE section='runtime_settings' AND key=?", k), observeKey) {
			t.Fatal("v7.1 cannot open these settings")
		}
	}
	if _, e = s.Apply(context.Background(), st.Revision, []Change{{Key: observeKey, Clear: true}}); e != nil {
		t.Fatal(e)
	}
	after := boot(t, New(d.Core), nil)
	if after.Bool(observeKey) || after.State(observeKey) != "cleared" {
		t.Fatal("explicit clear failed")
	}
}
