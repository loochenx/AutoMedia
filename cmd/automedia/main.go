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
	"strings"
	"syscall"
	"time"

	"automedia/internal/api"
	"automedia/internal/hotupdate"
	"automedia/internal/netroute"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
)

var version = "dev"
var updateRoot = hotupdate.Root

func main() {
	logger := slog.New(logbuf.NewTeeHandler(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}), nil))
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
	bootCtx, bootCancel := context.WithTimeout(context.Background(), 15*time.Second)
	dualStore, err := db.OpenDualStore(bootCtx, dataDir)
	if err != nil {
		bootCancel()
		slog.Error("failed to open dual SQLite store", "data_dir", dataDir, "error", err)
		os.Exit(1)
	}
	lm.Register("dual_sqlite", dualStore.Close)

	// Only deployment boundaries are read from the environment after bootstrap.
	// A failed migration is not a new installation: never substitute defaults.
	configStore := settings.New(dualStore.Core)
	effective, err := configStore.Bootstrap(bootCtx, os.LookupEnv)
	bootCancel()
	if err != nil {
		slog.Error("cannot initialize persisted application settings", "error", err)
		os.Exit(1)
	}
	if skipped := effective.BootstrapSkipped(); len(skipped) > 0 {
		slog.Warn("legacy settings require review", "fields", skipped)
	}
	if updates != nil {
		if proxyURL := effective.String("httpProxy"); proxyURL != "" {
			updates.Transport = netroute.NewHTTP(proxyURL, netroute.DeploymentBypass(), 90*time.Second).Transport
		}
	}
	services, err := buildRuntime(effective, os.Getenv("AUTOMEDIA_SHADOW_MODE"), netroute.DeploymentBypass(), strmKeyPath, func(reason string) {
		slog.Warn("pan115 global risk circuit breaker tripped", "reason", reason)
		sse.Publish("pan115.circuit", map[string]any{"open": true, "reason": reason})
	})
	if err != nil {
		slog.Error("cannot initialize configured services", "error", err)
		os.Exit(1)
	}
	logs := services.logs
	logFilePath := filepath.Join(dataDir, "logs", "automedia.log")
	fileSink, sinkErr := logbuf.NewRotatingFileSink(logFilePath, 10<<20, 5)
	if sinkErr != nil {
		slog.Warn("rotating log file unavailable", "path", logFilePath, "error", sinkErr)
	} else {
		lm.Register("log_file", fileSink.Close)
	}
	logs.SetOnAdd(func(e logbuf.Entry) {
		if fileSink != nil {
			_ = fileSink.Write(e)
		}
		sse.Publish("log.entry", e)
	})
	baseHandler := slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo})
	slog.SetDefault(slog.New(logbuf.NewTeeHandler(baseHandler, logs)))
	jc := jobcenter.New(jobcenter.DefaultConfig())
	orch := services.orchestrator(dualStore, jc, sse)
	playbackProxy := services.playback

	modeLabel := "正式模式"
	if services.shadow {
		modeLabel = "影子只读模式"
	}
	logs.Info("main", "AutoMedia v7 Go 运行时已启动（"+version+" · "+modeLabel+"）")

	apiServer := api.NewServer(lm, sse, services.coord, webDist, version)
	apiServer.AttachSettings(configStore, effective)
	apiServer.AttachStoreDeferred(dualStore)
	apiServer.AttachUpdates(updates)
	apiServer.AttachClients(services.tmdb, services.pansou)
	apiServer.AttachPan115Client(services.pan)
	apiServer.AttachAssetGrantRuntime(services.delivery.AccountBinding, services.delivery.DriveID, strmKeyPath, services.pan)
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
	var agentListener net.Listener
	var agentSrv *http.Server
	if mode := os.Getenv("AUTOMEDIA_REX_LAN_PLAYBACK_MODE"); mode != "" {
		var h http.Handler
		var e error
		lanAuthority := os.Getenv("AUTOMEDIA_AGENT_LAN_AUTHORITY")
		publicHost := strings.TrimSpace(os.Getenv("AUTOMEDIA_AGENT_PUBLIC_HOST"))
		record := func(reason string) { logs.Info("playback", reason) }
		switch mode {
		case "observe":
			h, e = proxy.NewAgentIngressObserverWithHosts(lanAuthority, publicHost, record)
		case "managed":
			h, e = proxy.NewAgentFilesWithHosts(os.Getenv("AUTOMEDIA_AGENT_UPSTREAM_URL"), lanAuthority, publicHost, os.Getenv("AUTOMEDIA_AGENT_MANAGED_REDIRECT_ORIGINS"), effective.String("pan115DriveId"), playbackProxy, record)
		default:
			e = errors.New("invalid Agent playback mode")
		}
		if e != nil {
			slog.Error("invalid Agent playback deployment settings")
			os.Exit(1)
		}
		agentListener, e = net.Listen("tcp", ":8098")
		if e != nil {
			slog.Error("Agent playback port unavailable")
			os.Exit(1)
		}
		apiServer.AttachAgentPlayback(api.AgentPlaybackStatus{
			Enabled:       true,
			Mode:          mode,
			PublicEnabled: publicHost != "",
		})
		agentSrv = &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16384}
		lm.Register("agent_files_http", agentSrv.Shutdown)
	}

	if mode == "--candidate" {
		// All configured ports are reserved, but no user traffic or scheduled work has
		// started. Exercise the real handlers against the newly opened stores.
		for _, path := range []string{"/readyz", "/"} {
			rr := httptest.NewRecorder()
			apiServer.Handler().ServeHTTP(rr, httptest.NewRequest("GET", path, nil))
			if rr.Code != 200 || (path == "/" && !bytes.Contains(rr.Body.Bytes(), []byte(`id="root"`))) {
				os.Exit(1)
			}
		}
	}
	recoverInterrupted := func() error {
		if services.shadow {
			return nil
		}
		return orch.RecoverInterrupted(context.Background())
	}
	var recoveryErr error
	if mode == "--candidate" {
		recoveryErr = hotupdate.AwaitCommitAndRecover(recoverInterrupted)
	} else {
		recoveryErr = recoverInterrupted()
	}
	if recoveryErr != nil {
		slog.Error("cannot reconcile interrupted transfers", "error", recoveryErr)
		os.Exit(1)
	}
	jc.Start(2, 2)
	if !services.shadow {
		apiServer.ActivateStoreProjection()
	}
	apiServer.AttachOrchestrator(orch)
	orch.Start()

	if !services.shadow {
		maintCtx, maintCancel := context.WithCancel(context.Background())
		maintDone := make(chan struct{})
		go func() {
			defer close(maintDone)
			timer := time.NewTimer(5 * time.Minute)
			defer timer.Stop()
			for {
				select {
				case <-maintCtx.Done():
					return
				case <-timer.C:
					runCtx, cancel := context.WithTimeout(maintCtx, 5*time.Minute)
					report, mErr := dualStore.RunMaintenance(runCtx, filepath.Join(dataDir, "backups"), time.Now(), 7, 0, 0)
					if mErr != nil {
						slog.Warn("database maintenance finished with errors", "error", mErr)
					} else {
						slog.Info("database maintenance completed", "backup", report.BackupPath, "pruned_jobs", report.Prune.PrunedJobs, "expired_sessions", report.Prune.ExpiredSessions)
					}
					if !services.shadow {
						if removed, cErr := orch.CleanOrphanTempDirs(runCtx, 24*time.Hour); cErr != nil {
							slog.Warn("orphan temp dir cleanup failed", "error", cErr)
						} else if removed > 0 {
							slog.Info("orphan temp dirs cleaned", "count", removed)
						}
					}
					cancel()
					timer.Reset(24 * time.Hour)
				}
			}
		}()
		lm.Register("maintenance", func(ctx context.Context) error {
			maintCancel()
			select {
			case <-maintDone:
				return nil
			case <-ctx.Done():
				return ctx.Err()
			}
		})
	}
	httpSrv := &http.Server{
		Addr:              addr,
		Handler:           apiServer.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	lm.Register("http", httpSrv.Shutdown)

	if agentSrv != nil {
		go func() {
			if e := agentSrv.Serve(agentListener); e != nil && !errors.Is(e, http.ErrServerClosed) {
				slog.Error("Agent playback listener stopped")
				os.Exit(1)
			}
		}()
	}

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
	// while the last accepted jobs finish, then close HTTP listeners.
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
