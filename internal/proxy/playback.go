package proxy

import (
	"context"
	"net/http"
	"strings"
	"sync"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
)

type cachedLink struct {
	url       string
	expiresAt time.Time
}

// PlaybackProxy serves high-concurrency 302 redirects for Emby/player .strm requests
// under P0 highest priority with short-TTL in-memory direct-link caching.
type PlaybackProxy struct {
	provider storage.StorageProvider
	coord    *pan115.Coordinator
	ttl      time.Duration

	mu    sync.RWMutex
	cache map[string]cachedLink
}

func NewPlaybackProxy(sp storage.StorageProvider, coord *pan115.Coordinator, ttl time.Duration) *PlaybackProxy {
	if ttl <= 0 {
		ttl = 10 * time.Minute
	}
	return &PlaybackProxy{
		provider: sp,
		coord:    coord,
		ttl:      ttl,
		cache:    make(map[string]cachedLink),
	}
}

func (p *PlaybackProxy) ResolveDirectLink(ctx context.Context, fileID string) (string, error) {
	now := time.Now()
	p.mu.RLock()
	if item, ok := p.cache[fileID]; ok && now.Before(item.expiresAt) {
		p.mu.RUnlock()
		return item.url, nil
	}
	p.mu.RUnlock()

	var directURL string
	err := p.coord.Do(ctx, pan115.PriorityP0Playback, func(c context.Context) error {
		var lErr error
		directURL, lErr = p.provider.DirectLink(c, fileID)
		return lErr
	})
	if err != nil {
		return "", err
	}

	p.mu.Lock()
	p.cache[fileID] = cachedLink{url: directURL, expiresAt: time.Now().Add(p.ttl)}
	p.mu.Unlock()
	return directURL, nil
}

func (p *PlaybackProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	fileID := strings.TrimSpace(strings.TrimPrefix(r.URL.Path, "/proxy/play/"))
	if fileID == "" || strings.Contains(fileID, "/") {
		http.Error(w, "invalid file id", http.StatusBadRequest)
		return
	}
	target, err := p.ResolveDirectLink(r.Context(), fileID)
	if err != nil {
		http.Error(w, "failed to resolve direct link", http.StatusBadGateway)
		return
	}
	http.Redirect(w, r, target, http.StatusFound)
}
