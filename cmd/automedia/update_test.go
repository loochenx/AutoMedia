package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// Only the test executable can route the fixed registry endpoints to a fixture.
type localRegistry struct{ target *url.URL }

func (r localRegistry) RoundTrip(req *http.Request) (*http.Response, error) {
	local := req.Clone(req.Context())
	local.URL.Scheme, local.URL.Host = r.target.Scheme, r.target.Host
	return (&http.Transport{DisableKeepAlives: true}).RoundTrip(local)
}

func TestMain(m *testing.M) {
	if len(os.Args) == 2 && os.Getenv("AM_FIXTURE") != "" && strings.HasPrefix(os.Args[1], "--") {
		target, _ := url.Parse(os.Getenv("AM_FIXTURE"))
		http.DefaultTransport = localRegistry{target}
		updateRoot = os.Getenv("AM_ROOT")
		version = "7.0.1"
		if os.Getenv("AM_FIXTURE_BINARY") != "" {
			version = "7.0.3"
		}
		main()
		return
	}
	os.Exit(m.Run())
}

func layer(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var out bytes.Buffer
	gz := gzip.NewWriter(&out)
	tw := tar.NewWriter(gz)
	for name, content := range files {
		if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0600, Size: int64(len(content))}); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write([]byte(content)); err != nil {
			t.Fatal(err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}
func digest(data []byte) string { return fmt.Sprintf("sha256:%x", sha256.Sum256(data)) }
func encoded(v any) []byte      { b, _ := json.Marshal(v); return b }

func TestSupervisedHotUpdate(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Linux launcher")
	}
	type obj = map[string]any
	root := t.TempDir()
	abi, initial := strings.Repeat("a", 64), strings.Repeat("b", 64)
	var registry atomic.Value
	registry.Store(map[string][]byte{})
	publish := func(v, backend, compat string, broken bool) {
		web := layer(t, map[string]string{
			"app/WebFrontend/dist/index.html":          `<div id="root">` + v + `</div><script src="/assets/` + v + `.js"></script>`,
			"app/WebFrontend/dist/assets/" + v + ".js": "asset-" + v,
		})
		// The local test worker exercises the real service bootstrap and drain.
		program := "#!/bin/sh\nexport AM_FIXTURE_BINARY=yes\nexec \"$AM_TEST_WORKER\" \"$@\"\n"
		if broken {
			program = "#!/bin/sh\nexit 1\n"
		}
		binary := layer(t, map[string]string{"usr/local/bin/automedia": program})
		config := encoded(obj{"os": "linux", "architecture": runtime.GOARCH, "config": obj{"Labels": obj{
			"org.opencontainers.image.version": v, "io.automedia.layers": "go-web-v1", "io.automedia.runtime": compat, "io.automedia.backend": backend,
		}}})
		ref := func(b []byte) obj { return obj{"digest": digest(b), "size": len(b)} }
		manifest := encoded(obj{"config": ref(config), "layers": []obj{ref(binary), ref(web)}})
		tags := []obj{}
		for _, name := range []string{"v7", "v" + v} {
			tags = append(tags, obj{"name": name, "digest": digest(manifest), "images": []obj{
				{"os": "linux", "architecture": "amd64", "digest": digest(manifest)}, {"os": "linux", "architecture": "arm64", "digest": digest(manifest)},
			}})
		}
		registry.Store(map[string][]byte{"tags": encoded(obj{"results": tags}), "token": []byte(`{"token":"fixture"}`),
			digest(config): config, digest(manifest): manifest, digest(binary): binary, digest(web): web})
	}
	hub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if data, ok := registry.Load().(map[string][]byte)[filepath.Base(r.URL.Path)]; ok {
			w.Write(data)
			return
		}
		http.NotFound(w, r)
	}))
	defer hub.Close()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := listener.Addr().String()
	listener.Close()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(self, "--supervise")
	cmd.Env = []string{"PATH=/usr/bin:/bin", "HOME=" + root, "AM_TEST_WORKER=" + self, "AM_ROOT=" + filepath.Join(root, "hot"),
		"AM_FIXTURE=" + hub.URL, "AUTOMEDIA_DATA_DIR=" + filepath.Join(root, "db"), "AUTOMEDIA_ADDR=" + addr,
		"AUTOMEDIA_AUTH_DISABLED=true", "AUTOMEDIA_SHADOW_MODE=true", "AUTOMEDIA_IMAGE_VERSION=7.0.1",
		"AUTOMEDIA_UPDATE_ABI=" + abi, "AUTOMEDIA_BACKEND_ID=" + initial}
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = cmd.Process.Signal(syscall.SIGTERM); _ = cmd.Wait() }()
	client := http.Client{Timeout: 3 * time.Second}
	call := func(method, path, body string) (int, string) {
		req, _ := http.NewRequest(method, "http://"+addr+path, strings.NewReader(body))
		resp, err := client.Do(req)
		if err != nil {
			return 0, ""
		}
		defer resp.Body.Close()
		data, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, string(data)
	}
	const base = "/api/v1/system/updates"
	await := func(path, needle string) {
		t.Helper()
		var result string
		for i := 0; i < 160; i++ {
			_, result = call("GET", path, "")
			if strings.Contains(result, needle) {
				return
			}
			time.Sleep(75 * time.Millisecond)
		}
		t.Fatalf("missing %s at %s: %s", needle, path, result)
	}
	check := func(method string) string {
		t.Helper()
		code, data := call("POST", base+"/check", "")
		var v struct{ PlanToken string }
		if code != 200 || json.Unmarshal([]byte(data), &v) != nil || !strings.Contains(data, `"method":"`+method+`"`) {
			t.Fatal(data)
		}
		if (method == "nas") != (v.PlanToken == "") {
			t.Fatal("unexpected install capability")
		}
		return string(encoded(obj{"services": []string{"automedia"}, "planToken": v.PlanToken}))
	}
	install := func(body string, want int) {
		t.Helper()
		if code, data := call("POST", base+"/run", body); code != want {
			t.Fatalf("install: got %d want %d: %s", code, want, data)
		}
	}
	await(base, `"suiteVersion":"v7.0.1"`)
	publish("7.0.2", initial, abi, false)
	preview := check("web")
	publish("7.0.3", strings.Repeat("c", 64), abi, false)
	install(preview, 409)
	publish("7.0.2", initial, abi, false)
	install(check("web"), 200)
	await("/", "7.0.2")
	await("/api/v1/system/version", `"version":"7.0.2"`)
	await("/readyz", `"codeProcess":"7.0.1"`)
	install(preview, 409)
	publish("7.0.3", strings.Repeat("c", 64), abi, true)
	install(check("backend"), 202)
	await("/readyz", `"updateRolledBack":true`)
	await("/", "7.0.2")
	publish("7.0.3", strings.Repeat("c", 64), abi, false)
	install(check("backend"), 202)
	await("/readyz", `"codeProcess":"7.0.3"`)
	await("/", "7.0.3")
	await("/assets/7.0.2.js", "asset-7.0.2")
	publish("7.0.4", initial, strings.Repeat("e", 64), false)
	install(check("nas"), 409)
}
