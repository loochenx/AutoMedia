package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/settings"
)

const settingsPath = "/api/v1/settings"

func TestConfigReviewUnsupportedIsReadableButNeverEditable(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"jobRetentionDays":73,"tgBotToken":"synthetic-bot-fixture"}`)
	for _, draft := range []string{`{"jobRetentionDays":0}`, `{"tgBotToken":null}`, `{"enableTgIntake":true,"tempDir":"/changed"}`} {
		w := configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":`+draft+`}`, c, csrf)
		if w.Code != 400 {
			t.Fatal(w.Code)
		}
	}
	w := configReq(s, "GET", settingsPath, "", c, csrf)
	var body struct {
		Revision int64
		Fields   map[string]apiSettingField
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Revision != 1 || body.Fields["tempDir"].Value != "/MediaTemp" || body.Fields["jobRetentionDays"].Value != float64(73) || !body.Fields["tgBotToken"].Configured || strings.Contains(w.Body.String(), "synthetic-bot-fixture") {
		t.Fatal("historical data lost or disclosed")
	}
	for k, f := range body.Fields {
		if !f.Supported && f.Editable {
			t.Fatalf("unsupported %s claimed editable", k)
		}
	}
}
func TestConfigReviewPreviewHonorsEffectiveDefaultsAndRedactsPrivateBefore(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"tmdbAPIBaseURL":"https://origin.example.test/internal-fixture","playBaseURL":"https://origin.example.test/personal-play-fixture"}`)
	w := configReq(s, "POST", settingsPath+"/import/preview", `{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"tmdbAPIBaseURL":"https://api.tmdb.org/3","playBaseURL":"/proxy/play","logBufferSize":2000,"tmdbUseProxy":false}}}`, c, csrf)
	var p struct {
		Changes []struct {
			Key                             string
			Before                          any
			BeforeRedacted, RestartRequired bool
		}
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &p) != nil || len(p.Changes) != 4 || strings.Contains(w.Body.String(), "origin.example.test") || strings.Contains(w.Body.String(), "fixture") {
		t.Fatal("unsafe or invalid preview", w.Code)
	}
	for _, d := range p.Changes {
		if d.Key == "tmdbAPIBaseURL" || d.Key == "playBaseURL" {
			if !d.BeforeRedacted || d.Before != nil || !d.RestartRequired {
				t.Fatalf("private before value: %s", d.Key)
			}
		} else if d.BeforeRedacted || d.RestartRequired {
			t.Fatalf("default needs restart: %s", d.Key)
		}
	}
	w = configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":{"tmdbUseProxy":false,"logBufferSize":2000}}`, c, csrf)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"restartRequiredKeys":[]`) || !strings.Contains(w.Body.String(), `"revision":2`) {
		t.Fatal("default changed boot value", w.Code)
	}
}
func TestConfigReviewLegacyRootRemainsLocalAndExportRoundTrips(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":"/","embyMediaRoot":"/","tempDir":"/stage"}`)
	w := configReq(s, "GET", settingsPath+"/export", "", c, csrf)
	var data struct {
		Settings  map[string]any
		Omissions []portableOmission
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &data) != nil || len(data.Settings) != 1 || len(data.Omissions) != 2 || data.Settings["tempDir"] != "/stage" {
		t.Fatal("export did not omit nonportable roots", w.Code)
	}
	for _, row := range data.Omissions {
		if row.Reason != "not_portable" {
			t.Fatal(row.Reason)
		}
	}
	rb, _ := json.Marshal(map[string]any{"manifestText": w.Body.String(), "expectedRevision": 1})
	if got := configReq(s, "POST", settingsPath+"/import/preview", string(rb), c, csrf); got.Code != 200 {
		t.Fatal(got.Code)
	}
}
func TestConfigReviewCanonicalPreviewBinding(t *testing.T) {
	p := previewEntry{rev: 3, owner: "synthetic-fixture", sourceDigest: "x", changes: []settings.Change{{Key: "tempDir", Value: json.RawMessage(`"/one"`)}}}
	a, err := p.bindingDigest()
	if err != nil || len(a) != 64 {
		t.Fatal(err)
	}
	p.changes[0].Value = json.RawMessage(`"/two"`)
	b, err := p.bindingDigest()
	if err != nil || a == b {
		t.Fatal("distinct selected values must have distinct bindings")
	}
	p.changes[0].Value = json.RawMessage(`not JSON`)
	if _, err = p.bindingDigest(); err == nil {
		t.Fatal("malformed canonical serialization must fail closed")
	}
}
func TestConfigReviewOldTGProcessCannotReadOrClearNewSession(t *testing.T) {
	s, d, c, csrf := settingsHTTPWithLegacy(t, `{"telegramAPIId":"111","telegramAPIHash":"old-fixture"}`)
	ctx := context.Background()
	old := &coreTelegramSessionStore{store: d, effective: s.effectiveConfig}
	if err := old.SaveSession(ctx, []byte("session-A")); err != nil {
		t.Fatal(err)
	}
	if err := old.ClearSession(ctx); err != nil {
		t.Fatal(err)
	}
	w := configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":{"telegramAPIId":"222","telegramAPIHash":"new-fixture"}}`, c, csrf)
	if w.Code != 200 {
		t.Fatal(w.Code)
	}
	snap, err := s.configStore.Read(ctx)
	if err != nil {
		t.Fatal(err)
	}
	current := &coreTelegramSessionStore{store: d, effective: snap}
	if err := current.SaveSession(ctx, []byte("session-B")); err != nil {
		t.Fatal(err)
	}
	if _, err := old.LoadSession(ctx); !errors.Is(err, settings.ErrConflict) {
		t.Fatal("stale process read newer session", err)
	}
	if err := old.ClearSession(ctx); !errors.Is(err, settings.ErrConflict) {
		t.Fatal("stale logout was accepted", err)
	}
	b, err := current.LoadSession(ctx)
	if err != nil || string(b) != "session-B" {
		t.Fatal("current session not preserved", err)
	}
}
func TestConfigReviewMalformedDiagnosticsNeverFallback(t *testing.T) {
	var hits atomic.Int64
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits.Add(1); fmt.Fprint(w, `{"status":"ok"}`) }))
	defer fake.Close()
	s, _, c, csrf := settingsHTTP(t)
	s.AttachClients(tmdb.NewClient(tmdb.Config{APIKey: "fixture", BaseURL: fake.URL}), pansou.NewClient(pansou.Config{BaseURL: fake.URL}))
	for key, path := range map[string]string{"tmdbAPIKey": "tmdb", "pansouToken": "pansou"} {
		for _, draft := range []string{" ", "null", "`", "[]", `{}{}`, `{"` + key + `":true}`, `{"` + key + `":null}`, `{"` + key + `":"","` + key + `":""}`, `{"unknown":2}`} {
			rec := configReq(s, "POST", settingsPath+"/test/"+path, draft, c, csrf)
			if rec.Code != 400 {
				t.Fatalf("%s malformed payload accepted: %d", path, rec.Code)
			}
		}
	}
	if hits.Load() != 0 {
		t.Fatal("invalid diagnostic invoked provider")
	}
	for _, path := range []string{"tmdb", "pansou"} {
		w := configReq(s, "POST", settingsPath+"/test/"+path, "{}", c, csrf)
		if w.Code != 200 || !strings.Contains(w.Body.String(), `"status":"ok"`) {
			t.Fatal(path, w.Code)
		}
	}
	if hits.Load() != 2 {
		t.Fatal("valid requests failed", hits.Load())
	}
}
