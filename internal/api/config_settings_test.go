package api

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func attachTestConfig(t *testing.T, s *Server, ds *db.DualStore) {
	t.Helper()
	st := settings.New(ds.Core)
	snap, e := st.Bootstrap(context.Background(), nil)
	if e != nil {
		t.Fatal(e)
	}
	s.AttachSettings(st, snap)
}
func seedLegacyHTTPSettings(t *testing.T, d *db.DualStore, raw string) {
	t.Helper()
	if raw == "" {
		return
	}
	if err := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "INSERT INTO app_config(section,key,value_json,updated_at) VALUES('runtime_settings','v7',?,'fixture')", raw)
		return err
	}); err != nil {
		t.Fatal(err)
	}
}
func settingsHTTP(t *testing.T) (*Server, *db.DualStore, *http.Cookie, string) {
	t.Helper()
	return settingsHTTPWithLegacy(t, "")
}
func settingsHTTPWithLegacy(t *testing.T, raw string) (*Server, *db.DualStore, *http.Cookie, string) {
	t.Helper()
	ctx := context.Background()
	d, e := db.OpenDualStore(ctx, t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { d.Close(ctx) })
	seedLegacyHTTPSettings(t, d, raw)
	s := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "test")
	attachTestConfig(t, s, d)
	s.AttachStore(d)
	cookie, csrf := loginForConfig(t, s)
	return s, d, cookie, csrf
}
func loginForConfig(t *testing.T, s *Server) (*http.Cookie, string) {
	r := configReq(s, "POST", "/api/v1/auth/login", `{"username":"automedia","password":"automedia"}`, nil, "")
	var out struct{ CSRFToken string }
	if json.Unmarshal(r.Body.Bytes(), &out) != nil || r.Code != 200 || len(r.Result().Cookies()) != 1 {
		t.Fatal("fixture login unavailable")
	}
	return r.Result().Cookies()[0], out.CSRFToken
}
func configReq(s *Server, method, path, body string, c *http.Cookie, csrf string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	if c != nil {
		r.AddCookie(c)
	}
	if csrf != "" {
		r.Header.Set("X-CSRF-Token", csrf)
	}
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	return w
}
func TestConfigAuthAndStrictCAS(t *testing.T) {
	s, _, c, csrf := settingsHTTP(t)
	const path = "/api/v1/settings"
	for _, p := range []string{path, path + "/export"} {
		if w := configReq(s, "GET", p, "", nil, ""); w.Code != 401 {
			t.Fatalf("unauth GET %s: %d", p, w.Code)
		}
	}
	for _, p := range []string{path, path + "/import/preview", path + "/import/apply"} {
		m := "POST"
		if p == path {
			m = "PATCH"
		}
		if w := configReq(s, m, p, "{}", c, ""); w.Code != 403 {
			t.Fatalf("missing CSRF %s: %d", p, w.Code)
		}
	}
	for _, x := range []struct {
		body string
		code int
	}{
		{`{"tempDir":"/one"}`, 428}, {`{"expectedRevision":1,"changes":{"tmdbAPIKey":"k","tmdbAPIKey":"never-echo-me"}}`, 400}, {`{"expectedRevision":1,"changes":{"unsupported":"never-echo-me"}}`, 400}, {`{"expectedRevision":1,"changes":{"tempDir":"/new","enableTgNotify":"notbool"}}`, 400}, {`{"expectedRevision":1,"changes":{"tempDir":"/new"},"extra":true}`, 400}, {`{"expectedRevision":1,"changes":{"tempDir":"/new"}} {}`, 400}, {`{"expectedRevision":1,"changes":{"tempDir":"/new","tmdbAPIKey":"never-echo-me"}}`, 200}, {`{"expectedRevision":1,"changes":{"tempDir":"/stale"}}`, 409},
	} {
		w := configReq(s, "PATCH", path, x.body, c, csrf)
		if w.Code != x.code || strings.Contains(w.Body.String(), "never-echo-me") {
			t.Fatalf("expected %d got %d", x.code, w.Code)
		}
	}
	w := configReq(s, "GET", path, "", c, csrf)
	var doc struct {
		Revision, EffectiveRevision int64
		RestartRequiredKeys         []string
		Fields                      map[string]map[string]any
	}
	if e := json.Unmarshal(w.Body.Bytes(), &doc); e != nil || doc.Revision != 2 || doc.EffectiveRevision != 1 || len(doc.RestartRequiredKeys) != 2 || doc.Fields["tempDir"]["value"] != "/new" || doc.Fields["tmdbAPIKey"]["configured"] != true || doc.Fields["tmdbAPIKey"]["value"] != nil || doc.Fields["enableTgIntake"]["supported"] != false {
		t.Fatalf("invalid settings response: %v", e)
	}
	if s.effectiveConfig.String("tempDir") == "/new" || strings.Contains(w.Body.String(), "never-echo-me") {
		t.Fatal("promoted unapplied settings or leaked credential")
	}
	w = configReq(s, "PATCH", path, `{"expectedRevision":2,"changes":{"tmdbAPIKey":null}}`, c, csrf)
	if w.Code != 200 {
		t.Fatal(w.Code)
	}
	snap, e := s.configStore.Read(context.Background())
	if e != nil || snap.State("tmdbAPIKey") != "cleared" || snap.String("tempDir") != "/new" {
		t.Fatal("partial save/clear lost previous state")
	}
}
func TestPortableSettingsPreviewConfirmAndReplay(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	const path = "/api/v1/settings"
	call := func(p, b string) *httptest.ResponseRecorder { return configReq(s, "POST", path+p, b, c, csrf) }
	for _, body := range []string{
		`{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"telegramAPIHash":"never-echo-me"}}}`,
		`{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"enableTgIntake":true}}}`,
		`{"expectedRevision":1,"manifestText":"{\u0022format\u0022:\u0022automedia.settings.v1\u0022,\u0022settings\u0022:{\u0022tempDir\u0022:\u0022/x\u0022,\u0022tempDir\u0022:\u0022/y\u0022}}"}`,
		`{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"tempDir":null}}}`,
		`{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"tempDir":"/one","jobRetentionDays":"invalid"}},"selectedKeys":["tempDir"]}`,
	} {
		w := call("/import/preview", body)
		if w.Code != 400 || strings.Contains(w.Body.String(), "never-echo-me") {
			t.Fatalf("bad manifest accepted: %d", w.Code)
		}
	}
	w := call("/import/preview", `{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"tempDir":"/one","logBufferSize":3000}},"selectedKeys":["tempDir"]}`)
	var p struct {
		PreviewID   string
		ChangedKeys []string
		Changes     []map[string]any
	}
	if e := json.Unmarshal(w.Body.Bytes(), &p); e != nil || w.Code != 200 || len(p.PreviewID) != 64 || len(p.ChangedKeys) != 1 || p.ChangedKeys[0] != "tempDir" || len(p.Changes) != 1 || p.Changes[0]["before"] != "/MediaTemp" {
		t.Fatalf("preview failed: %d %v", w.Code, e)
	}
	snap, e := s.configStore.Read(context.Background())
	if e != nil || snap.Revision != 1 {
		t.Fatal("preview wrote settings")
	}
	confirm := `{"previewId":"` + p.PreviewID + `","confirm":true}`
	if w = call("/import/apply", strings.Replace(confirm, "true", "false", 1)); w.Code != 400 {
		t.Fatal(w.Code)
	}
	if w = call("/import/apply", strings.Replace(confirm, `}`, `,"changes":{"tempDir":"/other"}}`, 1)); w.Code != 400 {
		t.Fatal(w.Code)
	}
	c2, csrf2 := loginForConfig(t, s)
	if w = configReq(s, "POST", path+"/import/apply", confirm, c2, csrf2); w.Code != 410 {
		t.Fatal("cross-session consumed preview")
	}
	if w = call("/import/apply", confirm); w.Code != 200 || !strings.Contains(w.Body.String(), `"replayed":false`) {
		t.Fatal(w.Code, w.Body.String())
	}
	// Restart with same persistent DB: consumed receipt survives loss of preview cache.
	other := NewServer(lifecycle.NewManager(), NewSSEHub(), nil, "", "test")
	attachTestConfig(t, other, d)
	other.AttachStore(d)
	if w = configReq(other, "POST", path+"/import/apply", confirm, c, csrf); w.Code != 200 || !strings.Contains(w.Body.String(), `"replayed":true`) {
		t.Fatal("receipt not idempotent", w.Code, w.Body.String())
	}
	snap, e = s.configStore.Read(context.Background())
	if e != nil || snap.Revision != 2 || snap.String("tempDir") != "/one" || snap.State("logBufferSize") != "unset" {
		t.Fatal("unexpected import fields")
	}
	if w = configReq(s, "GET", path+"/export", "", c, csrf); w.Code != 200 || !strings.Contains(w.Body.String(), `"settings":{"tempDir":"/one"}`) {
		t.Fatal("bad portable export", w.Code, w.Body.String())
	}
}
func TestConfigStaleAndExpiredPreview(t *testing.T) {
	s, _, c, csrf := settingsHTTP(t)
	const p = "/api/v1/settings/import/"
	for _, expire := range []bool{true, false} {
		w := configReq(s, "POST", p+"preview", `{"manifest":{"format":"automedia.settings.v1","settings":{"tempDir":"/one"}},"expectedRevision":1}`, c, csrf)
		var data struct{ PreviewID string }
		if json.Unmarshal(w.Body.Bytes(), &data) != nil || w.Code != 200 {
			t.Fatal(w.Code)
		}
		code := 409
		if expire {
			code = 410
			s.configPreviews.mu.Lock()
			v := s.configPreviews.data[data.PreviewID]
			v.until = time.Now()
			s.configPreviews.data[data.PreviewID] = v
			s.configPreviews.mu.Unlock()
		} else {
			w = configReq(s, "PATCH", "/api/v1/settings", `{"changes":{"tempDir":"/another"},"expectedRevision":1}`, c, csrf)
			if w.Code != 200 {
				t.Fatal(w.Code)
			}
		}
		w = configReq(s, "POST", p+"apply", `{"confirm":true,"previewId":"`+data.PreviewID+`"}`, c, csrf)
		if w.Code != code {
			t.Fatal(w.Code)
		}
	}
}

