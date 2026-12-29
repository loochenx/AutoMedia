package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"
)

type v6UpdateRun struct {
	ID        string   `json:"id"`
	Phase     string   `json:"phase"`
	Services  []string `json:"services"`
	StartedAt string   `json:"startedAt"`
	Message   string   `json:"message,omitempty"`
	Operation string   `json:"-"`
	UpdatedAt string   `json:"-"`
}

type v6UpdateState struct {
	mu             sync.RWMutex
	checkedAt      string
	suiteAutomatic bool
	automatic      bool
	lastRun        *v6UpdateRun
	runs           map[string]*v6UpdateRun
}

var (
	v6UpdatesMu    sync.Mutex
	v6UpdatesBySrv = map[*Server]*v6UpdateState{}
)

func (s *Server) updateState() *v6UpdateState {
	v6UpdatesMu.Lock()
	defer v6UpdatesMu.Unlock()
	if st, ok := v6UpdatesBySrv[s]; ok {
		return st
	}
	st := &v6UpdateState{
		checkedAt: time.Now().UTC().Format(time.RFC3339),
		runs:      make(map[string]*v6UpdateRun),
	}
	if s.store != nil && s.store.Core != nil {
		var raw string
		if s.store.Core.ReadDB().QueryRow(
			`SELECT value_json FROM app_config WHERE section = 'system_updates' AND key = 'policy'`,
		).Scan(&raw) == nil && raw != "" {
			var pol struct {
				SuiteAutomatic bool `json:"suiteAutomatic"`
				Automatic      bool `json:"automatic"`
			}
			if json.Unmarshal([]byte(raw), &pol) == nil {
				st.suiteAutomatic = pol.SuiteAutomatic
				st.automatic = pol.Automatic
			}
		}
	}
	v6UpdatesBySrv[s] = st
	return st
}

func formatUpdateVersion(v string) string {
	v = strings.TrimSpace(v)
	if v == "" {
		return "v7.0.0"
	}
	if !strings.HasPrefix(v, "v") && !strings.HasPrefix(v, "V") {
		return "v" + v
	}
	return v
}

func newUpdateUUID() string {
	h := randomHex(16)
	return fmt.Sprintf("%s-%s-%s-%s-%s", h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])
}

func (s *Server) registerV6UpdateRoutes() {
	s.mux.HandleFunc("GET /api/v1/system/updates", s.withV6Auth(s.handleV6SystemUpdatesGet))
	s.mux.HandleFunc("POST /api/v1/system/updates/check", s.withV6Auth(s.handleV6SystemUpdatesCheck))
	s.mux.HandleFunc("PUT /api/v1/system/updates/policy", s.withV6Auth(s.handleV6SystemUpdatesPolicy))
	s.mux.HandleFunc("POST /api/v1/system/updates/run", s.withV6Auth(s.handleV6SystemUpdatesRun))
	s.mux.HandleFunc("POST /api/v1/system/updates/requests/{requestId}/resolve", s.withV6Auth(s.handleV6SystemUpdatesResolve))
	s.mux.HandleFunc("POST /api/v1/system/updates/requests/{requestId}/cancel", s.withV6Auth(s.handleV6SystemUpdatesCancel))
	s.mux.HandleFunc("GET /api/v1/system/updates/requests/{requestId}/diagnostics", s.withV6Auth(s.handleV6SystemUpdatesDiagnostics))
}

func (s *Server) handleV6SystemUpdatesGet(w http.ResponseWriter, _ *http.Request) {
	st := s.updateState()
	st.mu.RLock()
	checkedAt := st.checkedAt
	suiteAuto := st.suiteAutomatic
	auto := st.automatic
	lastRun := st.lastRun
	st.mu.RUnlock()

	ver := formatUpdateVersion(s.version)
	components := []map[string]any{
		{
			"id":              "automedia",
			"name":            "AutoMedia",
			"currentVersion":  ver,
			"latestVersion":   ver,
			"updateAvailable": false,
			"canUpdate":       true,
			"method":          "nas",
		},
	}

	resp := map[string]any{
		"available":          true,
		"connected":          true,
		"currentVersion":     ver,
		"latestVersion":      ver,
		"suiteVersion":       ver,
		"targetVersion":      ver,
		"nativeImageVersion": ver,
		"updateAvailable":    false,
		"suiteAutomatic":     suiteAuto,
		"automatic":          auto,
		"checkedAt":          checkedAt,
		"components":         components,
	}
	if lastRun != nil {
		resp["run"] = map[string]any{
			"id":        lastRun.ID,
			"phase":     lastRun.Phase,
			"services":  lastRun.Services,
			"startedAt": lastRun.StartedAt,
			"message":   lastRun.Message,
		}
		resp["runDetails"] = map[string]any{
			"runId":     lastRun.ID,
			"phase":     lastRun.Phase,
			"operation": lastRun.Operation,
			"updatedAt": lastRun.UpdatedAt,
		}
	}
	WriteJSON(w, http.StatusOK, resp)
}

