package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/api"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

const version = "7.0.0-alpha.3"

func main() {
	logger := slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	addr := envOr("AUTOMEDIA_ADDR", ":1158")
	webDist := envOr("AUTOMEDIA_WEB_DIST", "WebFrontend/dist")
	dataDir := envOr("AUTOMEDIA_DATA_DIR", "data/v7")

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
	panClient := pan115.NewClient(pan115.ClientConfig{
		Cookie:    panCookie,
		UserAgent: envOr("AUTOMEDIA_PAN115_UA", "Mozilla/5.0"),
	}, panCoord)
	playbackProxy := proxy.NewPlaybackProxy(panClient, panCoord, 5*time.Minute)

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)
	lm.Register("jobcenter", jc.Drain)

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
	shadowMode := panCookie == "" || os.Getenv("AUTOMEDIA_SHADOW_MODE") == "true" || os.Getenv("AUTOMEDIA_SHADOW_MODE") == "1"
	orch := orchestrator.New(dualStore, jc, psClient, sse, orchestrator.Config{
		Interval:   15 * time.Minute,
		ShadowMode: shadowMode,
	})
	orch.SetLogBuffer(logs)
	orch.Start()
	lm.Register("orchestrator", orch.Stop)

	modeLabel := "正式模式"
	if shadowMode {
		modeLabel = "影子只读模式"
	}
	logs.Info("main", "AutoMedia v7 Go 运行时已启动（"+version+" · "+modeLabel+"）")

	apiServer := api.NewServer(lm, sse, panCoord, webDist, version)
	apiServer.AttachStore(dualStore)
	apiServer.AttachOrchestrator(orch)
	apiServer.AttachClients(tmdbClient, psClient)
	apiServer.AttachLogBuffer(logs)
	apiServer.MountPlaybackProxy(playbackProxy)
	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           apiServer.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	lm.Register("http", httpSrv.Shutdown)

	errCh := make(chan error, 1)
	go func() {
		slog.Info("AutoMedia v7 Go runtime starting", "addr", addr, "version", version, "data_dir", dataDir, "web_dist", webDist)
		if err := httpSrv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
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
