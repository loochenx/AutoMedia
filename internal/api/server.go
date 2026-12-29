package api

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"automedia/internal/runtime/lifecycle"
)

type Server struct {
	mux        *http.ServeMux
	lifecycle  *lifecycle.Manager
	sse        *SSEHub
	webDistDir string
	version    string
}

type HealthResponse struct {
	Status   string   `json:"status"`
	Version  string   `json:"version"`
	Draining bool     `json:"draining"`
	Lanes    []string `json:"lanes"`
}

func NewServer(lm *lifecycle.Manager, sse *SSEHub, webDistDir, version string) *Server {
	s := &Server{
		mux:        http.NewServeMux(),
		lifecycle:  lm,
		sse:        sse,
		webDistDir: webDistDir,
		version:    version,
	}
	s.routes()
	return s
}

func (s *Server) routes() {
	s.mux.HandleFunc("GET /api/v7/health", s.handleHealth)
	s.mux.Handle("GET /api/v7/events", s.sse)
	if s.webDistDir != "" {
		s.mux.HandleFunc("/", s.handleSPA)
	}
}

func (s *Server) Handler() http.Handler {
	return s.mux
}

func (s *Server) handleHealth(w http.ResponseWriter, _ *http.Request) {
	status := "ok"
	if s.lifecycle.IsDraining() {
		status = "draining"
	}
	// Non-nil slice guarantee prevents JSON "null" from crashing frontend .map() calls.
	WriteJSON(w, http.StatusOK, HealthResponse{
		Status:   status,
		Version:  s.version,
		Draining: s.lifecycle.IsDraining(),
		Lanes:    []string{"express", "unattended"},
	})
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
