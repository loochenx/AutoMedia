package proxy

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
)

type playbackKey struct{ fileID, userAgent string }

type playbackFlight struct {
	key  playbackKey
	done chan struct{}
	url  string
	err  error
}

var (
	errPlaybackUA     = errors.New("playback client user-agent missing or invalid")
	errPlaybackBusy   = errors.New("playback account busy or cooling down")
	errPlaybackShadow = errors.New("playback shadow mode")
)

type cachedLink struct {
	url       string
	expiresAt time.Time
}

const (
	redirectRateLimitWindow = time.Minute
	redirectRateLimitMax    = 120
	redirectRateHosts       = 512
	playbackFailureCooldown = 30 * time.Second
)

// PlaybackProxy serves high-concurrency 302 redirects for Emby/player .strm requests
// under P0 highest priority with short-TTL in-memory direct-link caching.
// Supports both v7 (/proxy/play/{fileID}) and v6.8 HMAC-signed (/redirect?path=...&pickcode=...&driveId=...&sig=...).
type PlaybackProxy struct {
	provider storage.StorageProvider
	coord    *pan115.Coordinator
	ttl      time.Duration

	mu             sync.RWMutex
	cache          map[playbackKey]cachedLink
	flight         *playbackFlight
	nextResolve    time.Time
	signingKeyPath string
	shadowMode     bool

	rateMu   sync.Mutex
	rateHits map[string][]time.Time
}

func NewPlaybackProxy(sp storage.StorageProvider, coord *pan115.Coordinator, ttl time.Duration) *PlaybackProxy {
	if coord == nil {
		coord = pan115.NewCoordinator(350*time.Millisecond, nil)
	}
	if ttl <= 0 {
		ttl = 10 * time.Minute
	}
	return &PlaybackProxy{
		provider: sp,
		coord:    coord,
		ttl:      ttl,
		cache:    make(map[playbackKey]cachedLink),
		rateHits: make(map[string][]time.Time),
	}
}

// SetSigningKeyPath configures the path to v6.8-compatible strm-sign.key.
func (p *PlaybackProxy) SetSigningKeyPath(path string) {
	p.mu.Lock()
	p.signingKeyPath = strings.TrimSpace(path)
	p.mu.Unlock()
}

// SetShadowMode prevents live 115 direct-link fetches while running in shadow read-only mode.
func (p *PlaybackProxy) SetShadowMode(shadow bool) {
	p.mu.Lock()
	p.shadowMode = shadow
	if shadow {
		clear(p.cache)
	}
	p.mu.Unlock()
}

func (p *PlaybackProxy) allowRedirectRate(remoteAddr string) bool {
	host, _, err := net.SplitHostPort(remoteAddr)
	if err != nil {
		host = remoteAddr
	}
	now := time.Now()
	cutoff := now.Add(-redirectRateLimitWindow)

	p.rateMu.Lock()
	defer p.rateMu.Unlock()

	// Preserve rate limits for every currently tracked host. At capacity,
	// retire only expired entries; reject unknown hosts rather than evict
	// a live budget. This also bounds memory under arbitrary source churn.
	if _, known := p.rateHits[host]; !known && len(p.rateHits) >= redirectRateHosts {
		for h, hits := range p.rateHits {
			if len(hits) == 0 || !hits[len(hits)-1].After(cutoff) {
				delete(p.rateHits, h)
			}
		}
		if len(p.rateHits) >= redirectRateHosts {
			return false
		}
	}
	hits := p.rateHits[host]
	kept := hits[:0]
	for _, ts := range hits {
		if ts.After(cutoff) {
			kept = append(kept, ts)
		}
	}
	if len(kept) >= redirectRateLimitMax {
		p.rateHits[host] = kept
		return false
	}
	p.rateHits[host] = append(kept, now)
	return true
}

// A supplied UA must be usable verbatim as an HTTP header. Missing, duplicate,
// whitespace-padded or ambiguous values cannot safely use UA-bound redirects.
func usablePlaybackUA(values []string) bool {
	if len(values) != 1 || len(values[0]) > 512 || strings.TrimSpace(values[0]) != values[0] || values[0] == "" {
		return false
	}
	for _, c := range values[0] {
		if c < 32 || c > 126 {
			return false
		}
	}
	return true
}

