package api

import (
	"net/http"
	"strings"
)

const nasUpdateReason = "请在飞牛 Docker 中更新 AutoMedia 镜像。"

// v7 ships the web app and Go runtime together. There is no in-process
// update controller, policy scheduler or registry observation on this route.
func (s *Server) registerV6UpdateRoutes() {
	s.mux.HandleFunc("GET /api/v1/system/updates", s.withV6Auth(s.handleV6SystemUpdatesGet))
	for _, pattern := range []string{
		"POST /api/v1/system/updates/check",
		"PUT /api/v1/system/updates/policy",
		"POST /api/v1/system/updates/run",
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
	version := strings.TrimSpace(s.version)
	if len(version) > 0 && version[0] >= '0' && version[0] <= '9' {
		version = "v" + version
	}
	w.Header().Set("Cache-Control", "no-store")
	WriteJSON(w, http.StatusOK, map[string]any{
		"updateMode":     "nas",
		"available":      false,
		"connected":      true,
		"reason":         nasUpdateReason,
		"currentVersion": version,
		"suiteVersion":   version,
		"components": []map[string]any{{
			"id": "automedia", "name": "AutoMedia", "currentVersion": version,
			"method": "nas", "source": "docker.io/loochenx/automedia", "canUpdate": false,
		}},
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
