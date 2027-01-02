package main

import (
	"crypto/sha256"
	"fmt"
	"net/http"
	"strings"
	"time"

	"automedia/internal/adapter/emby"
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/netroute"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

// Immutable after construction; changing persisted settings does not redirect
// an admitted job, reconnect a provider or mutate an existing asset.
type runtimeServices struct {
	shadow   bool
	logs     *logbuf.Buffer
	coord        *pan115.Coordinator
	pan          *pan115.Client
	panHTTP      *http.Client
	playbackHTTP *http.Client
	pansou       *pansou.Client
	tmdb     *tmdb.Client
	emby     pipeline.EmbyRefresher
	paths    *pathmap.Resolver
	playback *proxy.PlaybackProxy
	delivery orchestrator.DeliveryDeps
}

func buildRuntime(s settings.Snapshot, shadowFlag, bypass, signingKeyPath string, onBreaker func(string)) (*runtimeServices, error) {
	paths, err := pathmap.NewResolver(pathmap.Config{
		CloudTempRoot: s.String("tempDir"), CloudLibraryRoot: s.String("targetDir"),
		CloudRecycleRoot: s.String("recycleDir"), LocalSTRMRoot: s.String("localMediaRoot"),
		EmbyMediaRoot: s.String("embyMediaRoot"),
	})
	if err != nil {
		return nil, err
	}
	cookie, drive := s.String("pan115Cookie"), s.String("pan115DriveId")
	deploymentShadow := strings.EqualFold(strings.TrimSpace(shadowFlag), "true") || strings.TrimSpace(shadowFlag) == "1"
	shadow := cookie == "" || drive == "" || deploymentShadow
	r := &runtimeServices{
		paths: paths, shadow: shadow, logs: logbuf.New(s.Int("logBufferSize")),
		coord: pan115.NewCoordinator(350*time.Millisecond, onBreaker),
		delivery: orchestrator.DeliveryDeps{DriveID: drive, CloudTempRoot: s.String("tempDir"), CloudLibraryRoot: s.String("targetDir"),
			CloudRecycleRoot: s.String("recycleDir"), RedirectBaseURL: s.String("redirectBaseURL"),
			PlayBaseURL: s.String("playBaseURL"), STRMKeyPath: signingKeyPath},
	}
	if !shadow {
		r.delivery.AccountBinding = fmt.Sprintf("%x", sha256.Sum256([]byte(drive+"\x00"+cookie)))
	}
	netProxy := s.String("httpProxy")
	panHTTP := netroute.NewHTTP(netProxy, bypass, 25*time.Second)
	r.pan = pan115.NewClient(pan115.ClientConfig{
		Cookie: cookie, UserAgent: s.String("pan115UserAgent"), HTTPClient: panHTTP,
	}, r.coord)
	// Direct-link resolution for playback must not route through the outbound proxy.
	playbackHTTP := netroute.NewHTTP("", "", 25*time.Second)
	panPlayback := pan115.NewClient(pan115.ClientConfig{
		Cookie: cookie, UserAgent: s.String("pan115UserAgent"), HTTPClient: playbackHTTP,
	}, r.coord)
	r.panHTTP = panHTTP
	r.playbackHTTP = playbackHTTP
	r.playback = proxy.NewPlaybackProxy(panPlayback, r.coord, 5*time.Minute)
	r.playback.SetSigningKeyPath(signingKeyPath)
	r.playback.SetShadowMode(shadow)
	if addr := s.String("pansouAPIAddress"); addr != "" {
		r.pansou = pansou.NewClient(pansou.Config{BaseURL: addr, Token: s.String("pansouToken")})
	}
	if key := s.String("tmdbAPIKey"); key != "" {
		proxyURL := ""
		if s.Bool("tmdbUseProxy") {
			proxyURL = netProxy
		}
		r.tmdb = tmdb.NewClient(tmdb.Config{APIKey: key, BaseURL: s.String("tmdbAPIBaseURL"),
			HTTPClient: netroute.NewHTTP(proxyURL, bypass, 15*time.Second)})
	}
	if addr, key := s.String("embyURL"), s.String("embyAPIKey"); addr != "" && key != "" {
		// The NAS media server is a direct integration, like PanSou. Do not
		// send an Emby API key to an application-configured outbound proxy.
		r.emby = emby.NewClient(addr, key, netroute.NewHTTP("", "", 10*time.Second))
	}
	return r, nil
}

func (r *runtimeServices) orchestrator(store *db.DualStore, jobs *jobcenter.Center, events pipeline.EventPublisher) *orchestrator.Orchestrator {
	o := orchestrator.New(store, jobs, r.pansou, events, orchestrator.Config{Interval: 15 * time.Minute, ShadowMode: r.shadow})
	delivery := r.delivery
	delivery.Storage = r.pan
	delivery.Executor = pipeline.NewExecutor(r.pan, r.pan, r.coord, r.paths, orchestrator.NewSQLiteIntentStore(store), nil, r.emby, events)
	o.SetDelivery(delivery)
	o.SetLogBuffer(r.logs)
	return o
}