func TestConfigImportReceiptFailureDoesNotCommitSettings(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	p := configReq(s, "POST", "/api/v1/settings/import/preview", `{"expectedRevision":1,"manifestText":"{\"format\":\"automedia.settings.v1\",\"settings\":{\"logBufferSize\":1234}}"}`, c, csrf)
	var out struct{ PreviewID string }
	if json.Unmarshal(p.Body.Bytes(), &out) != nil || p.Code != 200 {
		t.Fatalf("positive manifestText failed: %d", p.Code)
	}
	if e := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `CREATE TRIGGER simulate_receipt_failure BEFORE INSERT ON app_config WHEN NEW.section='config_import_receipts' BEGIN SELECT RAISE(ABORT,'fixture_private_error'); END`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	b := `{"previewId":"` + out.PreviewID + `","confirm":true}`
	w := configReq(s, "POST", "/api/v1/settings/import/apply", b, c, csrf)
	if w.Code != 503 || strings.Contains(w.Body.String(), "fixture_private_error") {
		t.Fatal(w.Code)
	}
	prev, e := s.configStore.Read(context.Background())
	if e != nil || prev.Revision != 1 || prev.State("logBufferSize") != "unset" {
		t.Fatal("receipt insert failure changed registry")
	}
	if e := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `DROP TRIGGER simulate_receipt_failure`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	const N = 8
	results := make(chan *httptest.ResponseRecorder, N)
	for i := 0; i < N; i++ {
		go func() { results <- configReq(s, "POST", "/api/v1/settings/import/apply", b, c, csrf) }()
	}
	fresh := 0
	for i := 0; i < N; i++ {
		w := <-results
		if w.Code != 200 {
			t.Fatal(w.Code, w.Body.String())
		}
		if strings.Contains(w.Body.String(), `"replayed":false`) {
			fresh++
		}
	}
	if fresh != 1 {
		t.Fatalf("%d commits", fresh)
	}
}
func TestConfigUnavailableDuringCorruptionAndNoPrivateExport(t *testing.T) {
	s, d, c, csrf := settingsHTTPWithLegacy(t, `{"tgBotToken":"private-bot"}`)
	const path = "/api/v1/settings"
	w := configReq(s, "PATCH", path, `{"expectedRevision":1,"changes":{"httpProxy":"http://name:never-echo-me@127.0.0.1:9999","embyURL":"https://secret-service.invalid/path-private"}}`, c, csrf)
	if w.Code != 200 {
		t.Fatal(w.Code)
	}
	w = configReq(s, "GET", path+"/export", "", c, csrf)
	for _, v := range []string{"never-echo-me", "secret-service", "path-private", "private-bot"} {
		if strings.Contains(w.Body.String(), v) {
			t.Fatalf("portable export leaked field %s", v)
		}
	}
	if e := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `UPDATE app_config SET value_json='{"x":"synthetic-corruption"}' WHERE section='runtime_settings' AND key='v7'`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	for _, p := range []string{path, path + "/export"} {
		w = configReq(s, "GET", p, "", c, csrf)
		if w.Code != 503 || strings.Contains(w.Body.String(), "synthetic-corruption") {
			t.Fatalf("corruption masquerades as defaults: %d", w.Code)
		}
	}
}

