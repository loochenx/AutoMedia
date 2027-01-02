package main

import (
	"automedia/internal/netroute"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/runtime/logbuf"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
)

func TestEffectivePathsLogCapacityAndClients(t *testing.T) {
	ctx := context.Background()
	store, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close(ctx)
	var tmdbCalls, embyCalls atomic.Int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/configuration":
			if r.URL.Query().Get("api_key") != "fixture-tmdb" {
				t.Error("unexpected TMDB credential")
			}
			tmdbCalls.Add(1)
			_, _ = w.Write([]byte(`{"images":{"secure_base_url":"https://example.test/t/p/","poster_sizes":["w500","original"]}}`))
			return
		case "/Library/Media/Updated":
			if r.Header.Get("X-Emby-Token") != "fixture-emby" {
				t.Error("unexpected Emby credential")
			}
			var event struct{ Updates []struct{ Path string } }
			if err := json.NewDecoder(r.Body).Decode(&event); err != nil || len(event.Updates) != 1 || event.Updates[0].Path != "/mounted/ep.strm" {
				t.Error("wrong refresh scope")
			}
			embyCalls.Add(1)
		default:
			t.Errorf("unexpected request %s", r.URL.Path)
		}
		_, _ = w.Write([]byte("{}"))
	}))
	defer mock.Close()
	values, _ := json.Marshal(map[string]any{"tempDir": "/receive", "targetDir": "/library", "localMediaRoot": "/local", "recycleDir": "/recycle", "embyMediaRoot": "/mounted", "redirectBaseURL": "http://nas.test", "playBaseURL": "/play/test",
		"tmdbAPIBaseURL": mock.URL, "tmdbAPIKey": "fixture-tmdb", "embyURL": mock.URL, "embyAPIKey": "fixture-emby", "logBufferSize": 100, "pan115DriveId": "drive-a", "pan115Cookie": "fixture-pan"})
	err = store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('runtime_settings','v7',?,'x')`, string(values))
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	registry := settings.New(store.Core)
	boot, err := registry.Bootstrap(ctx, func(k string) (string, bool) { return "", false })
	if err != nil {
		t.Fatal(err)
	}
	r, err := buildRuntime(boot, "true", "", "/not-used", nil)
	if err != nil {
		t.Fatal(err)
	}
	if !r.shadow || r.delivery.DriveID != "drive-a" || r.delivery.RedirectBaseURL != "http://nas.test" || r.delivery.PlayBaseURL != "/play/test" || r.delivery.CloudRecycleRoot != "/recycle" {
		t.Fatal("delivery does not use boot settings or deployment shadow")
	}
	if r.paths.IsolatedTempDir("one") != "/receive/_am_job_one" {
		t.Fatal("incorrect isolated receive root")
	}
	local, err := r.paths.CloudToLocalSTRM("/library/ep.mkv")
	if err != nil || local != "/local/ep.strm" {
		t.Fatalf("local binding: %q %v", local, err)
	}
	embyPath, err := r.paths.LocalSTRMToEmby(local)
	if err != nil || embyPath != "/mounted/ep.strm" {
		t.Fatalf("emby binding: %q %v", embyPath, err)
	}
	if _, err = registry.Apply(ctx, boot.Revision, []settings.Change{{Key: "targetDir", Value: json.RawMessage(`"/later"`)}}); err != nil {
		t.Fatal(err)
	}
	if _, err = r.paths.CloudToLocalSTRM("/later/ep.mkv"); err == nil {
		t.Fatal("saved draft redirected an already running executor")
	}
	for i := 0; i < 115; i++ {
		r.logs.Info("fixture", "ordinary event")
	}
	if got := r.logs.Query(logbuf.QueryOptions{Limit: 200}); len(got.Items) != 100 || got.Items[99].EventID != "evt_000016" {
		t.Fatal("ring did not apply configured capacity")
	}
	if tmdbCalls.Load() != 0 || embyCalls.Load() != 0 {
		t.Fatal("creating services or saving config may not contact providers")
	}
	if err := r.tmdb.Ping(ctx); err != nil {
		t.Fatal(err)
	}
	if err := r.emby.RefreshPath(ctx, embyPath); err != nil {
		t.Fatal(err)
	}
	if tmdbCalls.Load() != 1 || embyCalls.Load() != 1 {
		t.Fatal("local fixture requests were not observed")
	}
	safe, err := buildRuntime(settings.Snapshot{}, "false", "", "", nil)
	if err != nil || !safe.shadow {
		t.Fatal("unbound account must stay shadow")
	}
}

func TestExplicitBusinessProxyDoesNotConsultEnvironment(t *testing.T) {
	t.Setenv("HTTP_PROXY", "http://untrusted.invalid:8081")
	t.Setenv("HTTPS_PROXY", "http://untrusted.invalid:8082")
	request := httptest.NewRequest("GET", "https://upstream.invalid/path", nil)
	direct := netroute.NewHTTP("", "", time.Second).Transport.(*http.Transport)
	if direct.Proxy != nil {
		t.Fatal("explicit direct must have no proxy callback")
	}
	via := netroute.NewHTTP("http://authorized.invalid:8083", "private.invalid", time.Second).Transport.(*http.Transport)
	got, err := via.Proxy(request)
	if err != nil || got == nil || got.Host != "authorized.invalid:8083" {
		t.Fatal("should use configured proxy only")
	}
	for _, address := range []string{"http://private.invalid", "https://127.0.0.1"} {
		got, err := via.Proxy(httptest.NewRequest("GET", address, nil))
		if err != nil || got != nil {
			t.Fatal("local/bypass must remain direct")
		}
	}
}

func TestPlaybackUsesDirectClientNotConfiguredProxy(t *testing.T) {
	ctx := context.Background()
	store, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close(ctx)

	values, _ := json.Marshal(map[string]any{
		"httpProxy":      "http://proxy.invalid:8083",
		"pan115DriveId":  "drive-a",
		"pan115Cookie":   "UID=1; CID=2; SEID=3",
		"targetDir":      "/library",
		"tempDir":        "/receive",
		"recycleDir":     "/recycle",
		"localMediaRoot": "/local",
		"embyMediaRoot":  "/mounted",
	})
	if err := store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('runtime_settings','v7',?,'x')`, string(values))
		return e
	}); err != nil {
		t.Fatal(err)
	}
	registry := settings.New(store.Core)
	boot, err := registry.Bootstrap(ctx, func(string) (string, bool) { return "", false })
	if err != nil {
		t.Fatal(err)
	}
	r, err := buildRuntime(boot, "false", "", "", nil)
	if err != nil {
		t.Fatal(err)
	}
	if r.panHTTP == nil || r.playbackHTTP == nil || r.panHTTP == r.playbackHTTP {
		t.Fatal("expected distinct HTTP clients for pan115 ops and playback")
	}
	req := httptest.NewRequest(http.MethodGet, "https://proapi.115.com/app/chrome/downurl", nil)
	panTr, ok := r.panHTTP.Transport.(*http.Transport)
	if !ok || panTr.Proxy == nil {
		t.Fatal("expected r.panHTTP to use configured proxy transport")
	}
	gotProxy, err := panTr.Proxy(req)
	if err != nil || gotProxy == nil || gotProxy.Host != "proxy.invalid:8083" {
		t.Fatalf("r.panHTTP proxy = %v err=%v, want proxy.invalid:8083", gotProxy, err)
	}
	pbTr, ok := r.playbackHTTP.Transport.(*http.Transport)
	if !ok || pbTr.Proxy != nil {
		t.Fatal("expected r.playbackHTTP to bypass proxy completely")
	}
}