func (p *PlaybackProxy) resolveDirectLink(ctx context.Context, fileID, userAgent string) (string, error) {
	if !usablePlaybackUA([]string{userAgent}) {
		return "", errPlaybackUA
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	key := playbackKey{fileID, userAgent}
	p.mu.Lock()
	if p.shadowMode {
		p.mu.Unlock()
		return "", errPlaybackShadow
	}
	if p.coord.State().Open {
		clear(p.cache)
		p.mu.Unlock()
		return "", pan115.ErrCircuitOpen
	}
	if item, ok := p.cache[key]; ok && time.Now().Before(item.expiresAt) {
		p.mu.Unlock()
		return item.url, nil
	}
	if f := p.flight; f != nil {
		// At most one unresolved link per configured account. Clients requesting
		// the same file/UA share its outcome; other files do not queue an API burst.
		p.mu.Unlock()
		if f.key != key {
			return "", errPlaybackBusy
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-f.done:
			if err := ctx.Err(); err != nil {
				return "", err
			}
			if p.coord.State().Open {
				return "", pan115.ErrCircuitOpen
			}
			return f.url, f.err
		}
	}
	if time.Now().Before(p.nextResolve) {
		p.mu.Unlock()
		return "", errPlaybackBusy
	}
	f := &playbackFlight{key: key, done: make(chan struct{})}
	p.flight = f
	p.mu.Unlock()

	// The originating request owns the operation. Its cancellation fails the
	// group; a follower's cancellation only detaches that follower. Never
	// automatically start another provider call after an uncertain cancellation.
	var directURL string
	callCtx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	err := p.coord.Do(callCtx, pan115.PriorityP0Playback, func(c context.Context) error {
		var lErr error
		if client, ok := p.provider.(interface {
			DirectLinkWithUA(context.Context, string, string) (string, error)
		}); ok {
			directURL, lErr = client.DirectLinkWithUA(c, fileID, userAgent)
		} else {
			directURL, lErr = p.provider.DirectLink(c, fileID)
		}
		return lErr
	})

	p.mu.Lock()
	defer p.mu.Unlock()
	if err == nil {
		err = callCtx.Err()
	}
	if err == nil && p.coord.State().Open {
		err = pan115.ErrCircuitOpen
	}
	if err == nil && p.shadowMode {
		err = errPlaybackShadow
	}
	if err != nil {
		if !errors.Is(err, pan115.ErrFileGone) {
			p.nextResolve = time.Now().Add(playbackFailureCooldown)
		}
		if p.coord.State().Open {
			clear(p.cache)
		}
	} else {
		if len(p.cache) >= 512 {
			for k, v := range p.cache {
				if time.Now().After(v.expiresAt) {
					delete(p.cache, k)
				}
			}
			if len(p.cache) >= 512 {
				for k := range p.cache {
					delete(p.cache, k)
					break
				}
			}
		}
		p.cache[key] = cachedLink{url: directURL, expiresAt: time.Now().Add(p.ttl)}
		f.url = directURL
	}
	f.err = err
	p.flight = nil
	close(f.done)
	if err != nil {
		return "", err
	}
	return directURL, nil
}

func playbackUnavailable(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errPlaybackUA):
		writeJSONError(w, http.StatusBadRequest, "播放请求缺少有效客户端标识")
	case errors.Is(err, pan115.ErrFileGone):
		writeJSONError(w, http.StatusNotFound, "网盘文件已不存在")
	case errors.Is(err, errPlaybackBusy), errors.Is(err, pan115.ErrCircuitOpen), errors.Is(err, pan115.ErrRiskControl), errors.Is(err, pan115.ErrAuthExpired), errors.Is(err, errPlaybackShadow):
		w.Header().Set("Retry-After", "60")
		writeJSONError(w, http.StatusServiceUnavailable, "暂不可解析播放链接")
	default:
		writeJSONError(w, http.StatusBadGateway, "播放直链暂时取不到，请稍后重试")
	}
}

func writeJSONError(w http.ResponseWriter, code int, detail string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]string{"detail": detail})
}

// HandleRedirect implements the v6.8-compatible GET/HEAD /redirect endpoint
// so existing NAS .strm files play seamlessly in Emby/players after cutover.
func (p *PlaybackProxy) HandleRedirect(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		writeJSONError(w, http.StatusMethodNotAllowed, "仅支持 GET/HEAD 播放重定向请求")
		return
	}
	if !p.allowRedirectRate(r.RemoteAddr) {
		w.Header().Set("Retry-After", "60")
		writeJSONError(w, http.StatusTooManyRequests, "播放请求过于频繁，请稍后重试")
		return
	}

	q := r.URL.Query()
	cloudPath := q.Get("path")
	pickcode := q.Get("pickcode")
	driveID := q.Get("driveId")
	sig := q.Get("sig")
	if strings.TrimSpace(cloudPath) == "" || strings.TrimSpace(pickcode) == "" {
		writeJSONError(w, http.StatusBadRequest, "缺少 path 或 pickcode 参数")
		return
	}

	p.mu.RLock()
	keyPath := p.signingKeyPath
	shadow := p.shadowMode
	p.mu.RUnlock()

	key, err := LoadSigningKey(keyPath)
	if err != nil {
		writeJSONError(w, http.StatusServiceUnavailable, err.Error())
		return
	}
	if !VerifyRedirectSignature(cloudPath, pickcode, driveID, sig, key) {
		writeJSONError(w, http.StatusForbidden, "播放链接签名无效")
		return
	}
	if shadow {
		writeJSONError(w, http.StatusServiceUnavailable, "影子只读模式未加载 115 Cookie，已跳过实盘直链解析")
		return
	}
	if p.coord != nil && p.coord.State().Open {
		w.Header().Set("Retry-After", "60")
		writeJSONError(w, http.StatusServiceUnavailable, "115 风控保护已开启")
		return
	}

	if !usablePlaybackUA(r.Header.Values("User-Agent")) {
		playbackUnavailable(w, errPlaybackUA)
		return
	}
	target, err := p.resolveDirectLink(r.Context(), pickcode, r.UserAgent())
	if err != nil {
		playbackUnavailable(w, err)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	http.Redirect(w, r, target, http.StatusFound)
}

func (p *PlaybackProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if strings.TrimRight(r.URL.Path, "/") == "/redirect" {
		p.HandleRedirect(w, r)
		return
	}
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		w.Header().Set("Allow", "GET, HEAD")
		w.WriteHeader(405)
		return
	}
	if !strings.HasPrefix(r.URL.Path, "/proxy/play/") {
		http.NotFound(w, r)
		return
	}
	fileID := strings.TrimSpace(strings.TrimPrefix(r.URL.Path, "/proxy/play/"))
	if fileID == "" || strings.Contains(fileID, "/") {
		http.Error(w, "invalid file id", http.StatusBadRequest)
		return
	}
	if !usablePlaybackUA(r.Header.Values("User-Agent")) {
		playbackUnavailable(w, errPlaybackUA)
		return
	}
	target, err := p.resolveDirectLink(r.Context(), fileID, r.UserAgent())
	if err != nil {
		playbackUnavailable(w, err)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	http.Redirect(w, r, target, http.StatusFound)
}