func TestPortableOrdinarySettingsCoverageAndRedactions(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"jobRetentionDays":73}`)
	const p = "/api/v1/settings"
	cfg := `{"expectedRevision":1,"changes":{"tmdbUseProxy":false,"tmdbAPIBaseURL":"https://api.tmdb.org/3","playBaseURL":"/proxy/play","embyURL":"https://hidden.invalid/private","tmdbAPIKey":"never-publish-key"}}`
	if w := configReq(s, "PATCH", p, cfg, c, csrf); w.Code != 200 {
		t.Fatal(w.Code)
	}
	e := configReq(s, "GET", p+"/export", "", c, csrf)
	raw := e.Body.String()
	var export struct {
		Settings  map[string]any
		Omissions []portableOmission
	}
	if e.Code != 200 || json.Unmarshal(e.Body.Bytes(), &export) != nil || len(export.Settings) != 3 || export.Settings["tmdbUseProxy"] != false || export.Settings["playBaseURL"] != "/proxy/play" || len(export.Omissions) != 3 || strings.Contains(raw, "hidden.invalid") || strings.Contains(raw, "never-publish-key") {
		t.Fatal("malformed portable redaction report")
	}
	rb, _ := json.Marshal(map[string]any{"expectedRevision": 2, "manifestText": raw})
	w := configReq(s, "POST", p+"/import/preview", string(rb), c, csrf)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"changedKeys":[]`) {
		t.Fatalf("export did not round trip: %d", w.Code)
	}
	for _, bad := range []string{
		`{"format":"automedia.settings.v1","settings":{"playBaseURL":"/proxy/secret-token"}}`,
		`{"format":"automedia.settings.v1","settings":{"tmdbAPIBaseURL":"https://hidden.invalid/secret-token"}}`,
		`{"format":"automedia.settings.v1","settings":{},"omissions":[{"key":"tmdbAPIKey","configured":true,"reason":"private","value":"secret-token"}]}`,
	} {
		b, _ := json.Marshal(map[string]any{"expectedRevision": 2, "manifestText": bad})
		w = configReq(s, "POST", p+"/import/preview", string(b), c, csrf)
		if w.Code != 400 || strings.Contains(w.Body.String(), "secret-token") {
			t.Fatal("unsafe import")
		}
	}
}
func TestTelegramLoginCredentialChangeFenced(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	const p = "/api/v1/settings"
	if w := configReq(s, "PATCH", p, `{"expectedRevision":1,"changes":{"telegramAPIId":"99","telegramAPIHash":"fixture-A"}}`, c, csrf); w.Code != 200 {
		t.Fatal(w.Code)
	}
	attachTestConfig(t, s, d)
	old := &coreTelegramSessionStore{store: d, effective: s.effectiveConfig}
	if e := old.SaveSession(context.Background(), []byte("fixture-active")); e != nil {
		t.Fatal(e)
	}
	change := `{"expectedRevision":2,"changes":{"telegramAPIId":"199","telegramAPIHash":"fixture-B"}}`
	w := configReq(s, "PATCH", p, change, c, csrf)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "先退出") {
		t.Fatalf("active login not protected: %d", w.Code)
	}
	if e := old.ClearSession(context.Background()); e != nil {
		t.Fatal(e)
	}
	if w = configReq(s, "PATCH", p, change, c, csrf); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if e := s.checkTelegramPair(context.Background()); e == nil {
		t.Fatal("old login permitted")
	}
	if e := old.SaveSession(context.Background(), []byte("delayed")); !errors.Is(e, settings.ErrConflict) {
		t.Fatal("late session callback accepted", e)
	}
	v, e := old.LoadSession(context.Background())
	if e != nil || len(v) != 0 {
		t.Fatal("session created by wrong credentials")
	}
}

func TestGenericSettingsCannotRebindDeploymentDrive(t *testing.T) {
	s, _, c, csrf := settingsHTTP(t)
	const p = "/api/v1/settings"
	for _, key := range []string{"pan115Cookie", "pan115DriveId", "pan115LoginApp", "pan115UserAgent"} {
		w := configReq(s, "PATCH", p, `{"expectedRevision":1,"changes":{"tempDir":"/untouched","`+key+`":"never-echo-me"}}`, c, csrf)
		if w.Code != 409 || strings.Contains(w.Body.String(), "never-echo-me") {
			t.Fatalf("generic patch accepted %s", key)
		}
	}
	w := configReq(s, "GET", p, "", c, csrf)
	var doc struct {
		Revision int64
		Fields   map[string]struct{ Editable bool }
	}
	if json.Unmarshal(w.Body.Bytes(), &doc) != nil || doc.Revision != 1 || doc.Fields["pan115DriveId"].Editable || !doc.Fields["tempDir"].Editable {
		t.Fatal("incorrect edit capability")
	}
}
