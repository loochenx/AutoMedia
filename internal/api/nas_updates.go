package api

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/mod/semver"

	"automedia/internal/hotupdate"
)

// Only query the public repository on an authenticated, explicit check.
// Never forward browser headers, credentials or a URL supplied by the client.
const nasTagsURL = "https://hub.docker.com/v2/namespaces/loochenx/repositories/automedia/tags?page_size=100&name=v7"

var nasDigest = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

type nasObservation struct {
	tag  string
	plan hotupdate.Plan
	at   time.Time
}

type nasChecks struct {
	transport http.RoundTripper
	active    sync.Mutex
	last      atomic.Pointer[nasObservation]
}

type dockerTag struct {
	Name   string `json:"name"`
	Digest string `json:"digest"`
	Images []struct {
		OS     string `json:"os"`
		Arch   string `json:"architecture"`
		Digest string `json:"digest"`
	} `json:"images"`
}

func (t dockerTag) multiArch() bool {
	var amd, arm bool
	for _, image := range t.Images {
		if image.OS == "linux" {
			amd = amd || image.Arch == "amd64"
			arm = arm || image.Arch == "arm64"
		}
	}
	return amd && arm
}

func (c *nasChecks) stableVersion(ctx context.Context) (dockerTag, error) {
	client := http.Client{Transport: c.transport, Timeout: 6 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, nasTagsURL, nil)
	if err != nil {
		return dockerTag{}, err
	}
	req.Header.Set("Accept", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return dockerTag{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return dockerTag{}, errors.New("Docker Hub tag lookup failed")
	}
	const limit = 2 << 20
	raw, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil || len(raw) > limit {
		return dockerTag{}, errors.New("invalid Docker Hub response")
	}
	var tags struct {
		Results []dockerTag `json:"results"`
	}
	if err = json.Unmarshal(raw, &tags); err != nil {
		return dockerTag{}, err
	}
	// A version tag can be visible before release verification completes.
	// Match the promoted v7 index, never the highest version number alone.
	var stable string
	for _, tag := range tags.Results {
		if tag.Name == "v7" && nasDigest.MatchString(tag.Digest) && tag.multiArch() {
			stable = tag.Digest
		}
	}
	for _, tag := range tags.Results {
		v := tag.Name
		if stable != "" && tag.Digest == stable && tag.multiArch() && strings.HasPrefix(v, "v7.") &&
			semver.Canonical(v) == v && semver.Prerelease(v) == "" {
			return tag, nil
		}
	}
	return dockerTag{}, errors.New("unverified v7 release")
}

func (s *Server) installedVersion() string {
	if s.hot != nil {
		if s.hot.Current().Version == "vdev" {
			return "dev"
		}
		return s.hot.Current().Version
	}
	version := strings.TrimSpace(s.version)
	if len(version) > 0 && version[0] >= '0' && version[0] <= '9' {
		return "v" + version
	}
	return version
}

func (s *Server) inspectRelease(ctx context.Context) (*nasObservation, error) {
	tag, err := s.nas.stableVersion(ctx)
	if err != nil {
		return nil, err
	}
	obs := &nasObservation{tag: tag.Name, at: time.Now().UTC(), plan: hotupdate.Plan{Method: "nas"}}
	if s.hot != nil && nasVersionState(s.installedVersion(), tag.Name) == "available" {
		for _, image := range tag.Images {
			if image.OS == "linux" && image.Arch == runtime.GOARCH && nasDigest.MatchString(image.Digest) {
				obs.plan, err = s.hot.Inspect(ctx, tag.Name, image.Digest)
				return obs, err
			}
		}
		return nil, hotupdate.ErrInvalid
	}
	return obs, nil
}

func (s *Server) handleNASCheck(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if !s.nas.active.TryLock() {
		WriteJSON(w, 409, map[string]string{"detail": "正在处理更新，请稍后再试。"})
		return
	}
	defer s.nas.active.Unlock()
	ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
	defer cancel()
	obs, err := s.inspectRelease(ctx)
	if err != nil {
		s.nas.last.Store(nil)
		WriteJSON(w, 502, map[string]string{"detail": "无法核实正式版及兼容性，请稍后重试。"})
		return
	}
	s.nas.last.Store(obs)
	s.handleV6SystemUpdatesGet(w, r)
}

func (s *Server) handleNASInstall(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if s.hot == nil {
		WriteJSON(w, 409, map[string]string{"detail": nasUpdateReason})
		return
	}
	if !s.nas.active.TryLock() {
		WriteJSON(w, 409, map[string]string{"detail": "正在处理更新，请稍后再试。"})
		return
	}
	defer s.nas.active.Unlock()
	var req struct {
		Services []string `json:"services"`
		Token    string   `json:"planToken"`
	}
	prev := s.nas.last.Load()
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req) != nil || len(req.Services) != 1 ||
		req.Services[0] != "automedia" || req.Token == "" || prev == nil || req.Token != prev.plan.Token || s.hot.Switching() {
		WriteJSON(w, 409, map[string]string{"detail": "安装预览已失效，请重新检查更新。"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 3*time.Minute)
	defer cancel()
	fresh, err := s.inspectRelease(ctx)
	if err != nil || fresh.plan.Token != req.Token {
		s.nas.last.Store(nil)
		WriteJSON(w, 409, map[string]string{"detail": "更新内容变化或暂时无法核实，请重新检查。"})
		return
	}
	s.nas.last.Store(nil)
	_ = s.hot.ClearFailure()
	if err = s.hot.Stage(ctx, fresh.plan); err != nil {
		WriteJSON(w, 502, map[string]string{"detail": "下载或校验失败，已保留原版本。"})
		return
	}
	if fresh.plan.Method == "web" {
		s.handleV6SystemUpdatesGet(w, r)
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]string{"status": "accepted", "targetVersion": fresh.tag})
	if f, ok := w.(http.Flusher); ok {
		f.Flush()
	}
	s.hot.Switch <- struct{}{}
}

func nasVersionState(current, stable string) string {
	if !semver.IsValid(current) || strings.Count(strings.SplitN(current, "-", 2)[0], ".") != 2 {
		return "unknown"
	}
	switch semver.Compare(current, stable) {
	case -1:
		return "available"
	case 1:
		return "ahead"
	default:
		return "current"
	}
}
