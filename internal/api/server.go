package api

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/telegram"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/hotupdate"
	"automedia/internal/identity"
	"automedia/internal/runtime/airing"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
)

type Server struct {
	configStore              *settings.Store
	effectiveConfig          settings.Snapshot
	configPreviews           previewCache
	nas                      nasChecks
	hot                      *hotupdate.Manager
	mux                      *http.ServeMux
	lifecycle                *lifecycle.Manager
	sse                      *SSEHub
	panCoord                 *pan115.Coordinator
	store                    *db.DualStore
	orch                     *orchestrator.Orchestrator
	logs                     *logbuf.Buffer
	clientMu                 sync.RWMutex
	tmdbClient               *tmdb.Client
	psClient                 *pansou.Client
	panClient                *pan115.Client
	driveProbeMu             sync.RWMutex
	driveProbes              map[string]driveProbeState
	tgUserClient             *telegram.UserClient
	tgSyncMu                 sync.Mutex
	tgEditMu                 sync.Mutex
	playerProjectionMu       sync.Mutex
	playerProjectionWorkerMu sync.Mutex
	playerProjectionStore    *db.DualStore
	playerProjectionCancel   context.CancelFunc
	v6                       *v6CompatState
	assetGrant               assetGrantRuntime
	agentPlayback            AgentPlaybackStatus
	webDistDir               string
	version                  string
}

// AgentPlaybackStatus captures the listener configuration for readiness and
// system status reporting.
type AgentPlaybackStatus struct {
	Enabled       bool
	Mode          string
	PublicEnabled bool
}

// Public health is intentionally limited to process state. Provider details
// belong on the authenticated circuit endpoint.
type HealthResponse struct {
	Status  string `json:"status"`
	Version string `json:"version"`
}

type DryRunRequest struct {
	Work           identity.WorkContext `json:"work"`
	SourceOrigin   string               `json:"source_origin"`
	Filenames      []string             `json:"filenames"`
	WantedEpisodes []string             `json:"wanted_episodes"`
}

type DryRunResponse struct {
	Actions []identity.DryRunAction `json:"actions"`
}

type DiagnosticExportRequest struct {
	Work   identity.WorkContext    `json:"work"`
	Inputs []identity.ResolveInput `json:"inputs"`
}

func NewServer(lm *lifecycle.Manager, sse *SSEHub, panCoord *pan115.Coordinator, webDistDir, version string) *Server {
	s := &Server{
		mux:        http.NewServeMux(),
		lifecycle:  lm,
		sse:        sse,
		panCoord:   panCoord,
		webDistDir: webDistDir,
		version:    version,
	}
	s.routes()
	return s
}

// AttachStore injects the v7 DualStore used by the v6.8 WebFrontend compatibility routes.
func (s *Server) AttachStore(store *db.DualStore) {
	s.AttachStoreDeferred(store)
	s.ActivateStoreProjection()
}

// AttachStoreDeferred is used while a hot-update candidate is awaiting parent
// authorization. It only binds the handles; even old unprojected commands
// remain untouched until activation succeeds.
func (s *Server) AttachStoreDeferred(store *db.DualStore) {
	s.store = store
	if s.v6 != nil {
		s.v6.store = store
	}
}

// ActivateStoreProjection starts exactly one store-lifetime business worker
// and projects the already committed player declarations.
func (s *Server) ActivateStoreProjection() {
	if s.startPlayerProjection(s.store) {
		s.projectPlayerCommands(context.Background())
	}
}

// AttachOrchestrator wires the live v7 background orchestrator into API handlers.
func (s *Server) AttachOrchestrator(orch *orchestrator.Orchestrator) {
	s.orch = orch
	if orch != nil {
		orch.SetInventoryRunner(s.inventoryRun)
		orch.SetTelegramPlanner(s.planTelegramSync)
		orch.SetTelegramCatalog(s.telegramCatalog)
		if c := s.getTMDBClient(); c != nil && s.store != nil && s.store.Core != nil {
			observer := airing.NewTracking(s.store.Core, c)
			if s.effectiveConfig.Bool("observeSubscriptionAiring") {
				observer = airing.New(s.store.Core, c)
			}
			orch.SetAiringPlanner(observer.Plan)
		}
	}
	s.maybeRestoreTelegramSession(context.Background())
}

// AttachClients wires read-only TMDB and PanSou clients into API handlers.
func (s *Server) AttachClients(tc *tmdb.Client, ps *pansou.Client) {
	s.tmdbClient = tc
	s.psClient = ps
}

// AttachPan115Client wires the shared 115 client used by drive probes and read-only transfer observations.
func (s *Server) AttachPan115Client(c *pan115.Client) {
	s.clientMu.Lock()
	s.panClient = c
	s.clientMu.Unlock()
}

// AttachLogBuffer wires the in-memory structured log ring buffer into API handlers.
func (s *Server) AttachLogBuffer(b *logbuf.Buffer) {
	s.logs = b
}

