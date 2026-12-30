package main

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"automedia/internal/adapter/emby"
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/api"
	"automedia/internal/hotupdate"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

var version = "dev"
var updateRoot = hotupdate.Root

func main() {
	logger := slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	var updates *hotupdate.Manager
	var swap <-chan struct{}
	mode := ""
	if len(os.Args) > 1 {
		mode = os.Args[1]
	}
	base := "v" + envOr("AUTOMEDIA_IMAGE_VERSION", version)
	abi, backend := os.Getenv("AUTOMEDIA_UPDATE_ABI"), os.Getenv("AUTOMEDIA_BACKEND_ID")
	if mode == "--supervise" {
		executable, err := os.Executable()
		if err == nil {
			err = hotupdate.Supervise(updateRoot, base, abi, backend, executable)
		}
		if err != nil {
			slog.Error("supervisor stopped", "error", err)
			os.Exit(1)
		}
		return
	}
	if mode == "--worker" || mode == "--candidate" {
		var err error
		updates, err = hotupdate.Open(updateRoot, base, abi, backend, mode == "--candidate")
		if err != nil || updates.Current().BinaryVersion != "v"+version {
			slog.Error("invalid update state")
			os.Exit(1)
		}
		swap = updates.Switch
	}

	addr := envOr("AUTOMEDIA_ADDR", ":1158")
	redirectAddr := os.Getenv("AUTOMEDIA_REDIRECT_ADDR")
	webDist := envOr("AUTOMEDIA_WEB_DIST", "WebFrontend/dist")
	dataDir := envOr("AUTOMEDIA_DATA_DIR", "data/v7")
	strmKeyPath := envOr("AUTOMEDIA_STRM_KEY_PATH", filepath.Join(dataDir, "strm-sign.key"))

	lm := lifecycle.NewManager()
	sse := api.NewSSEHub()
	logs := logbuf.New(1000)
	logs.SetOnAdd(func(e logbuf.Entry) {
		sse.Publish("log.entry", e)
	})

	bootCtx, bootCancel := context.WithTimeout(context.Background(), 15*time.Second)
	dualStore, err := db.OpenDualStore(bootCtx, dataDir)
	bootCancel()
	if err != nil {
		slog.Error("failed to open dual SQLite store", "data_dir", dataDir, "error", err)
		os.Exit(1)
	}
	lm.Register("dual_sqlite", dualStore.Close)

	panCoord := pan115.NewCoordinator(350*time.Millisecond, func(reason string) {
		slog.Warn("pan115 global risk circuit breaker tripped", "reason", reason)
		sse.Publish("pan115.circuit", map[string]any{"open": true, "reason": reason})
	})

	panCookie := os.Getenv("AUTOMEDIA_PAN115_COOKIE")
	shadowMode := panCookie == "" || os.Getenv("AUTOMEDIA_SHADOW_MODE") == "true" || os.Getenv("AUTOMEDIA_SHADOW_MODE") == "1"
	panClient := pan115.NewClient(pan115.ClientConfig{
		Cookie:    panCookie,
		UserAgent: envOr("AUTOMEDIA_PAN115_UA", "Mozilla/5.0"),
	}, panCoord)
	playbackProxy := proxy.NewPlaybackProxy(panClient, panCoord, 5*time.Minute)
	playbackProxy.SetSigningKeyPath(strmKeyPath)
	playbackProxy.SetShadowMode(shadowMode)

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)

	var psClient *pansou.Client
	if psURL := os.Getenv("AUTOMEDIA_PANSOU_URL"); psURL != "" {
		psClient = pansou.NewClient(pansou.Config{
			BaseURL: psURL,
			Token:   os.Getenv("AUTOMEDIA_PANSOU_TOKEN"),
		})
	}
	var tmdbClient *tmdb.Client
	if tmdbKey := os.Getenv("AUTOMEDIA_TMDB_API_KEY"); tmdbKey != "" {
		var hc *http.Client
		if os.Getenv("AUTOMEDIA_TMDB_USE_PROXY") != "true" && os.Getenv("AUTOMEDIA_TMDB_USE_PROXY") != "1" {
			tr := http.DefaultTransport.(*http.Transport).Clone()
			tr.Proxy = nil
			hc = &http.Client{Timeout: 15 * time.Second, Transport: tr}
		}
		tmdbClient = tmdb.NewClient(tmdb.Config{
			APIKey:     tmdbKey,
			BaseURL:    os.Getenv("AUTOMEDIA_TMDB_BASE_URL"),
			HTTPClient: hc,
		})
	}
	orch := orchestrator.New(dualStore, jc, psClient, sse, orchestrator.Config{
		Interval:   15 * time.Minute,
		ShadowMode: shadowMode,
	})
	orch.SetLogBuffer(logs)

	cloudLibRoot := envOr("AUTOMEDIA_CLOUD_MEDIA_ROOT", "/Media")
	cloudTempRoot := envOr("AUTOMEDIA_CLOUD_TEMP_ROOT", "/MediaTemp")
	cloudRecycleRoot := envOr("AUTOMEDIA_CLOUD_RECYCLE_ROOT", "/MediaRecycle")
	localSTRMRoot := envOr("AUTOMEDIA_LOCAL_STRM_ROOT", "/media")
	embyMediaRoot := envOr("AUTOMEDIA_EMBY_MEDIA_ROOT", localSTRMRoot)
	if pathResolver, pErr := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: cloudLibRoot,
		CloudTempRoot:    cloudTempRoot,
		CloudRecycleRoot: cloudRecycleRoot,
		LocalSTRMRoot:    localSTRMRoot,
		EmbyMediaRoot:    embyMediaRoot,
	}); pErr == nil {
		var embyRefresher pipeline.EmbyRefresher
		if embyURL := os.Getenv("AUTOMEDIA_EMBY_URL"); embyURL != "" && os.Getenv("AUTOMEDIA_EMBY_API_KEY") != "" {
			embyRefresher = emby.NewClient(embyURL, os.Getenv("AUTOMEDIA_EMBY_API_KEY"), nil)
		}
		exec := pipeline.NewExecutor(
			panClient,
			panClient,
			panCoord,
			pathResolver,
			orchestrator.NewSQLiteIntentStore(dualStore),
			nil,
			embyRefresher,
			sse,
		)
		orch.SetDelivery(orchestrator.DeliveryDeps{
			Executor:         exec,
			DriveID:          os.Getenv("AUTOMEDIA_PAN115_DRIVE_ID"),
			CloudLibraryRoot: cloudLibRoot,
			CloudRecycleRoot: cloudRecycleRoot,
			RedirectBaseURL:  os.Getenv("AUTOMEDIA_REDIRECT_BASE_URL"),
			STRMKeyPath:      strmKeyPath,
			PlayBaseURL:      envOr("AUTOMEDIA_PLAY_BASE_URL", "/proxy/play"),
		})
	} else {
		slog.Warn("failed to initialize pathmap resolver; auto-chase delivery disabled", "error", pErr)
	}

	modeLabel := "正式模式"
	if shadowMode {
		modeLabel = "影子只读模式"
	}
	logs.Info("main", "AutoMedia v7 Go 运行时已启动（"+version+" · "+modeLabel+"）")

	apiServer := api.NewServer(lm, sse, panCoord, webDist, version)
	apiServer.AttachStore(dualStore)
	apiServer.AttachUpdates(updates)
	apiServer.AttachClients(tmdbClient, psClient)
	apiServer.AttachLogBuffer(logs)
	apiServer.MountPlaybackProxy(playbackProxy)
	mainListener, err := net.Listen("tcp", addr)
	if err != nil {
		slog.Error("main listen failed", "error", err)
		os.Exit(1)
	}
	var redirectListener net.Listener
	if redirectAddr != "" {
		redirectListener, err = net.Listen("tcp", redirectAddr)
		if err != nil {
			slog.Error("redirect listen failed", "error", err)
			os.Exit(1)
		}
	}
	if mode == "--candidate" {
		// Both ports are reserved, but no user traffic or scheduled work has
		// started. Exercise the real handlers against the newly opened stores.
		for _, path := range []string{"/readyz", "/"} {
			rr := httptest.NewRecorder()
			apiServer.Handler().ServeHTTP(rr, httptest.NewRequest("GET", path, nil))
			if rr.Code != 200 || (path == "/" && !bytes.Contains(rr.Body.Bytes(), []byte(`id="root"`))) {
				os.Exit(1)
			}
		}
	}
	if err := orch.RecoverInterrupted(context.Background()); err != nil {
		slog.Error("cannot reconcile interrupted transfers", "error", err)
		os.Exit(1)
	}
	if mode == "--candidate" && hotupdate.AwaitCommit() != nil {
		os.Exit(1)
	}
	apiServer.AttachOrchestrator(orch)
	orch.Start()
	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           apiServer.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	lm.Register("http", httpSrv.Shutdown)

	if redirectAddr != "" {
		redirectMux := http.NewServeMux()
		redirectMux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("ok"))
		})
		redirectMux.Handle("GET /redirect", playbackProxy)
		redirectMux.Handle("HEAD /redirect", playbackProxy)
		redirectSrv := &http.Server{
			Addr:              redirectAddr,
			Handler:           redirectMux,
			ReadHeaderTimeout: 10 * time.Second,
		}
		lm.Register("redirect_http", redirectSrv.Shutdown)
		go func() {
			slog.Info("AutoMedia v7 dedicated redirect server starting", "addr", redirectAddr)
			if err := redirectSrv.Serve(redirectListener); err != nil && !errors.Is(err, http.ErrServerClosed) {
				slog.Error("redirect server exited with error", "error", err)
			}
		}()
	}

	// Hooks run in reverse. Keep reads, progress events and playback available
	// while the last accepted jobs finish, then close both HTTP listeners.
	lm.Register("event streams", func(context.Context) error { sse.Stop(); return nil })
	lm.Register("jobcenter", jc.Drain)
	lm.Register("orchestrator", orch.Stop)
	errCh := make(chan error, 1)
	go func() {
		slog.Info("AutoMedia v7 Go runtime starting", "addr", addr, "version", version, "data_dir", dataDir, "web_dist", webDist)
		if err := httpSrv.Serve(mainListener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case err := <-errCh:
		if err != nil {
			slog.Error("server exited with error", "error", err)
			os.Exit(1)
		}
	case <-swap:
		// Never force-cancel an in-flight external write to install an update.
		slog.Info("draining before compatible application update")
		if err := lm.Drain(context.Background()); err != nil {
			updates.RecordFailure()
			slog.Error("update drain failed", "error", err)
			os.Exit(1)
		}
		os.Exit(hotupdate.SwitchExit)
	case sig := <-sigCh:
		slog.Info("received signal, entering graceful drain", "signal", sig.String())
		sse.Publish("system.draining", map[string]string{"reason": sig.String()})
		drainCtx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
		defer cancel()
		if err := lm.Drain(drainCtx); err != nil {
			slog.Error("graceful drain finished with errors", "error", err)
			os.Exit(1)
		}
		slog.Info("AutoMedia v7 Go runtime drained cleanly")
	}
}

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
