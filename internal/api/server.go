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
	"automedia/internal/identity"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

type Server struct {
	mux          *http.ServeMux
	lifecycle    *lifecycle.Manager
	sse          *SSEHub
	panCoord     *pan115.Coordinator
	store        *db.DualStore
	orch         *orchestrator.Orchestrator
	logs         *logbuf.Buffer
	clientMu     sync.RWMutex
	tmdbClient   *tmdb.Client
	psClient     *pansou.Client
	tgUserClient *telegram.UserClient
	tgSyncMu     sync.Mutex
	tgEditMu     sync.Mutex
	v6           *v6CompatState
	webDistDir   string
	version      string
}

type HealthResponse struct {
	Status   string              `json:"status"`
	Version  string              `json:"version"`
	Draining bool                `json:"draining"`
	Lanes    []string            `json:"lanes"`
	Pan115   pan115.CircuitState `json:"pan115"`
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
	s.store = store
	if s.v6 != nil {
		s.v6.store = store
	}
}

// AttachOrchestrator wires the live v7 background orchestrator into API handlers.
func (s *Server) AttachOrchestrator(orch *orchestrator.Orchestrator) {
	s.orch = orch
	if orch != nil {
		orch.SetTelegramPlanner(s.planTelegramSync)
	}
	s.maybeRestoreTelegramSession(context.Background())
}

// AttachClients wires read-only TMDB and PanSou clients into API handlers.
func (s *Server) AttachClients(tc *tmdb.Client, ps *pansou.Client) {
	s.tmdbClient = tc
	s.psClient = ps
}

// AttachLogBuffer wires the in-memory structured log ring buffer into API handlers.
func (s *Server) AttachLogBuffer(b *logbuf.Buffer) {
	s.logs = b
}

func (s *Server) routes() {
	s.mux.HandleFunc("GET /api/v7/health", s.handleHealth)
	s.mux.Handle("GET /api/v7/events", s.sse)
	s.mux.HandleFunc("POST /api/v7/diagnostics/dry-run", s.handleDryRun)
	s.mux.HandleFunc("POST /api/v7/diagnostics/export", s.handleDiagnosticExport)
	s.mux.HandleFunc("GET /api/v7/pan115/circuit", s.handleCircuitState)
	s.mux.HandleFunc("POST /api/v7/pan115/circuit/reset", s.handleCircuitReset)
	s.registerV6CompatRoutes()
	if s.webDistDir != "" {
		s.mux.HandleFunc("/", s.handleSPA)
	}
}

func (s *Server) Handler() http.Handler {
	return s.mux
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
	var cs pan115.CircuitState
	if s.panCoord != nil {
		cs = s.panCoord.State()
	}
	WriteJSON(w, http.StatusOK, HealthResponse{
		Status:   status,
		Version:  s.version,
		Draining: s.lifecycle.IsDraining(),
		Lanes:    []string{"express", "unattended"},
		Pan115:   cs,
	})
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
	candidate := filepath.Join(s.webDistDir, cleanPath)
	if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
		http.ServeFile(w, r, candidate)
		return
	}
	indexPath := filepath.Join(s.webDistDir, "index.html")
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
