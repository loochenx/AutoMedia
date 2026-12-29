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

	"automedia/internal/api"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
)

const version = "7.0.0-alpha.0"

func main() {
	logger := slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	addr := envOr("AUTOMEDIA_ADDR", ":1158")
	webDist := envOr("AUTOMEDIA_WEB_DIST", "WebFrontend/dist")

	lm := lifecycle.NewManager()
	sse := api.NewSSEHub()

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)
	lm.Register("jobcenter", jc.Drain)

	apiServer := api.NewServer(lm, sse, webDist, version)
	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           apiServer.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	lm.Register("http", httpSrv.Shutdown)

	errCh := make(chan error, 1)
	go func() {
		slog.Info("AutoMedia v7 Go runtime starting", "addr", addr, "version", version, "web_dist", webDist)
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