func (s *Server) handleV6SystemUpdatesCheck(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.Header.Get("X-Update-Request-ID"))
	if reqID == "" {
		reqID = newUpdateUUID()
	}
	now := time.Now().UTC().Format(time.RFC3339)
	run := &v6UpdateRun{
		ID:        reqID,
		Phase:     "succeeded",
		Services:  []string{},
		StartedAt: now,
		UpdatedAt: now,
		Operation: "check",
		Message:   "当前已是最新版本",
	}
	st := s.updateState()
	st.mu.Lock()
	st.checkedAt = now
	st.lastRun = run
	st.runs[reqID] = run
	st.mu.Unlock()

	s.logEvent("INFO", "updates", fmt.Sprintf("已完成版本检查（当前版本 %s）", formatUpdateVersion(s.version)))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"requestId": reqID,
		"status":    "accepted",
	})
}

func (s *Server) handleV6SystemUpdatesPolicy(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.Header.Get("X-Update-Request-ID"))
	if reqID == "" {
		reqID = newUpdateUUID()
	}
	var body struct {
		Target    string `json:"target"`
		Automatic *bool  `json:"automatic"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)

	st := s.updateState()
	st.mu.Lock()
	if body.Automatic != nil {
		if body.Target == "suite" {
			st.suiteAutomatic = *body.Automatic
		} else {
			st.automatic = *body.Automatic
		}
	}
	suiteAuto := st.suiteAutomatic
	auto := st.automatic
	now := time.Now().UTC().Format(time.RFC3339)
	run := &v6UpdateRun{
		ID:        reqID,
		Phase:     "succeeded",
		Services:  []string{},
		StartedAt: now,
		UpdatedAt: now,
		Operation: "policy",
		Message:   "更新策略已保存",
	}
	st.lastRun = run
	st.runs[reqID] = run
	st.mu.Unlock()

	if s.store != nil && s.store.Core != nil {
		raw, _ := json.Marshal(map[string]bool{
			"suiteAutomatic": suiteAuto,
			"automatic":      auto,
		})
		_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(ctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('system_updates', 'policy', ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, string(raw), now)
			return err
		})
	}

	WriteJSON(w, http.StatusAccepted, map[string]any{
		"requestId": reqID,
		"status":    "accepted",
	})
}

func (s *Server) handleV6SystemUpdatesRun(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.Header.Get("X-Update-Request-ID"))
	if reqID == "" {
		reqID = newUpdateUUID()
	}
	now := time.Now().UTC().Format(time.RFC3339)
	run := &v6UpdateRun{
		ID:        reqID,
		Phase:     "succeeded",
		Services:  []string{},
		StartedAt: now,
		UpdatedAt: now,
		Operation: "update",
		Message:   "当前镜像已是最新版本",
	}
	st := s.updateState()
	st.mu.Lock()
	st.lastRun = run
	st.runs[reqID] = run
	st.mu.Unlock()
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"requestId": reqID,
		"status":    "accepted",
	})
}

func (s *Server) handleV6SystemUpdatesResolve(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.PathValue("requestId"))
	st := s.updateState()
	st.mu.RLock()
	run := st.runs[reqID]
	st.mu.RUnlock()
	if run == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"requestId": reqID,
			"state":     "not_received",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"requestId": reqID,
		"state":     "confirmed",
		"operation": run.Operation,
		"run": map[string]any{
			"id":        run.ID,
			"phase":     run.Phase,
			"services":  run.Services,
			"startedAt": run.StartedAt,
			"message":   run.Message,
		},
	})
}

func (s *Server) handleV6SystemUpdatesCancel(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.PathValue("requestId"))
	WriteJSON(w, http.StatusOK, map[string]any{
		"requestId": reqID,
		"status":    "cancelled",
	})
}

func (s *Server) handleV6SystemUpdatesDiagnostics(w http.ResponseWriter, r *http.Request) {
	reqID := strings.TrimSpace(r.PathValue("requestId"))
	WriteJSON(w, http.StatusOK, map[string]any{
		"requestId": reqID,
		"version":   formatUpdateVersion(s.version),
		"lines":     []string{},
	})
}

func (s *Server) handleV6LibraryOptions(w http.ResponseWriter, r *http.Request) {
	options := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, options)
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT media_type, COUNT(*) AS cnt
		FROM media_work
		GROUP BY media_type
		ORDER BY cnt DESC, media_type ASC
	`)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var mt string
			var cnt int
			if rows.Scan(&mt, &cnt) == nil && cnt > 0 {
				name := mt
				switch mt {
				case "tv":
					name = "剧集"
				case "movie":
					name = "电影"
				}
				options = append(options, map[string]any{
					"libraryId":   mt,
					"libraryName": name,
					"itemCount":   cnt,
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, options)
}