// AttachAgentPlayback records whether the native Agent playback listener is enabled.
func (s *Server) AttachAgentPlayback(status AgentPlaybackStatus) {
	s.agentPlayback = status
}

func (s *Server) routes() {
	s.mux.HandleFunc("GET /api/v7/health", s.handleHealth)
	s.mux.HandleFunc("GET /api/v7/events", s.withV6Auth(s.handleConsoleEvents))
	s.mux.HandleFunc("POST /api/v7/diagnostics/dry-run", s.withV6Auth(s.handleDryRun))
	s.mux.HandleFunc("POST /api/v7/diagnostics/export", s.withV6Auth(s.handleDiagnosticExport))
	s.mux.HandleFunc("GET /api/v7/pan115/circuit", s.withV6Auth(s.handleCircuitState))
	s.mux.HandleFunc("POST /api/v7/pan115/circuit/reset", s.withV6Auth(s.handleCircuitReset))
	s.registerV6CompatRoutes()
	if s.webDistDir != "" {
		s.mux.HandleFunc("/", s.handleSPA)
	}
}

func (s *Server) AttachUpdates(m *hotupdate.Manager) { s.hot = m }

func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		draining := s.lifecycle != nil && s.lifecycle.IsDraining() || s.hot != nil && s.hot.Switching()
		if draining && r.Method != "GET" && r.Method != "HEAD" {
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "正在切换应用，请稍后重试。"})
			return
		}
		s.mux.ServeHTTP(w, r)
	})
}

// MountPlaybackProxy registers the P0 302 playback redirect handlers at /proxy/play/
// and v6.8-compatible GET/HEAD /redirect.
func (s *Server) MountPlaybackProxy(h http.Handler) {
	if h != nil {
		s.mux.Handle("/proxy/play/", h)
		s.mux.Handle("GET /redirect", h)
		s.mux.Handle("HEAD /redirect", h)
	}
}

func (s *Server) handleHealth(w http.ResponseWriter, _ *http.Request) {
	status := "ok"
	if s.lifecycle.IsDraining() {
		status = "draining"
	}
	WriteJSON(w, http.StatusOK, HealthResponse{Status: status, Version: s.version})
}

func (s *Server) handleDryRun(w http.ResponseWriter, r *http.Request) {
	var req DryRunRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid json payload"})
		return
	}
	wanted := make(map[string]bool, len(req.WantedEpisodes))
	for _, ep := range req.WantedEpisodes {
		wanted[ep] = true
	}
	actions := identity.DryRunOrganize(req.Work, req.SourceOrigin, req.Filenames, wanted)
	WriteJSON(w, http.StatusOK, DryRunResponse{Actions: actions})
}

func (s *Server) handleDiagnosticExport(w http.ResponseWriter, r *http.Request) {
	var req DiagnosticExportRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid json payload"})
		return
	}
	bundle := identity.ExportDiagnosticBundle(req.Work, req.Inputs)
	WriteJSON(w, http.StatusOK, bundle)
}

func (s *Server) handleCircuitState(w http.ResponseWriter, _ *http.Request) {
	if s.panCoord == nil {
		WriteJSON(w, http.StatusOK, pan115.CircuitState{})
		return
	}
	WriteJSON(w, http.StatusOK, s.panCoord.State())
}

func (s *Server) handleCircuitReset(w http.ResponseWriter, _ *http.Request) {
	if s.panCoord != nil {
		s.panCoord.ResetCircuit()
		s.sse.Publish("pan115.circuit", s.panCoord.State())
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true, "open": false})
}

func (s *Server) handleSPA(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/api/") {
		http.NotFound(w, r)
		return
	}
	cleanPath := filepath.Clean(strings.TrimPrefix(r.URL.Path, "/"))
	if !filepath.IsLocal(cleanPath) {
		http.NotFound(w, r)
		return
	}
	dirs := []string{s.webDistDir}
	if s.hot != nil {
		dirs = s.hot.WebDirs(s.webDistDir)
	}
	// Vite names chunks by content. Keep the previous assets accessible to
	// open tabs, but never serve an old index or stale non-hashed document.
	if !strings.HasPrefix(cleanPath, "assets/") {
		dirs = dirs[:1]
		w.Header().Set("Cache-Control", "no-cache")
	}
	for _, dir := range dirs {
		candidate := filepath.Join(dir, cleanPath)
		if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
			http.ServeFile(w, r, candidate)
			return
		}
	}
	if strings.HasPrefix(cleanPath, "assets/") {
		http.NotFound(w, r)
		return
	}
	indexPath := filepath.Join(dirs[0], "index.html")
	if _, err := os.Stat(indexPath); err != nil {
		http.Error(w, "WebFrontend/dist not built", http.StatusServiceUnavailable)
		return
	}
	http.ServeFile(w, r, indexPath)
}

func WriteJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}
