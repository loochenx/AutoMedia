// Package hotupdate consumes only the official image's two application layers.
// It never uses a Docker socket, user-specified registry or registry password.
package hotupdate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"runtime"
	"strings"
	"time"
)

const (
	repository    = "https://registry-1.docker.io/v2/loochenx/automedia/"
	authURL       = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:loochenx/automedia:pull"
	manifestTypes = "application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"
)

var ErrInvalid = errors.New("invalid AutoMedia release")

type descriptor struct {
	Digest string
	Size   int64
}

type Plan struct {
	Version, Method, Token, Backend string
	web, binary                     descriptor
}

func sum(data []byte) string {
	d := sha256.Sum256(data)
	return hex.EncodeToString(d[:])
}
func validHash(s string) bool {
	_, err := hex.DecodeString(s)
	return len(s) == 64 && err == nil
}
func validDigest(s string) bool {
	return strings.HasPrefix(s, "sha256:") && validHash(s[7:])
}

type registry struct {
	client *http.Client
	token  string
}

func (r *registry) get(ctx context.Context, url string, max int64) (io.ReadCloser, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept-Encoding", "identity")
	if r.token != "" {
		req.Header.Set("Authorization", "Bearer "+r.token)
	}
	if strings.Contains(url, "/manifests/") {
		req.Header.Set("Accept", manifestTypes)
	}
	resp, err := r.client.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != 200 || resp.ContentLength > max {
		resp.Body.Close()
		return nil, fmt.Errorf("registry response %d or size exceeded", resp.StatusCode)
	}
	return resp.Body, nil
}

func openRegistry(ctx context.Context, transport http.RoundTripper) (*registry, error) {
	r := &registry{client: &http.Client{Transport: transport, Timeout: 90 * time.Second, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if len(via) > 3 || req.URL.Scheme != "https" || req.URL.User != nil || !strings.Contains(via[0].URL.Path, "/blobs/") {
			return ErrInvalid
		}
		req.Header.Del("Authorization")
		return nil
	}}}
	stream, err := r.get(ctx, authURL, 32768)
	if err != nil {
		return nil, err
	}
	defer stream.Close()
	var body struct{ Token string }
	if json.NewDecoder(io.LimitReader(stream, 32768)).Decode(&body) != nil || body.Token == "" {
		return nil, ErrInvalid
	}
	r.token = body.Token
	return r, nil
}

func (r *registry) metadata(ctx context.Context, kind, digest string, v any) error {
	if !validDigest(digest) {
		return ErrInvalid
	}
	const limit = 1 << 20
	body, err := r.get(ctx, repository+kind+"/"+digest, limit)
	if err != nil {
		return err
	}
	defer body.Close()
	raw, err := io.ReadAll(io.LimitReader(body, limit+1))
	if err != nil || len(raw) > limit || "sha256:"+sum(raw) != digest {
		return ErrInvalid
	}
	return json.Unmarshal(raw, v)
}

// Inspect binds the preview to the platform manifest and the installed code.
// A change of runtime fingerprint requires a full image update in fnOS.
func (m *Manager) Inspect(ctx context.Context, version, digest string) (Plan, error) {
	r, err := openRegistry(ctx, m.Transport)
	if err != nil {
		return Plan{}, err
	}
	var manifest struct {
		Config descriptor
		Layers []descriptor
	}
	if err = r.metadata(ctx, "manifests", digest, &manifest); err != nil {
		return Plan{}, err
	}
	var config struct {
		OS, Architecture string
		Config           struct{ Labels map[string]string }
	}
	if err = r.metadata(ctx, "blobs", manifest.Config.Digest, &config); err != nil {
		return Plan{}, err
	}
	labels := config.Config.Labels
	if config.OS != "linux" || config.Architecture != runtime.GOARCH || "v"+labels["org.opencontainers.image.version"] != version {
		return Plan{}, ErrInvalid
	}
	active := m.Current()
	backend := labels["io.automedia.backend"]
	if !validHash(m.abi) || !validHash(backend) || labels["io.automedia.runtime"] != m.abi || labels["io.automedia.layers"] != "go-web-v1" {
		return Plan{Version: version, Method: "nas"}, nil
	}
	n := len(manifest.Layers)
	if n < 2 {
		return Plan{}, ErrInvalid
	}
	p := Plan{Version: version, Backend: backend, Method: "backend", binary: manifest.Layers[n-2], web: manifest.Layers[n-1]}
	if active.Backend == backend {
		p.Method = "web"
	}
	p.Token = sum([]byte(digest + "|" + active.Version + "|" + active.Backend + "|" + version + "|" + p.Method))
	return p, nil
}
