package main

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"automedia/internal/storage/db"
)

// Run the real entry point, including opening both databases, bootstrapping
// settings, creating clients, registering handlers and starting workers.
func TestSettingsWorkerHelper(t *testing.T) {
	if os.Getenv("AM_SETTINGS_TEST_PROCESS") != "yes" {
		return
	}
	main()
}

type fixturePanSou struct {
	server         *httptest.Server
	health, search atomic.Int32
	token          string
}

func newFixturePanSou(t *testing.T, token string) *fixturePanSou {
	t.Helper()
	f := &fixturePanSou{token: token}
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+f.token {
			t.Error("incorrect credential at fixture provider")
		}
		switch r.URL.Path {
		case "/api/health":
			f.health.Add(1)
		case "/api/search":
			f.search.Add(1)
		default:
			t.Errorf("unexpected fixture path %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"status":"ok","data":{"total":0}}`)
	}))
	t.Cleanup(f.server.Close)
	return f
}

func startSettingsWorker(t *testing.T, data string, extra ...string) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(self, "-test.run=^TestSettingsWorkerHelper$")
	// Deliberately no inherited host credentials, proxy, or provider sessions.
	cmd.Env = append([]string{"PATH=/usr/bin:/bin", "HOME=" + data, "AM_SETTINGS_TEST_PROCESS=yes",
		"AUTOMEDIA_ADDR=" + addr, "AUTOMEDIA_DATA_DIR=" + data, "AUTOMEDIA_WEB_DIST=" + filepath.Join(data, "web"),
		"AUTOMEDIA_AUTH_DISABLED=true", "AUTOMEDIA_SHADOW_MODE=true"}, extra...)
	var output bytes.Buffer
	cmd.Stdout, cmd.Stderr = &output, &output
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	var exitErr error
	go func() { exitErr = cmd.Wait(); close(exited) }()
	stopped := false
	stop := func() {
		t.Helper()
		if stopped {
			return
		}
		stopped = true
		_ = cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-exited:
		case <-time.After(10 * time.Second):
			_ = cmd.Process.Kill()
			<-exited
			t.Error("worker did not drain")
		}
		if exitErr != nil {
			t.Errorf("worker failed: %s", output.String())
		}
	}
	t.Cleanup(stop)
	base := "http://" + addr
	client := http.Client{Timeout: 300 * time.Millisecond}
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); {
		select {
		case <-exited:
			stopped = true
			t.Fatalf("worker exited: %s", output.String())
		default:
		}
		if res, e := client.Get(base + "/readyz"); e == nil {
			res.Body.Close()
			if res.StatusCode == 200 {
				return base, stop
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("worker never ready")
	return "", nil
}

func fixtureRequest(t *testing.T, method, url, body string, want int) map[string]any {
	t.Helper()
	req, err := http.NewRequest(method, url, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	cl := http.Client{Timeout: 3 * time.Second}
	res, err := cl.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	raw, _ := io.ReadAll(res.Body)
	if res.StatusCode != want {
		t.Fatalf("unexpected HTTP %d at %s: %s", res.StatusCode, url, raw)
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func exerciseBothConsumers(t *testing.T, base string, f *fixturePanSou) {
	t.Helper()
	health, search := f.health.Load(), f.search.Load()
	got := fixtureRequest(t, "POST", base+"/api/v1/settings/test/pansou", "{}", 200)
	if got["status"] != "ok" || f.health.Load() != health+1 {
		t.Fatalf("foreground did not use boot provider (%v)", got["status"])
	}
	fixtureRequest(t, "POST", base+"/api/v1/subscriptions/example/prewarm", "{}", 202)
	for deadline := time.Now().Add(4 * time.Second); f.search.Load() < search+1 && time.Now().Before(deadline); {
		time.Sleep(10 * time.Millisecond)
	}
	if f.search.Load() != search+1 {
		t.Fatal("background did not search same provider exactly once")
	}
}

func TestRealWorkerColdRestartsUseOneEffectiveRevision(t *testing.T) {
	ctx := context.Background()
	data := t.TempDir()
	ds, err := db.OpenDualStore(ctx, data)
	if err != nil {
		t.Fatal(err)
	}
	err = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES ('tv:1','tv',1,'Fixture','x');
			INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('example','tv:1','active','x','x');
			INSERT INTO media_episode(id,work_id,season_number,episode_number,title) VALUES('S01E01','tv:1',1,1,'Fixture episode');`)
		return e
	})
	if err != nil {
		t.Fatal(err)
	}
	if err = ds.Close(ctx); err != nil {
		t.Fatal(err)
	}
	old, next := newFixturePanSou(t, "old"), newFixturePanSou(t, "new")
	base, stop := startSettingsWorker(t, data, "AUTOMEDIA_PANSOU_URL="+old.server.URL, "AUTOMEDIA_PANSOU_TOKEN=old",
		"HTTP_PROXY=http://127.0.0.1:9", "AUTOMEDIA_CLOUD_MEDIA_ROOT=/NASLibrary")
	if old.health.Load()+old.search.Load() != 0 {
		t.Fatal("bootstrap contacted provider")
	}
	exerciseBothConsumers(t, base, old)
	state := fixtureRequest(t, "GET", base+"/api/v1/settings", "", 200)
	desired, effective := state["revision"], state["effectiveRevision"]
	if desired == nil || desired != effective || state["targetDir"] != "/NASLibrary" {
		t.Fatal("unexpected initial effective revision")
	}
	patch := fmt.Sprintf(`{"expectedRevision":%v,"changes":{"pansouAPIAddress":%q,"pansouToken":"new","httpProxy":null}}`, desired, next.server.URL)
	saved := fixtureRequest(t, "PATCH", base+"/api/v1/settings", patch, 200)
	if saved["revision"] == desired || saved["effectiveRevision"] != effective {
		t.Fatal("incorrect live-save reporting")
	}
	exerciseBothConsumers(t, base, old)
	if next.health.Load()+next.search.Load() != 0 {
		t.Fatal("saving config contacted next provider")
	}
	stop()
	// First offer conflicting old env; then recreate with *no* ordinary env.
	for _, extra := range [][]string{{"AUTOMEDIA_PANSOU_URL=" + old.server.URL, "AUTOMEDIA_PANSOU_TOKEN=old", "HTTP_PROXY=http://127.0.0.1:8", "AUTOMEDIA_CLOUD_MEDIA_ROOT=/ignored"}, nil} {
		base, stop = startSettingsWorker(t, data, extra...)
		beforeHealth, beforeSearch := old.health.Load(), old.search.Load()
		state = fixtureRequest(t, "GET", base+"/api/v1/settings", "", 200)
		if state["effectiveRevision"] != saved["revision"] || state["revision"] != saved["revision"] || state["targetDir"] != "/NASLibrary" || state["pansouAPIAddress"] != next.server.URL {
			t.Fatal("restart did not apply persisted settings")
		}
		fields, _ := state["fields"].(map[string]any)
		p, _ := fields["httpProxy"].(map[string]any)
		if p["state"] != "cleared" || p["configured"] != false {
			t.Fatal("old environmental proxy restored after explicit clear")
		}
		exerciseBothConsumers(t, base, next)
		if old.health.Load() != beforeHealth || old.search.Load() != beforeSearch {
			t.Fatal("a consumer retained stale endpoint")
		}
		stop()
	}
}

func TestRememberedLoginAndExistingSTRMRemainAcrossRecreate(t *testing.T) {
	data := t.TempDir()
	media := t.TempDir()
	strm := filepath.Join(media, "episode.strm")
	const contents = "http://fixture.invalid/fixture-existing-reference"
	if err := os.WriteFile(strm, []byte(contents), 0600); err != nil {
		t.Fatal(err)
	}
	signKey := filepath.Join(data, "strm-sign.key")
	const key = "fixture-only-signing-material-do-not-change"
	if err := os.WriteFile(signKey, []byte(key), 0600); err != nil {
		t.Fatal(err)
	}
	auth := []string{"AUTOMEDIA_AUTH_DISABLED=false", "AUTOMEDIA_ADMIN_USERNAME=fixture-admin", "AUTOMEDIA_ADMIN_PASSWORD=fixture-pass"}
	base, stop := startSettingsWorker(t, data, append(append([]string{}, auth...), "AUTOMEDIA_LOCAL_STRM_ROOT="+media)...)
	cl := http.Client{Timeout: 3 * time.Second}
	login, err := cl.Post(base+"/api/v1/auth/login", "application/json", strings.NewReader(`{"username":"fixture-admin","password":"fixture-pass","remember":true}`))
	if err != nil {
		t.Fatal(err)
	}
	cookies := login.Cookies()
	login.Body.Close()
	if login.StatusCode != 200 || len(cookies) != 1 || cookies[0].MaxAge < 86400 {
		t.Fatal("remembered session was not established")
	}
	stop()
	base, stop = startSettingsWorker(t, data, auth...)
	req, _ := http.NewRequest("GET", base+"/api/v1/settings", nil)
	req.AddCookie(cookies[0])
	reply, err := cl.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var out struct {
		Local string `json:"localMediaRoot"`
	}
	err = json.NewDecoder(reply.Body).Decode(&out)
	reply.Body.Close()
	if err != nil || reply.StatusCode != 200 || out.Local != media {
		t.Fatal("existing session or persistent media root was lost")
	}
	stop()
	for path, want := range map[string]string{strm: contents, signKey: key} {
		got, e := os.ReadFile(path)
		if e != nil || string(got) != want {
			t.Fatal("existing delivery or signing material changed")
		}
	}
}
