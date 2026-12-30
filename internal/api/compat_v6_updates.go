package api

import (
	"net/http"
	"time"
)

const nasUpdateReason = "请在飞牛 Web 的 Docker 中对 AutoMedia 使用「检查更新」。"

// Version lookup is read-only. Container changes belong to the NAS.
func (s *Server) registerV6UpdateRoutes() {
	s.mux.HandleFunc("GET /api/v1/system/updates", s.withV6Auth(s.handleV6SystemUpdatesGet))
	s.mux.HandleFunc("POST /api/v1/system/updates/check", s.withV6Auth(s.handleNASCheck))
	s.mux.HandleFunc("POST /api/v1/system/updates/run", s.withV6Auth(s.handleNASInstall))
	for _, pattern := range []string{
		"PUT /api/v1/system/updates/policy",
		"POST /api/v1/system/updates/requests/{requestId}/cancel",
		"GET /api/v1/system/updates/requests/{requestId}/diagnostics",
	} {
		s.mux.HandleFunc(pattern, s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": nasUpdateReason})
		}))
	}
	// An old tab can still have an outstanding request from the previous controller.
	s.mux.HandleFunc("POST /api/v1/system/updates/requests/{requestId}/resolve", s.withV6Auth(func(w http.ResponseWriter, r *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]string{"requestId": r.PathValue("requestId"), "state": "unconfirmed"})
	}))
}

func (s *Server) handleV6SystemUpdatesGet(w http.ResponseWriter, _ *http.Request) {
	version := s.installedVersion()
	w.Header().Set("Cache-Control", "no-store")
	component := map[string]any{
		"id": "automedia", "name": "AutoMedia", "currentVersion": version,
		"method": "nas", "source": "docker.io/loochenx/automedia:v7", "canUpdate": false,
	}
	view := map[string]any{
		"updateMode": "nas", "connected": true, "available": true,
		"currentVersion": version, "suiteVersion": version, "components": []any{component},
	}
	if s.hot != nil {
		view["nativeImageVersion"] = s.hot.BaseVersion
		if s.hot.Failed() {
			view["reason"] = "新进程未通过启动检查，已回到原版本。"
		}
		if s.hot.Switching() {
			view["reason"] = "正在等待在途任务结束并切换进程。"
		}
	}
	if checked := s.nas.last.Load(); checked != nil {
		state := nasVersionState(version, checked.tag)
		view["nasVersionState"] = state
		view["checkedAt"] = checked.at.Format(time.RFC3339)
		view["targetVersion"] = checked.tag
		component["latestVersion"] = checked.tag
		if state == "available" && checked.plan.Token != "" {
			component["method"] = checked.plan.Method
			component["canUpdate"] = true
			view["planToken"] = checked.plan.Token
		}
		component["updateAvailable"] = state == "available"
	}
	WriteJSON(w, http.StatusOK, view)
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
