package api

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"automedia/internal/adapter/tmdb"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

const sessionCookieName = "automedia_session"

type v6Session struct {
	Token     string
	CSRF      string
	Username  string
	ExpiresAt time.Time
}

type v6CompatState struct {
	mu           sync.RWMutex
	sessions     map[string]v6Session
	adminUser    string
	adminPass    string
	authDisabled bool
	startedAt    time.Time
	store        *db.DualStore
}

func newV6CompatState(store *db.DualStore) *v6CompatState {
	user := strings.TrimSpace(os.Getenv("AUTOMEDIA_ADMIN_USERNAME"))
	if user == "" {
		user = "automedia"
	}
	pass := os.Getenv("AUTOMEDIA_ADMIN_PASSWORD")
	if pass == "" {
		pass = "automedia"
	}
	authDisabled := strings.EqualFold(os.Getenv("AUTOMEDIA_AUTH_DISABLED"), "true") ||
		os.Getenv("AUTOMEDIA_AUTH_DISABLED") == "1"

	return &v6CompatState{
		sessions:     make(map[string]v6Session),
		adminUser:    user,
		adminPass:    pass,
		authDisabled: authDisabled,
		startedAt:    time.Now(),
		store:        store,
	}
}

func randomHex(nBytes int) string {
	b := make([]byte, nBytes)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func fileReviewScope(csrf string) string {
	sum := sha256.Sum256(append([]byte("AutoMedia/file-review/scope/v1\x00"), []byte(csrf)...))
	return hex.EncodeToString(sum[:])
}

func (c *v6CompatState) authenticate(r *http.Request) (v6Session, bool) {
	if c.authDisabled {
		csrf := "0000000000000000000000000000000000000000000000000000000000000001"
		return v6Session{Token: "dev", CSRF: csrf, Username: c.adminUser, ExpiresAt: time.Now().Add(24 * time.Hour)}, true
	}
	cookie, err := r.Cookie(sessionCookieName)
	if err != nil || cookie.Value == "" {
		return v6Session{}, false
	}
	c.mu.RLock()
	sess, ok := c.sessions[cookie.Value]
	c.mu.RUnlock()
	if !ok || time.Now().After(sess.ExpiresAt) {
		return v6Session{}, false
	}
	return sess, true
}

func (c *v6CompatState) createSession(username string, remember bool) v6Session {
	ttl := 24 * time.Hour
	if remember {
		ttl = 30 * 24 * time.Hour
	}
	sess := v6Session{
		Token:     randomHex(32),
		CSRF:      randomHex(32),
		Username:  username,
		ExpiresAt: time.Now().Add(ttl),
	}
	c.mu.Lock()
	c.sessions[sess.Token] = sess
	c.mu.Unlock()
	return sess
}

func (c *v6CompatState) revokeSession(token string) {
	c.mu.Lock()
	delete(c.sessions, token)
	c.mu.Unlock()
}

func (s *Server) registerV6CompatRoutes() {
	if s.v6 == nil {
		s.v6 = newV6CompatState(s.store)
	}

	// Health & Readiness probes (identical to v6.8)
	s.mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok"))
	})
	s.mux.HandleFunc("GET /readyz", s.handleV6Readyz)

	// Auth endpoints (public login/session)
	s.mux.HandleFunc("GET /api/v1/auth/session", s.handleV6AuthSession)
	s.mux.HandleFunc("POST /api/v1/auth/login", s.handleV6AuthLogin)
	s.mux.HandleFunc("POST /api/v1/auth/logout", s.withV6Auth(s.handleV6AuthLogout))
	s.mux.HandleFunc("GET /api/v1/auth/account", s.withV6Auth(s.handleV6AuthAccount))

	// System & Dashboard
	s.mux.HandleFunc("GET /api/v1/system/status", s.withV6Auth(s.handleV6SystemStatus))
	s.mux.HandleFunc("GET /api/v1/system/version", s.withV6Auth(s.handleV6SystemVersion))
	s.mux.HandleFunc("GET /api/v1/system/connections", s.withV6Auth(s.handleV6SystemConnections))
	s.mux.HandleFunc("GET /api/v1/logs", s.withV6Auth(s.handleV6Logs))
	s.mux.HandleFunc("GET /api/v1/dashboard", s.withV6Auth(s.handleV6Dashboard))

	// Subscriptions
	s.mux.HandleFunc("GET /api/v1/subscriptions", s.withV6Auth(s.handleV6SubscriptionsList))
	s.mux.HandleFunc("POST /api/v1/subscriptions", s.withV6Auth(s.handleV6SubscriptionCreate))
	s.mux.HandleFunc("POST /api/v1/subscriptions/create-only", s.withV6Auth(s.handleV6SubscriptionCreate))
	s.mux.HandleFunc("GET /api/v1/subscriptions/gaps", s.withV6Auth(s.handleV6SubscriptionGaps))
	s.mux.HandleFunc("POST /api/v1/subscriptions/gaps/refresh", s.withV6Auth(s.handleV6SubscriptionGapsRefresh))
	s.mux.HandleFunc("GET /api/v1/subscriptions/gaps/numbering-audit", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}, "total": 0})
	}))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}", s.withV6Auth(s.handleV6SubscriptionDetail))
	s.mux.HandleFunc("PUT /api/v1/subscriptions/{id}", s.withV6Auth(s.handleV6SubscriptionUpdate))
	s.mux.HandleFunc("DELETE /api/v1/subscriptions/{id}", s.withV6Auth(s.handleV6SubscriptionArchive))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/restore", s.withV6Auth(s.handleV6SubscriptionRestore))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/restart", s.withV6Auth(s.handleV6SubscriptionRestart))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/history", s.withV6Auth(s.handleV6SubscriptionHistory))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/tmdb-siblings", s.withV6Auth(s.handleV6SubscriptionSiblings))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/tmdb-siblings", s.withV6Auth(s.handleV6SubscriptionSiblingAdd))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/tmdb-siblings/{siblingId}", s.withV6Auth(s.handleV6SubscriptionSiblingState))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/tmdb-siblings/{siblingId}/map", s.withV6Auth(s.handleV6SubscriptionSiblingMap))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/season-aliases", s.withV6Auth(s.handleV6SeasonAliasesList))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/season-aliases/probe", s.withV6Auth(s.handleV6SeasonAliasesProbe))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/season-aliases/group", s.withV6Auth(s.handleV6SeasonAliasesGroup))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/episode-mapping/{sourceTmdbId}/reject", s.withV6Auth(s.handleV6EpisodeMappingReject))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/reconcile", s.withV6Auth(s.handleV6SubscriptionReconcile))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/prewarm", s.withV6Auth(s.handleV6SubscriptionPrewarm))

	// Episode Identities & Source Numbering Review
	s.mux.HandleFunc("GET /api/v1/episode-identities/{tmdbId}", s.withV6Auth(s.handleV6EpisodeIdentityView))
	s.mux.HandleFunc("GET /api/v1/episode-identities/{tmdbId}/episodes", s.withV6Auth(s.handleV6EpisodeIdentityEpisodes))
	s.mux.HandleFunc("POST /api/v1/episode-identities/{tmdbId}/sync", s.withV6Auth(s.handleV6EpisodeIdentitySync))
	s.mux.HandleFunc("PUT /api/v1/episode-identities/associations/{associationId}", s.withV6Auth(s.handleV6EpisodeIdentityAssociate))
	s.mux.HandleFunc("PUT /api/v1/episode-identities/associations/{associationId}/withdraw", s.withV6Auth(s.handleV6EpisodeIdentityWithdraw))
	s.mux.HandleFunc("GET /api/v1/episode-identities/{tmdbId}/source-numbering-review", s.withV6Auth(s.handleV6SourceNumberingPreview))
	s.mux.HandleFunc("DELETE /api/v1/episode-identities/{tmdbId}/source-numbering-review/{reviewId}", s.withV6Auth(s.handleV6SourceNumberingRevoke))

	// Discovery (Live TMDB Search & Details)
	s.mux.HandleFunc("GET /api/v1/discovery/search", s.withV6Auth(s.handleV6DiscoverySearch))
	s.mux.HandleFunc("GET /api/v1/discovery/tv/{tmdbId}/seasons/{season}/subscription-preview", s.withV6Auth(s.handleV6SubscriptionPreview))
	s.mux.HandleFunc("GET /api/v1/discovery/{mediaType}/{tmdbId}", s.withV6Auth(s.handleV6DiscoveryDetail))

	// Library, Assets, Temp Import & Upgrades
	s.mux.HandleFunc("GET /api/v1/library", s.withV6Auth(s.handleV6LibraryList))
	s.mux.HandleFunc("POST /api/v1/library/scan", s.withV6Auth(s.handleV6LibraryScan))
	s.mux.HandleFunc("GET /api/v1/library/options", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/library/{id}", s.withV6Auth(s.handleV6LibraryDetail))
	s.mux.HandleFunc("GET /api/v1/assets/overview", s.withV6Auth(s.handleV6AssetsOverview))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{id}/scans", s.withV6Auth(s.handleV6AssetRootScans))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{id}/assets", s.withV6Auth(s.handleV6AssetRootAssets))
	s.mux.HandleFunc("GET /api/v1/assets/scans/{id}/issues", s.withV6Auth(s.handleV6AssetScanIssues))
	s.mux.HandleFunc("GET /api/v1/assets/{id}/versions", s.withV6Auth(s.handleV6AssetVersions))
	s.mux.HandleFunc("POST /api/v1/assets/roots/{id}/scan", s.withV6Auth(s.handleV6LibraryScan))
	s.mux.HandleFunc("PUT /api/v1/assets/roots/{id}/schedule", s.withV6Auth(s.handleV6AssetRootSchedule))
	s.mux.HandleFunc("GET /api/v1/temp-import/runs/latest", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{})
	}))
	s.mux.HandleFunc("GET /api/v1/upgrade-capabilities", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{})
	}))
	s.mux.HandleFunc("GET /api/v1/upgrade-assets", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/upgrade-rules", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/page", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}, "nextCursor": nil})
	}))

	// Jobs & Reviews Inbox
	s.mux.HandleFunc("GET /api/v1/jobs/summary", s.withV6Auth(s.handleV6JobsSummary))
	s.mux.HandleFunc("POST /api/v1/jobs/clear-completed", s.withV6Auth(s.handleV6JobsClearCompleted))
	s.mux.HandleFunc("GET /api/v1/jobs", s.withV6Auth(s.handleV6JobsList))
	s.mux.HandleFunc("GET /api/v1/jobs/{id}", s.withV6Auth(s.handleV6JobDetail))
	s.mux.HandleFunc("GET /api/v1/reviews/inbox", s.withV6Auth(s.handleV6ReviewsInbox))

	// Drives, Telegram, Resources, Operations, Updates, Notifications & Settings
	s.mux.HandleFunc("GET /api/v1/drives", s.withV6Auth(s.handleV6DrivesList))
	s.mux.HandleFunc("GET /api/v1/drives/115/risk-status", s.withV6Auth(s.handleV6DrivesRiskStatus))
	s.mux.HandleFunc("GET /api/v1/telegram/stats", s.withV6Auth(s.handleV6TelegramStats))
	s.mux.HandleFunc("GET /api/v1/telegram/account", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"configured": false, "loggedIn": false})
	}))
	s.mux.HandleFunc("GET /api/v1/telegram/channels", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/telegram/index/status", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"running": false, "indexedCount": 0})
	}))
	s.mux.HandleFunc("GET /api/v1/resources", s.withV6Auth(s.handleV6ResourcesList))
	s.mux.HandleFunc("GET /api/v1/resources/stats", s.withV6Auth(s.handleV6ResourcesStats))
	s.mux.HandleFunc("GET /api/v1/resources/media-options", s.withV6Auth(s.handleV6ResourceMediaOptions))
	s.mux.HandleFunc("POST /api/v1/resources/check", s.withV6Auth(s.handleV6ResourcesCheck))
	s.mux.HandleFunc("POST /api/v1/resources/recheck-permanent", s.withV6Auth(s.handleV6ResourcesCheck))
	s.mux.HandleFunc("GET /api/v1/resources/{id}", s.withV6Auth(s.handleV6ResourceDetail))
	s.mux.HandleFunc("GET /api/v1/resources/{id}/episode-resolution", s.withV6Auth(s.handleV6ResourceEpisodeResolution))
	s.mux.HandleFunc("GET /api/v1/storage/resources", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}, "nextCursor": nil, "total": 0})
	}))
	s.mux.HandleFunc("GET /api/v1/recycle-entries", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}, "nextCursor": nil, "total": 0})
	}))
	s.mux.HandleFunc("GET /api/v1/transfers", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}, "nextCursor": nil})
	}))
	s.mux.HandleFunc("GET /api/v1/external-sources", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/player-subscriptions", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, []any{})
	}))
	s.mux.HandleFunc("GET /api/v1/operations", s.withV6Auth(s.handleV6OperationsList))
	s.mux.HandleFunc("POST /api/v1/operations/{id}/run", s.withV6Auth(s.handleV6OperationRun))
	s.mux.HandleFunc("PUT /api/v1/operations/{id}/schedule", s.withV6Auth(s.handleV6OperationSchedule))
	s.mux.HandleFunc("GET /api/v1/system/strm/orphans", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{"items": []any{}})
	}))
	s.mux.HandleFunc("GET /api/v1/system/updates", s.withV6Auth(func(w http.ResponseWriter, _ *http.Request) {
		WriteJSON(w, http.StatusOK, map[string]any{
			"currentVersion":  s.version,
			"latestVersion":   s.version,
			"updateAvailable": false,
			"checkedAt":       time.Now().UTC().Format(time.RFC3339),
		})
	}))
	s.mux.HandleFunc("GET /api/v1/notifications", s.withV6Auth(s.handleV6Notifications))
	s.mux.HandleFunc("POST /api/v1/notifications/read", s.withV6Auth(s.handleV6NotificationsAck))
	s.mux.HandleFunc("POST /api/v1/notifications/clear", s.withV6Auth(s.handleV6NotificationsAck))
	s.mux.HandleFunc("GET /api/v1/settings", s.withV6Auth(s.handleV6SettingsGet))
	s.mux.HandleFunc("POST /api/v1/settings/test/pansou", s.withV6Auth(s.handleV6TestPansou))
	s.mux.HandleFunc("POST /api/v1/settings/test/tmdb", s.withV6Auth(s.handleV6TestTMDB))
}

func (s *Server) withV6Auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sess, ok := s.v6.authenticate(r)
		if !ok {
			WriteJSON(w, http.StatusUnauthorized, map[string]string{"detail": "请先登录"})
			return
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead && r.Method != http.MethodOptions && !s.v6.authDisabled {
			got := r.Header.Get("X-CSRF-Token")
			if subtle.ConstantTimeCompare([]byte(got), []byte(sess.CSRF)) != 1 {
				WriteJSON(w, http.StatusForbidden, map[string]string{"detail": "CSRF 校验失败"})
				return
			}
		}
		next(w, r)
	}
}

func (s *Server) v6Components() map[string]any {
	dbReady := false
	var dbErr any = nil
	if s.store != nil && s.store.Core != nil {
		if err := s.store.Core.ReadDB().QueryRow("SELECT 1").Err(); err == nil {
			dbReady = true
		} else {
			dbErr = err.Error()
		}
	}
	return map[string]any{
		"database": map[string]any{"ready": dbReady, "lastError": dbErr},
		"pipeline": map[string]any{"ready": !s.lifecycle.IsDraining(), "disabled": false, "lastError": nil},
		"jobWorker": map[string]any{
			"ready":    !s.lifecycle.IsDraining(),
			"disabled": false,
			"lanes": map[string]any{
				"express":    map[string]any{"ready": true, "slots": 2, "runningSlots": 2, "lastError": nil},
				"unattended": map[string]any{"ready": true, "slots": 2, "runningSlots": 2, "lastError": nil},
			},
		},
		"scheduler":     map[string]any{"ready": !s.lifecycle.IsDraining(), "disabled": false, "lastError": nil},
		"redirect":      map[string]any{"ready": true, "lastError": nil},
		"agentPlayback": map[string]any{"ready": true, "enabled": false, "lastError": nil},
		"telegram":      map[string]any{"ready": true, "optional": true, "configured": false, "lastError": nil},
	}
}

func (s *Server) handleV6Readyz(w http.ResponseWriter, _ *http.Request) {
	comps := s.v6Components()
	ready := !s.lifecycle.IsDraining()
	if dbMap, ok := comps["database"].(map[string]any); ok {
		if rdy, ok := dbMap["ready"].(bool); ok && !rdy {
			ready = false
		}
	}
	code := http.StatusOK
	if !ready {
		code = http.StatusServiceUnavailable
	}
	WriteJSON(w, code, map[string]any{
		"ready":       ready,
		"components":  comps,
		"codeBackend": "go-v7",
		"codeProcess": s.version,
	})
}

func (s *Server) handleV6AuthSession(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	sess, ok := s.v6.authenticate(r)
	if !ok {
		WriteJSON(w, http.StatusOK, map[string]any{
			"authenticated":   false,
			"csrfToken":       nil,
			"fileReviewScope": nil,
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"authenticated":   true,
		"csrfToken":       sess.CSRF,
		"fileReviewScope": fileReviewScope(sess.CSRF),
	})
}

func (s *Server) handleV6AuthLogin(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
		Remember bool   `json:"remember"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "登录信息格式不正确"})
		return
	}
	userOK := subtle.ConstantTimeCompare([]byte(strings.TrimSpace(req.Username)), []byte(s.v6.adminUser)) == 1
	passOK := subtle.ConstantTimeCompare([]byte(req.Password), []byte(s.v6.adminPass)) == 1
	if !userOK || !passOK {
		WriteJSON(w, http.StatusUnauthorized, map[string]string{"detail": "用户名或密码错误"})
		return
	}
	sess := s.v6.createSession(s.v6.adminUser, req.Remember)
	maxAge := 86400
	if req.Remember {
		maxAge = 30 * 86400
	}
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    sess.Token,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		MaxAge:   maxAge,
	})
	WriteJSON(w, http.StatusOK, map[string]any{
		"authenticated":   true,
		"csrfToken":       sess.CSRF,
		"fileReviewScope": fileReviewScope(sess.CSRF),
	})
}

func (s *Server) handleV6AuthLogout(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if cookie, err := r.Cookie(sessionCookieName); err == nil {
		s.v6.revokeSession(cookie.Value)
	}
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    "",
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		MaxAge:   -1,
	})
	WriteJSON(w, http.StatusOK, map[string]any{"authenticated": false})
}

func (s *Server) handleV6AuthAccount(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]string{"username": s.v6.adminUser})
}

func (s *Server) handleV6SystemStatus(w http.ResponseWriter, _ *http.Request) {
	comps := s.v6Components()
	status := "ok"
	if s.lifecycle.IsDraining() {
		status = "degraded"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":        status,
		"uptimeSeconds": int(time.Since(s.v6.startedAt).Seconds()),
		"components":    comps,
	})
}

func (s *Server) handleV6SystemVersion(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]string{
		"version":      s.version,
		"architecture": "Go + Dual SQLite WAL",
	})
}

func (s *Server) loadCloudDrives() []map[string]any {
	out := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRow(
		`SELECT value_json FROM app_config WHERE section = 'cloud_drive' AND key = 'v6_imported'`,
	).Scan(&raw)
	if err != nil || raw == "" {
		return out
	}
	var drives []struct {
		ID        string `json:"id"`
		Name      string `json:"name"`
		Kind      string `json:"kind"`
		IsDefault bool   `json:"isDefault"`
	}
	if json.Unmarshal([]byte(raw), &drives) != nil {
		return out
	}
	circuitOpen := s.panCoord != nil && s.panCoord.State().Open
	for _, d := range drives {
		circuitState := "closed"
		if circuitOpen {
			circuitState = "open"
		}
		out = append(out, map[string]any{
			"id":                   d.ID,
			"name":                 d.Name,
			"kind":                 d.Kind,
			"isDefault":            d.IsDefault,
			"configured":           true,
			"credentialConfigured": true,
			"credentialValid":      true,
			"circuitState":         circuitState,
			"configs":              []any{},
		})
	}
	return out
}

func (s *Server) handleV6DrivesList(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, s.loadCloudDrives())
}

func (s *Server) handleV6DrivesRiskStatus(w http.ResponseWriter, _ *http.Request) {
	items := make([]map[string]any, 0)
	if s.panCoord != nil && s.panCoord.State().Open {
		st := s.panCoord.State()
		items = append(items, map[string]any{
			"driveId":      "default",
			"name":         "115",
			"circuitState": "open",
			"reason":       st.Reason,
		})
	}
	WriteJSON(w, http.StatusOK, items)
}

func (s *Server) handleV6ReviewsInbox(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      []any{},
		"nextCursor": nil,
		"counts": map[string]int{
			"all":      0,
			"episode":  0,
			"transfer": 0,
			"conflict": 0,
		},
	})
}

func (s *Server) handleV6TelegramStats(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"configured":   false,
		"loggedIn":     false,
		"channelCount": 0,
		"messageCount": 0,
		"lastSyncAt":   nil,
	})
}

func (s *Server) handleV6AssetsOverview(w http.ResponseWriter, r *http.Request) {
	var present int
	schedEnabled := false
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&present)
		var raw string
		if s.store.Core.ReadDB().QueryRowContext(r.Context(),
			`SELECT value_json FROM app_config WHERE section = 'inventory_schedule' AND key = 'root_default'`,
		).Scan(&raw) == nil && raw != "" {
			var cfg struct {
				Enabled bool `json:"enabled"`
			}
			if json.Unmarshal([]byte(raw), &cfg) == nil {
				schedEnabled = cfg.Enabled
			}
		}
	}
	now := time.Now().UTC().Format(time.RFC3339)
	WriteJSON(w, http.StatusOK, map[string]any{
		"configuredPath":  "/Media",
		"inventorySource": "filesystem",
		"activeJobs":      []any{},
		"recentJobs":      []any{},
		"roots": []map[string]any{
			{
				"id":               "root_default",
				"path":             "/Media",
				"health":           "healthy",
				"inventoryState":   "current",
				"isFresh":          true,
				"lastCompleteAt":   now,
				"publishedScanId":  "scan_v7_shadow",
				"issueCount":       0,
				"quarantinedCount": 0,
				"counts": map[string]int{
					"present":          present,
					"missingCandidate": 0,
					"missingConfirmed": 0,
				},
				"localChanges": map[string]any{
					"pendingCount":    0,
					"recentConflicts": []any{},
				},
				"latestScan": map[string]any{
					"id":        "scan_v7_shadow",
					"status":    "completed",
					"startedAt": now,
				},
				"schedule": map[string]any{
					"enabled":         schedEnabled,
					"intervalSeconds": 900,
					"nextScanAt":      nextRunPreview("*/15 * * * *", schedEnabled),
				},
			},
		},
	})
}

func (s *Server) handleV6AssetRootScans(w http.ResponseWriter, _ *http.Request) {
	now := time.Now().UTC().Format(time.RFC3339)
	WriteJSON(w, http.StatusOK, []map[string]any{
		{
			"id":        "scan_v7_shadow",
			"status":    "completed",
			"startedAt": now,
		},
	})
}

func (s *Server) handleV6AssetScanIssues(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"total": 0,
		"items": []any{},
	})
}

func (s *Server) handleV6AssetRootAssets(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	var total int
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"total": 0, "items": items})
		return
	}
	limit := 50
	offset := 0
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&total)
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT a.id, a.remote_path, w.media_type, w.primary_tmdb_id,
		       COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0), a.updated_at
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		WHERE a.status = 'active'
		ORDER BY a.updated_at DESC, a.id ASC
		LIMIT ? OFFSET ?
	`, limit, offset)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, filePath, mediaType, updatedAt string
			var tmdbID, sn, en int
			if rows.Scan(&id, &filePath, &mediaType, &tmdbID, &sn, &en, &updatedAt) == nil {
				identity := map[string]any{
					"kind":   mediaType,
					"tmdbId": tmdbID,
				}
				if mediaType == "tv" {
					identity["season"] = sn
					identity["episode"] = en
				}
				items = append(items, map[string]any{
					"id":    id,
					"state": "present",
					"observation": map[string]any{
						"path":     filePath,
						"status":   "verified",
						"identity": identity,
					},
					"provenance": []map[string]any{
						{
							"kind":       "local_scan",
							"recordId":   id,
							"observedAt": updatedAt,
						},
					},
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"total": total,
		"items": items,
	})
}

func (s *Server) handleV6AssetVersions(w http.ResponseWriter, r *http.Request) {
	assetID := r.PathValue("id")
	out := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, out)
		return
	}
	var id, filePath, mediaType, createdAt string
	var tmdbID, sn, en int
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT a.id, a.remote_path, w.media_type, w.primary_tmdb_id,
		       COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0), a.created_at
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		WHERE a.id = ?
	`, assetID).Scan(&id, &filePath, &mediaType, &tmdbID, &sn, &en, &createdAt)
	if err == nil {
		identity := map[string]any{"kind": mediaType, "tmdbId": tmdbID}
		if mediaType == "tv" {
			identity["season"] = sn
			identity["episode"] = en
		}
		out = append(out, map[string]any{
			"id":        id,
			"createdAt": createdAt,
			"observation": map[string]any{
				"path":     filePath,
				"status":   "verified",
				"sha256":   id,
				"identity": identity,
			},
			"provenance": []map[string]any{
				{
					"kind":       "local_scan",
					"recordId":   id,
					"observedAt": createdAt,
				},
			},
		})
	}
	WriteJSON(w, http.StatusOK, out)
}

func (s *Server) handleV6SubscriptionGaps(w http.ResponseWriter, r *http.Request) {
	counts := map[string]int{
		"all":         0,
		"review":      0,
		"processing":  0,
		"waiting":     0,
		"unavailable": 0,
		"watched":     0,
	}
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"items":            items,
			"total":            0,
			"inventoryBlocked": 0,
			"searchable":       0,
			"scope":            nil,
			"counts":           counts,
			"outcomes":         []any{},
		})
		return
	}

	filter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("filter")))
	if filter == "" {
		filter = "all"
	}
	subFilter := strings.TrimSpace(r.URL.Query().Get("subscriptionId"))
	seasonFilterStr := strings.TrimSpace(r.URL.Query().Get("season"))
	episodeFilterStr := strings.TrimSpace(r.URL.Query().Get("episode"))
	var seasonFilter, episodeFilter int
	hasSeasonFilter := false
	hasEpisodeFilter := false
	if seasonFilterStr != "" {
		if v, err := strconv.Atoi(seasonFilterStr); err == nil {
			seasonFilter = v
			hasSeasonFilter = true
		}
	}
	if episodeFilterStr != "" {
		if v, err := strconv.Atoi(episodeFilterStr); err == nil {
			episodeFilter = v
			hasEpisodeFilter = true
		}
	}

	type searchSummary struct {
		Total     int
		Matched   int
		CheckedAt string
	}
	workSearches := make(map[string]searchSummary)
	if s.store.Runtime != nil {
		sRows, sErr := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT work_id, COUNT(*), COALESCE(SUM(matched), 0), MAX(updated_at)
			FROM discovered_resource
			GROUP BY work_id
		`)
		if sErr == nil {
			defer sRows.Close()
			for sRows.Next() {
				var wid, ts string
				var tot, mat int
				if sRows.Scan(&wid, &tot, &mat, &ts) == nil {
					workSearches[wid] = searchSummary{Total: tot, Matched: mat, CheckedAt: ts}
				}
			}
		}
	}

	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT s.id, s.work_id, w.title, e.id, e.season_number, e.episode_number, COALESCE(e.air_date, ''), s.created_at
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		JOIN media_episode e ON e.work_id = s.work_id
		WHERE s.status = 'active'
		  AND (s.season_number IS NULL OR s.season_number = e.season_number)
		  AND NOT EXISTS (
		      SELECT 1 FROM media_asset a
		      WHERE a.episode_id = e.id AND a.status = 'active'
		  )
		ORDER BY w.title ASC, e.season_number ASC, e.episode_number ASC
		LIMIT 500
	`)
	searchable := 0
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var subID, workID, title, epID, airDate, createdAt string
			var sn, en int
			if rows.Scan(&subID, &workID, &title, &epID, &sn, &en, &airDate, &createdAt) != nil {
				continue
			}
			if subFilter != "" && subID != subFilter {
				continue
			}
			if hasSeasonFilter && sn != seasonFilter {
				continue
			}
			if hasEpisodeFilter && en != episodeFilter {
				continue
			}
			group := "waiting"
			reason := "待盘搜检索并补齐"
			searches := make([]map[string]any, 0)
			if ss, ok := workSearches[workID]; ok && ss.Total > 0 {
				statusLabel := "缓存有效"
				if ss.Matched == 0 {
					group = "unavailable"
					reason = "盘搜已检索，暂未识别到匹配本集的资源"
					statusLabel = "无匹配"
				} else {
					reason = fmt.Sprintf("盘搜已命中 %d 条资源（影子只读模式待转存）", ss.Matched)
				}
				searches = append(searches, map[string]any{
					"source":    "PanSou",
					"scope":     "盘搜预热",
					"query":     title,
					"status":    statusLabel,
					"hits":      ss.Total,
					"checkedAt": ss.CheckedAt,
				})
			}
			counts["all"]++
			counts[group]++
			searchable++
			if filter != "all" && filter != group {
				continue
			}
			items = append(items, map[string]any{
				"subscriptionId":   subID,
				"title":            title,
				"season":           sn,
				"episode":          en,
				"taskId":           epID,
				"group":            group,
				"reason":           reason,
				"canSearch":        true,
				"requiresDecision": false,
				"firstSeenAt":      createdAt,
				"nextSearchAt":     nil,
				"airDate":          airDate,
				"searches":         searches,
			})
		}
	}

	var scope any
	if subFilter != "" {
		var snVal, enVal any
		if hasSeasonFilter {
			snVal = seasonFilter
		}
		if hasEpisodeFilter {
			enVal = episodeFilter
		}
		scope = map[string]any{
			"subscriptionId": subFilter,
			"season":         snVal,
			"episode":        enVal,
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":            items,
		"total":            len(items),
		"inventoryBlocked": 0,
		"searchable":       searchable,
		"scope":            scope,
		"counts":           counts,
		"outcomes":         []any{},
	})
}

func (s *Server) handleV6SubscriptionGapsRefresh(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	var req struct {
		SubscriptionID string   `json:"subscriptionId"`
		TaskIDs        []string `json:"taskIds"`
		Deep           bool     `json:"deep"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	subIDs := make([]string, 0)
	if strings.TrimSpace(req.SubscriptionID) != "" {
		subIDs = append(subIDs, strings.TrimSpace(req.SubscriptionID))
	} else if s.store != nil && s.store.Core != nil {
		rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `SELECT id FROM subscription WHERE status = 'active' LIMIT 10`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var id string
				if rows.Scan(&id) == nil && id != "" {
					subIDs = append(subIDs, id)
				}
			}
		}
	}
	var lastJobID string
	accepted := 0
	for _, sid := range subIDs {
		if jid, err := s.orch.EnqueueReconcile(r.Context(), sid, jobcenter.LaneExpress, "prewarm"); err == nil {
			lastJobID = jid
			accepted++
		}
	}
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":         lastJobID,
		"acceptedCount": accepted,
	})
}

func (s *Server) handleV6SystemConnections(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"pan115": s.loadCloudDrives(),
	})
}

func (s *Server) handleV6Dashboard(w http.ResponseWriter, r *http.Request) {
	var subsCount, worksCount, activeTasks, completedTasks, failedTasks int
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM subscription WHERE status != 'archived'`).Scan(&subsCount)
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM media_work`).Scan(&worksCount)
	}
	if s.store != nil && s.store.Runtime != nil {
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status IN ('queued','running','waiting_resource','waiting_user')`).Scan(&activeTasks)
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status = 'succeeded'`).Scan(&completedTasks)
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status = 'failed'`).Scan(&failedTasks)
	}

	pansouConn := map[string]any{
		"configured":    false,
		"healthy":       false,
		"ready":         false,
		"authEnabled":   false,
		"pluginCount":   0,
		"channelCount":  0,
		"lastCheckedAt": nil,
		"errorCode":     nil,
	}
	if s.psClient != nil && s.psClient.BaseURL() != "" {
		pansouConn["configured"] = true
		pansouConn["lastCheckedAt"] = time.Now().UTC().Format(time.RFC3339)
		probeCtx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		info, err := s.psClient.HealthDetails(probeCtx)
		cancel()
		if err == nil {
			pansouConn["healthy"] = true
			pansouConn["ready"] = true
			pansouConn["authEnabled"] = info.AuthEnabled
			pansouConn["pluginCount"] = info.PluginCount
			pansouConn["channelCount"] = info.ChannelCount
		} else {
			pansouConn["errorCode"] = "unreachable"
		}
	}
	tmdbConfigured := s.tmdbClient != nil || os.Getenv("AUTOMEDIA_TMDB_API_KEY") != ""

	drives := s.loadCloudDrives()
	WriteJSON(w, http.StatusOK, map[string]any{
		"connections": map[string]any{
			"inventory": map[string]any{"configured": true, "ready": true, "status": "ok"},
			"pan115":    drives,
			"pansou":    pansouConn,
			"tmdb":      map[string]any{"configured": tmdbConfigured, "ready": tmdbConfigured},
			"telegram":  map[string]any{"configured": false, "ready": false},
		},
		"stats": map[string]any{
			"subscriptions":      subsCount,
			"libraryItems":       worksCount,
			"activeTasks":        activeTasks,
			"completedTasks":     completedTasks,
			"failedTasks":        failedTasks,
			"importedRecently":   0,
			"importedPreviously": 0,
		},
		"nextRun":        nil,
		"recentImported": []any{},
		"recentFailed":   []any{},
		"resources":      s.loadResourceStatsSummary(r.Context()),
	})
}

func formatPosterURL(posterPath string) any {
	p := strings.TrimSpace(posterPath)
	if p == "" {
		return nil
	}
	if strings.HasPrefix(p, "/") {
		return "https" + "://image.tmdb.org/t/p/w342" + p
	}
	return p
}

func (s *Server) handleV6SubscriptionsList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, items)
		return
	}
	includeArchived := strings.EqualFold(r.URL.Query().Get("includeArchived"), "true")
	archivedOnly := strings.EqualFold(r.URL.Query().Get("archivedOnly"), "true")

	where := "WHERE s.status != 'archived'"
	if archivedOnly {
		where = "WHERE s.status = 'archived'"
	} else if includeArchived {
		where = ""
	}

	query := fmt.Sprintf(`
		SELECT s.id, w.title, w.original_title, w.primary_tmdb_id, s.season_number,
		       w.media_type, s.status, w.poster_path, COALESCE(s.quality_policy_json, '{}'),
		       COALESCE(s.source_pref_json, '{}'), s.created_at, s.updated_at
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		%s
		ORDER BY s.created_at DESC
	`, where)

	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), query)
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	defer rows.Close()

	for rows.Next() {
		var id, title, origTitle, mediaType, status, posterPath, qualityJSON, sourceJSON, createdAt, updatedAt string
		var tmdbID int
		var season sql.NullInt64
		if err := rows.Scan(&id, &title, &origTitle, &tmdbID, &season, &mediaType, &status, &posterPath, &qualityJSON, &sourceJSON, &createdAt, &updatedAt); err != nil {
			continue
		}
		var seasonVal any
		if season.Valid {
			seasonVal = season.Int64
		}
		startEp, prefSrc, res, qual := parseSubPrefs(qualityJSON, sourceJSON)
		items = append(items, map[string]any{
			"id":              id,
			"title":           title,
			"originalTitle":   origTitle,
			"tmdbId":          tmdbID,
			"season":          seasonVal,
			"startEpisode":    startEp,
			"preferredSource": prefSrc,
			"resolution":      res,
			"quality":         qual,
			"kind":            mediaType,
			"enabled":         status == "active",
			"status":          status,
			"archivedAt":      archivedAtValue(status, updatedAt),
			"posterURL":       formatPosterURL(posterPath),
			"taskCount":       0,
			"activeTaskCount": 0,
			"missingCount":    0,
			"createdAt":       createdAt,
			"updatedAt":       updatedAt,
		})
	}
	WriteJSON(w, http.StatusOK, items)
}

func (s *Server) handleV6SubscriptionDetail(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var id, workID, title, origTitle, mediaType, status, posterPath, qualityJSON, sourceJSON, createdAt, updatedAt string
	var tmdbID int
	var season sql.NullInt64
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT s.id, s.work_id, w.title, w.original_title, w.primary_tmdb_id, s.season_number,
		       w.media_type, s.status, w.poster_path, COALESCE(s.quality_policy_json, '{}'),
		       COALESCE(s.source_pref_json, '{}'), s.created_at, s.updated_at
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ?
	`, subID).Scan(&id, &workID, &title, &origTitle, &tmdbID, &season, &mediaType, &status, &posterPath, &qualityJSON, &sourceJSON, &createdAt, &updatedAt)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var seasonVal any
	if season.Valid {
		seasonVal = season.Int64
	}
	startEp, prefSrc, res, qual := parseSubPrefs(qualityJSON, sourceJSON)

	episodes := make([]map[string]any, 0)
	presentCount := 0
	missingCount := 0
	expectedCount := 0
	epRows, qErr := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT e.season_number, e.episode_number, COALESCE(e.title, ''), COALESCE(e.air_date, ''),
		       EXISTS(SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active') AS present
		FROM media_episode e
		WHERE e.work_id = ?
		ORDER BY e.season_number ASC, e.episode_number ASC
	`, workID)
	if qErr == nil {
		defer epRows.Close()
		for epRows.Next() {
			var sn, en, present int
			var epTitle, airDate string
			if epRows.Scan(&sn, &en, &epTitle, &airDate, &present) != nil {
				continue
			}
			if season.Valid && int64(sn) != season.Int64 {
				continue
			}
			epStatus := "missing"
			invState := "missing"
			if present == 1 {
				epStatus = "completed"
				invState = "present"
				if en >= startEp {
					presentCount++
				}
			} else if en >= startEp {
				missingCount++
			}
			if en >= startEp {
				expectedCount++
			}
			episodes = append(episodes, map[string]any{
				"season":         sn,
				"episode":        en,
				"title":          epTitle,
				"airDate":        airDate,
				"aired":          true,
				"airState":       "due",
				"inventoryState": invState,
				"status":         epStatus,
				"taskId":         nil,
			})
		}
	}

	prewarmStatus := "untracked"
	var prewarmLastAt any
	var refreshResult any
	prewarmCount := 0
	if s.store.Runtime != nil {
		var maxAt sql.NullString
		if s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
			`SELECT COUNT(*), MAX(updated_at) FROM discovered_resource WHERE work_id = ?`, workID,
		).Scan(&prewarmCount, &maxAt) == nil && prewarmCount > 0 {
			prewarmStatus = "ready"
			refreshResult = "cached"
			if maxAt.Valid {
				prewarmLastAt = maxAt.String
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"id":              id,
		"workId":          workID,
		"title":           title,
		"originalTitle":   origTitle,
		"tmdbId":          tmdbID,
		"season":          seasonVal,
		"startEpisode":    startEp,
		"preferredSource": prefSrc,
		"resolution":      res,
		"quality":         qual,
		"kind":            mediaType,
		"enabled":         status == "active",
		"status":          status,
		"archivedAt":      archivedAtValue(status, updatedAt),
		"inventoryState":  "current",
		"posterURL":       formatPosterURL(posterPath),
		"episodes":        episodes,
		"tasks":           []any{},
		"presentCount":    presentCount,
		"expectedCount":   expectedCount,
		"taskCount":       len(episodes),
		"activeTaskCount": 0,
		"missingCount":    missingCount,
		"resourceRefresh": map[string]any{
			"lastResult":     refreshResult,
			"nextEligibleAt": nil,
		},
		"prewarm": map[string]any{
			"status":          prewarmStatus,
			"lastCompletedAt": prewarmLastAt,
			"resultCount":     prewarmCount,
		},
		"createdAt": createdAt,
		"updatedAt": updatedAt,
	})
}

func (s *Server) handleV6SubscriptionCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Title         string `json:"title"`
		OriginalTitle string `json:"originalTitle"`
		TMDBID        int    `json:"tmdbId"`
		Season        *int   `json:"season"`
		Kind          string `json:"kind"`
		PosterPath    string `json:"posterPath"`
		Resolution    string `json:"resolution"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.Title) == "" || req.TMDBID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "订阅参数无效"})
		return
	}
	mediaType := "tv"
	if strings.EqualFold(req.Kind, "movie") {
		mediaType = "movie"
	}
	workID := fmt.Sprintf("%s:%d", mediaType, req.TMDBID)
	subID := "sub_" + randomHex(8)
	now := time.Now().UTC().Format(time.RFC3339)
	policyBytes, _ := json.Marshal(map[string]any{"resolution": req.Resolution})

	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx,
			`INSERT OR IGNORE INTO media_work (id, media_type, primary_tmdb_id, title, original_title, poster_path, updated_at)
			 VALUES (?, ?, ?, ?, ?, ?, ?)`,
			workID, mediaType, req.TMDBID, strings.TrimSpace(req.Title), req.OriginalTitle, req.PosterPath, now,
		); err != nil {
			return err
		}
		var seasonVal any
		if req.Season != nil && *req.Season > 0 {
			seasonVal = *req.Season
		}
		_, err := tx.ExecContext(ctx,
			`INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, auto_upgrade, created_at, updated_at)
			 VALUES (?, ?, ?, 'active', ?, 0, ?, ?)`,
			subID, workID, seasonVal, string(policyBytes), now, now,
		)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"id":        subID,
		"title":     strings.TrimSpace(req.Title),
		"tmdbId":    req.TMDBID,
		"season":    req.Season,
		"kind":      mediaType,
		"enabled":   true,
		"status":    "active",
		"restored":  false,
		"jobId":     nil,
		"createdAt": now,
	})
}

func (s *Server) handleV6SubscriptionArchive(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var affected int64
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `UPDATE subscription SET status = 'archived', updated_at = ? WHERE id = ?`, time.Now().UTC().Format(time.RFC3339), subID)
		if err != nil {
			return err
		}
		affected, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if affected == 0 {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]string{"status": "archived"})
}

func (s *Server) handleV6SubscriptionSiblings(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	siblings := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"siblings": siblings})
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT ts.sibling_tmdb_id, ts.title, ts.first_air_date, ts.marker, ts.role
		FROM tmdb_sibling ts
		JOIN subscription s ON s.work_id = ts.owner_work_id
		WHERE s.id = ?
		ORDER BY ts.sibling_tmdb_id ASC
	`, subID)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var sibID int
			var title, firstAir, marker, role string
			if rows.Scan(&sibID, &title, &firstAir, &marker, &role) == nil {
				state := "blocked"
				if role == "date_ref" {
					state = "duplicate"
				} else if role == "promoted_alias" {
					state = "allowed"
				}
				siblings = append(siblings, map[string]any{
					"tmdbId":       sibID,
					"title":        title,
					"firstAirDate": firstAir,
					"marker":       marker,
					"state":        state,
					"source":       "v7",
					"seasons":      []any{},
					"usedForDates": role == "date_ref",
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{"siblings": siblings})
}

func (s *Server) handleV6LibraryList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextCursor": nil, "total": 0})
		return
	}
	q := strings.TrimSpace(r.URL.Query().Get("query"))
	kind := strings.TrimSpace(r.URL.Query().Get("kind"))
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}

	sqlQuery := `
		SELECT w.id, w.media_type, w.primary_tmdb_id, w.title, w.original_title,
		       w.year, w.poster_path, w.updated_at,
		       (SELECT COUNT(DISTINCT a.episode_id) FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active') AS present_count,
		       EXISTS(SELECT 1 FROM subscription s WHERE s.work_id = w.id AND s.status = 'active') AS sub_tracked
		FROM media_work w
		WHERE 1=1`
	args := make([]any, 0)
	if q != "" {
		sqlQuery += ` AND (w.title LIKE ? OR w.original_title LIKE ?)`
		pat := "%" + q + "%"
		args = append(args, pat, pat)
	}
	if kind == "tv" || kind == "movie" {
		sqlQuery += ` AND w.media_type = ?`
		args = append(args, kind)
	}
	sqlQuery += ` ORDER BY present_count DESC, w.updated_at DESC LIMIT ?`
	args = append(args, limit)

	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), sqlQuery, args...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, mediaType, title, origTitle, posterPath, updatedAt string
			var tmdbID, presentCount, subTracked int
			var year sql.NullInt64
			if rows.Scan(&id, &mediaType, &tmdbID, &title, &origTitle, &year, &posterPath, &updatedAt, &presentCount, &subTracked) == nil {
				var prodYear any
				if year.Valid && year.Int64 > 0 {
					prodYear = year.Int64
				}
				status := "in_library"
				if mediaType == "movie" && presentCount > 0 {
					status = "complete"
				} else if mediaType == "tv" && subTracked == 1 && presentCount > 0 {
					status = "current_complete"
				}
				items = append(items, map[string]any{
					"id":                  id,
					"kind":                mediaType,
					"tmdbId":              tmdbID,
					"title":               title,
					"originalTitle":       origTitle,
					"productionYear":      prodYear,
					"posterURL":           formatPosterURL(posterPath),
					"status":              status,
					"presentEpisodeCount": presentCount,
					"subscriptionTracked": subTracked == 1,
					"missingEpisodeCount": 0,
					"updatedAt":           updatedAt,
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nil,
		"total":      len(items),
	})
}

func (s *Server) handleV6LibraryDetail(w http.ResponseWriter, r *http.Request) {
	itemID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体项目不存在"})
		return
	}
	var id, mediaType, title, origTitle, posterPath, updatedAt string
	var tmdbID int
	var year sql.NullInt64
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT id, media_type, primary_tmdb_id, title, original_title, year, poster_path, updated_at FROM media_work WHERE id = ?`,
		itemID,
	).Scan(&id, &mediaType, &tmdbID, &title, &origTitle, &year, &posterPath, &updatedAt)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体项目不存在"})
		return
	}
	var prodYear any
	if year.Valid && year.Int64 > 0 {
		prodYear = year.Int64
	}
	episodes := make([]map[string]any, 0)
	var latestSeason, latestEp any
	epRows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT e.season_number, e.episode_number, e.title, e.air_date
		FROM media_episode e
		WHERE e.work_id = ?
		  AND EXISTS(SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active')
		ORDER BY e.season_number ASC, e.episode_number ASC
	`, id)
	if err == nil {
		defer epRows.Close()
		for epRows.Next() {
			var sn, en int
			var epTitle, airDate string
			if epRows.Scan(&sn, &en, &epTitle, &airDate) == nil {
				if sn > 0 || en > 0 {
					latestSeason = sn
					latestEp = en
				}
				episodes = append(episodes, map[string]any{
					"season":   sn,
					"episode":  en,
					"title":    epTitle,
					"airDate":  airDate,
					"aired":    true,
					"airState": "due",
					"status":   "completed",
					"taskId":   nil,
				})
			}
		}
	}
	var subTracked int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT EXISTS(SELECT 1 FROM subscription WHERE work_id = ? AND status = 'active')`, id,
	).Scan(&subTracked)

	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                        id,
		"kind":                      mediaType,
		"tmdbId":                    tmdbID,
		"title":                     title,
		"originalTitle":             origTitle,
		"productionYear":            prodYear,
		"posterURL":                 formatPosterURL(posterPath),
		"status":                    "in_library",
		"presentEpisodeCount":       len(episodes),
		"expectedEpisodeCount":      len(episodes),
		"expectedEpisodeCountKnown": len(episodes) > 0,
		"missingEpisodeCount":       0,
		"activeTaskCount":           0,
		"subscriptionTracked":       subTracked == 1,
		"latestEpisodeSeason":       latestSeason,
		"latestEpisodeNumber":       latestEp,
		"episodes":                  episodes,
		"prewarm":                   map[string]any{"status": "untracked", "lastCompletedAt": nil, "resultCount": 0},
		"updatedAt":                 updatedAt,
	})
}

func (s *Server) handleV6JobsSummary(w http.ResponseWriter, _ *http.Request) {
	counts := map[string]int{
		"queued":          0,
		"running":         0,
		"waitingUser":     0,
		"waitingResource": 0,
		"waitingRetry":    0,
		"succeeded":       0,
		"failed":          0,
		"cancelled":       0,
		"active":          0,
		"attention":       0,
	}
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().Query(`SELECT status, COUNT(*) FROM job_run GROUP BY status`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var st string
				var cnt int
				if rows.Scan(&st, &cnt) == nil {
					if _, ok := counts[st]; ok {
						counts[st] += cnt
					}
					if st == "queued" || st == "running" {
						counts["active"] += cnt
					}
					if st == "failed" {
						counts["attention"] += cnt
					}
				}
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"counts":            counts,
		"decisionInbox":     true,
		"decisionDeepLinks": true,
	})
}

func formatV6JobRow(id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt string) map[string]any {
	var payload map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &payload)

	module := "system"
	function := kind
	title := kind
	summary := ""
	source := "manual"
	if payload != nil {
		if src, ok := payload["source"].(string); ok && src != "" {
			source = src
		}
	}
	switch kind {
	case "subscription_reconcile":
		module = "subscriptions"
		function = "reconcile"
		label := "订阅对账"
		if source == "prewarm" {
			function = "prewarm"
			label = "资源预热"
		}
		title = label
		if payload != nil {
			if wt, ok := payload["work_title"].(string); ok && wt != "" {
				title = label + " · " + wt
			}
			if present, ok := payload["present_episodes"].(float64); ok {
				planned, _ := payload["planned_orders"].(float64)
				summary = fmt.Sprintf("库中 %d 集，待补 %d 集", int(present), int(planned))
				pansouHits, hasHits := payload["pansou_hits"].(float64)
				if hasHits && (pansouHits > 0 || source == "prewarm") {
					matched, _ := payload["matched_hits"].(float64)
					blocked, _ := payload["blocked_hits"].(float64)
					summary += fmt.Sprintf(" · 盘搜 %d 条（命中 %d，拦截 %d）", int(pansouHits), int(matched), int(blocked))
				}
				if shadow, _ := payload["shadow_mode"].(bool); shadow {
					summary += "（影子只读）"
				}
			}
		}
	case "library_scan":
		module = "library"
		function = "scan"
		title = "媒体库巡检"
		if payload != nil {
			if works, ok := payload["works"].(float64); ok {
				assets, _ := payload["assets"].(float64)
				summary = fmt.Sprintf("%d 部作品 · %d 条活跃资产", int(works), int(assets))
			}
		}
	case "temp_organize_preview":
		module = "system"
		function = "organize"
		title = "整理 115 临时目录（预演）"
		if payload != nil {
			if sText, ok := payload["summary"].(string); ok {
				summary = sText
			}
		}
	case "strm_generate_preview":
		module = "system"
		function = "strm"
		title = "全量生成 STRM（预览）"
		if payload != nil {
			if sText, ok := payload["summary"].(string); ok {
				summary = sText
			}
		}
	}
	var lastErrVal any
	if strings.TrimSpace(lastErr) != "" {
		lastErrVal = lastErr
	}
	return map[string]any{
		"id":        id,
		"module":    module,
		"function":  function,
		"kind":      kind,
		"title":     title,
		"state":     status,
		"lane":      lane,
		"source":    source,
		"summary":   summary,
		"lastError": lastErrVal,
		"createdAt": createdAt,
		"updatedAt": updatedAt,
	}
}

func (s *Server) handleV6SubscriptionReconcile(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	jobID, err := s.orch.EnqueueReconcile(r.Context(), subID, jobcenter.LaneExpress, "manual")
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"status": "queued",
		"lane":   string(jobcenter.LaneExpress),
	})
}

func (s *Server) handleV6SubscriptionPrewarm(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	jobID, err := s.orch.EnqueueReconcile(r.Context(), subID, jobcenter.LaneExpress, "prewarm")
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"status": "queued",
		"lane":   string(jobcenter.LaneExpress),
	})
}

func (s *Server) handleV6LibraryScan(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	jobID, err := s.orch.EnqueueLibraryScan(r.Context(), "manual")
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"status": "queued",
		"lane":   string(jobcenter.LaneUnattended),
	})
}

func (s *Server) handleV6JobsList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextCursor": nil})
		return
	}
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	statesParam := strings.TrimSpace(r.URL.Query().Get("states"))
	var stateFilter map[string]bool
	if statesParam != "" {
		stateFilter = make(map[string]bool)
		for _, part := range strings.Split(statesParam, ",") {
			if st := strings.TrimSpace(part); st != "" {
				stateFilter[st] = true
			}
		}
	}
	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(),
		`SELECT id, lane, job_kind, status, COALESCE(payload_json, '{}'), COALESCE(last_error, ''), created_at, updated_at FROM job_run ORDER BY created_at DESC LIMIT ?`,
		limit,
	)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt string
			if rows.Scan(&id, &lane, &kind, &status, &payloadJSON, &lastErr, &createdAt, &updatedAt) == nil {
				if len(stateFilter) > 0 && !stateFilter[status] {
					continue
				}
				items = append(items, formatV6JobRow(id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt))
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nil,
	})
}

func (s *Server) handleV6JobDetail(w http.ResponseWriter, r *http.Request) {
	jobID := r.PathValue("id")
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "作业不存在"})
		return
	}
	var id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT id, lane, job_kind, status, COALESCE(payload_json, '{}'), COALESCE(last_error, ''), created_at, updated_at FROM job_run WHERE id = ?`,
		jobID,
	).Scan(&id, &lane, &kind, &status, &payloadJSON, &lastErr, &createdAt, &updatedAt)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "作业不存在"})
		return
	}
	item := formatV6JobRow(id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt)
	var payload map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &payload)
	item["result"] = payload
	WriteJSON(w, http.StatusOK, item)
}

func (s *Server) handleV6JobsClearCompleted(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"deleted": 0})
		return
	}
	var deleted int64
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `DELETE FROM job_run WHERE status IN ('succeeded', 'cancelled')`)
		if err != nil {
			return err
		}
		deleted, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"deleted": deleted})
}

func transferTypeForLink(linkType string) string {
	switch linkType {
	case "magnet":
		return "magnet"
	case "ed2k":
		return "ed2k"
	default:
		return "115"
	}
}

func (s *Server) loadResourceStatsSummary(ctx context.Context) map[string]any {
	var total, available, unchecked, suspected, invalid int
	var latestAt any
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `SELECT link_state, COUNT(*) FROM discovered_resource GROUP BY link_state`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var st string
				var cnt int
				if rows.Scan(&st, &cnt) == nil {
					total += cnt
					switch st {
					case "available":
						available += cnt
					case "suspected":
						suspected += cnt
					case "permanent_invalid":
						invalid += cnt
					default:
						unchecked += cnt
					}
				}
			}
		}
		var maxTS sql.NullString
		if s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT MAX(updated_at) FROM discovered_resource`).Scan(&maxTS) == nil && maxTS.Valid {
			latestAt = maxTS.String
		}
		var negCnt int
		_ = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM link_negative_cache`).Scan(&negCnt)
		if negCnt > invalid {
			invalid = negCnt
		}
	}
	return map[string]any{
		"resourceCount":         total,
		"availableCount":        available,
		"uncheckedCount":        unchecked,
		"suspectedCount":        suspected,
		"permanentInvalidCount": invalid,
		"latestResourceAt":      latestAt,
		"total":                 total,
		"valid":                 available,
		"invalid":               invalid,
		"pending":               unchecked,
	}
}

func (s *Server) handleV6ResourcesList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextCursor": nil, "total": 0})
		return
	}
	q := strings.TrimSpace(r.URL.Query().Get("query"))
	transferType := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("transferType")))
	provider := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("provider")))
	linkState := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("linkState")))
	workIDFilter := strings.TrimSpace(r.URL.Query().Get("workId"))
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}

	where := "WHERE 1=1"
	args := make([]any, 0)
	if q != "" {
		where += " AND (title LIKE ? OR work_title LIKE ? OR share_url LIKE ?)"
		pat := "%" + q + "%"
		args = append(args, pat, pat, pat)
	}
	if transferType == "magnet" || transferType == "ed2k" {
		where += " AND link_type = ?"
		args = append(args, transferType)
	} else if transferType == "115" || transferType == "pan115_share" {
		where += " AND link_type = 'pan115_share'"
	}
	if provider != "" && provider != "all" {
		where += " AND provider = ?"
		args = append(args, provider)
	}
	if linkState != "" && linkState != "all" {
		where += " AND link_state = ?"
		args = append(args, linkState)
	}
	if workIDFilter != "" {
		where += " AND work_id = ?"
		args = append(args, workIDFilter)
	}

	var total int
	_ = s.store.Runtime.ReadDB().QueryRowContext(r.Context(), "SELECT COUNT(*) FROM discovered_resource "+where, args...).Scan(&total)

	queryArgs := append(append([]any{}, args...), limit, offset)
	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
		SELECT id, work_id, work_title, title, share_url, access_code, link_type, provider, source_name,
		       matched, blocked, resolve_reason, coverage_label, link_state, published_at, updated_at
		FROM discovered_resource `+where+`
		ORDER BY matched DESC, blocked ASC, updated_at DESC
		LIMIT ? OFFSET ?
	`, queryArgs...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, workID, workTitle, title, shareURL, accessCode, linkType, prov, sourceName, reason, cov, state, pubAt, updatedAt string
			var matched, blocked int
			if rows.Scan(&id, &workID, &workTitle, &title, &shareURL, &accessCode, &linkType, &prov, &sourceName, &matched, &blocked, &reason, &cov, &state, &pubAt, &updatedAt) != nil {
				continue
			}
			displayName := title
			if workTitle != "" && cov != "" {
				displayName = workTitle + " · " + cov
			}
			structuredKind := "tv"
			if strings.HasPrefix(workID, "movie:") {
				structuredKind = "movie"
			}
			latestPub := pubAt
			if latestPub == "" {
				latestPub = updatedAt
			}
			items = append(items, map[string]any{
				"id":                 id,
				"title":              title,
				"displayTitle":       workTitle,
				"displayName":        displayName,
				"compactDisplayName": displayName,
				"coverageLabel":      cov,
				"structuredKind":     structuredKind,
				"shareURL":           shareURL,
				"accessCode":         accessCode,
				"transferType":       transferTypeForLink(linkType),
				"providers":          []string{prov},
				"sourceCount":        1,
				"sourceName":         sourceName,
				"linkState":          state,
				"matched":            matched == 1,
				"blocked":            blocked == 1,
				"resolveReason":      reason,
				"latestPublishedAt":  latestPub,
			})
		}
	}
	var nextCursor any
	if offset+len(items) < total {
		nextCursor = strconv.Itoa(offset + len(items))
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nextCursor,
		"total":      total,
	})
}

func (s *Server) handleV6ResourcesStats(w http.ResponseWriter, r *http.Request) {
	WriteJSON(w, http.StatusOK, s.loadResourceStatsSummary(r.Context()))
}

func (s *Server) handleV6ResourceMediaOptions(w http.ResponseWriter, r *http.Request) {
	options := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, options)
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(),
		`SELECT id, media_type, primary_tmdb_id, title FROM media_work ORDER BY title ASC LIMIT 200`,
	)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, mediaType, title string
			var tmdbID int
			if rows.Scan(&id, &mediaType, &tmdbID, &title) == nil {
				options = append(options, map[string]any{
					"id":     id,
					"workId": id,
					"kind":   mediaType,
					"tmdbId": tmdbID,
					"title":  title,
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, options)
}

func (s *Server) handleV6ResourceDetail(w http.ResponseWriter, r *http.Request) {
	resID := r.PathValue("id")
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资源不存在"})
		return
	}
	var id, workID, workTitle, title, shareURL, accessCode, linkType, prov, sourceName, reason, cov, state, pubAt, checkedAt, updatedAt string
	var matched, blocked int
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT id, work_id, work_title, title, share_url, access_code, link_type, provider, source_name,
		       matched, blocked, resolve_reason, coverage_label, link_state, published_at, checked_at, updated_at
		FROM discovered_resource WHERE id = ?
	`, resID).Scan(&id, &workID, &workTitle, &title, &shareURL, &accessCode, &linkType, &prov, &sourceName, &matched, &blocked, &reason, &cov, &state, &pubAt, &checkedAt, &updatedAt)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资源不存在"})
		return
	}
	displayName := title
	if workTitle != "" && cov != "" {
		displayName = workTitle + " · " + cov
	}
	structuredKind := "tv"
	if strings.HasPrefix(workID, "movie:") {
		structuredKind = "movie"
	}
	mediaBindings := make([]map[string]any, 0)
	if workID != "" {
		mediaBindings = append(mediaBindings, map[string]any{
			"workId":  workID,
			"title":   workTitle,
			"kind":    structuredKind,
			"matched": matched == 1,
			"reason":  reason,
		})
	}
	validationEvents := make([]map[string]any, 0)
	if checkedAt != "" {
		validationEvents = append(validationEvents, map[string]any{
			"checkedAt": checkedAt,
			"state":     state,
			"provider":  "pansou",
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                  id,
		"title":               title,
		"displayTitle":        workTitle,
		"displayName":         displayName,
		"coverageLabel":       cov,
		"structuredKind":      structuredKind,
		"shareURL":            shareURL,
		"shareURLWithAccess":  shareURL,
		"accessCode":          accessCode,
		"transferType":        transferTypeForLink(linkType),
		"providers":           []string{prov},
		"sourceCount":         1,
		"linkState":           state,
		"canCheck":            s.psClient != nil,
		"canRecheckPermanent": state == "permanent_invalid" && s.psClient != nil,
		"mediaBindings":       mediaBindings,
		"validationEvents":    validationEvents,
		"origins": []map[string]any{
			{
				"id":            "origin_" + id,
				"provider":      prov,
				"sourceName":    sourceName,
				"title":         title,
				"trustScore":    80,
				"enabled":       blocked == 0,
				"stale":         false,
				"shareURL":      shareURL,
				"coverageLabel": cov,
			},
		},
		"latestPublishedAt": pubAt,
		"updatedAt":         updatedAt,
	})
}

func (s *Server) handleV6ResourceEpisodeResolution(w http.ResponseWriter, r *http.Request) {
	resID := r.PathValue("id")
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资源不存在"})
		return
	}
	var id, workID, workTitle, reason, cov string
	var matched, blocked int
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT id, work_id, work_title, matched, blocked, resolve_reason, coverage_label
		FROM discovered_resource WHERE id = ?
	`, resID).Scan(&id, &workID, &workTitle, &matched, &blocked, &reason, &cov)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资源不存在"})
		return
	}

	items := make([]map[string]any, 0)
	seriesOptions := make([]map[string]any, 0)
	var tmdbID int
	if parts := strings.SplitN(workID, ":", 2); len(parts) == 2 {
		tmdbID, _ = strconv.Atoi(parts[1])
	}
	var sn, ep int
	if _, scanErr := fmt.Sscanf(strings.ToUpper(strings.TrimSpace(cov)), "S%dE%d", &sn, &ep); scanErr == nil && ep > 0 {
		status := "ambiguous"
		if blocked == 1 {
			status = "excluded"
		} else if matched == 1 {
			status = "resolved"
		}
		if reason == "" {
			reason = status
		}
		var primaryTMDB any
		var targets []map[string]any
		if tmdbID > 0 {
			primaryTMDB = tmdbID
			coord := map[string]any{"season": sn, "episode": ep}
			targets = []map[string]any{
				{
					"episodeId":  fmt.Sprintf("%s:S%02dE%02d", workID, sn, ep),
					"output":     map[string]any{"tmdbId": tmdbID, "season": sn, "episode": ep},
					"continuous": []map[string]any{coord},
					"seasonal":   []map[string]any{coord},
				},
			}
		} else {
			targets = []map[string]any{}
		}
		items = append(items, map[string]any{
			"statementId":     "stmt_" + id,
			"originId":        "origin_" + id,
			"seriesId":        workID,
			"primaryTmdbId":   primaryTMDB,
			"workTitle":       workTitle,
			"declaredSeason":  sn,
			"declaredEpisode": ep,
			"status":          status,
			"reason":          reason,
			"revision":        1,
			"pendingDecision": nil,
			"selected": map[string]any{
				"mode":         "auto",
				"sourceTmdbId": nil,
				"variantId":    nil,
			},
			"targets": targets,
		})
		seriesOptions = append(seriesOptions, map[string]any{
			"seriesId":  workID,
			"truncated": false,
			"options": []map[string]any{
				{
					"label":        "自动识别（Core 1）",
					"mode":         "auto",
					"sourceTmdbId": nil,
					"variantId":    nil,
				},
			},
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":         items,
		"nextCursor":    nil,
		"pending":       false,
		"preview":       r.URL.Query().Get("previewMode") != "",
		"seriesOptions": seriesOptions,
	})
}

func (s *Server) handleV6ResourcesCheck(w http.ResponseWriter, r *http.Request) {
	if s.psClient == nil || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "盘搜校验服务未就绪"})
		return
	}
	var req struct {
		ResourceIDs []string `json:"resourceIds"`
		ResourceID  string   `json:"resourceId"`
		Limit       int      `json:"limit"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)
	ids := req.ResourceIDs
	if req.ResourceID != "" {
		ids = append(ids, req.ResourceID)
	}
	limit := req.Limit
	if limit <= 0 || limit > 20 {
		limit = 10
	}

	type targetItem struct {
		ID   string
		URL  string
		Type string
	}
	targets := make([]targetItem, 0)
	if len(ids) > 0 {
		for _, id := range ids {
			var u, lt string
			if s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
				`SELECT share_url, link_type FROM discovered_resource WHERE id = ?`, id,
			).Scan(&u, &lt) == nil && u != "" {
				targets = append(targets, targetItem{ID: id, URL: u, Type: lt})
			}
		}
	} else {
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(),
			`SELECT id, share_url, link_type FROM discovered_resource WHERE link_state = 'unchecked' ORDER BY matched DESC, updated_at DESC LIMIT ?`,
			limit,
		)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var id, u, lt string
				if rows.Scan(&id, &u, &lt) == nil {
					targets = append(targets, targetItem{ID: id, URL: u, Type: lt})
				}
			}
		}
	}

	if len(targets) == 0 {
		WriteJSON(w, http.StatusOK, map[string]any{"checked": 0, "available": 0, "invalid": 0, "results": []any{}})
		return
	}

	checkReq := make([]map[string]string, 0, len(targets))
	urlToID := make(map[string]string, len(targets))
	for _, t := range targets {
		checkReq = append(checkReq, map[string]string{"url": t.URL, "type": transferTypeForLink(t.Type)})
		urlToID[t.URL] = t.ID
	}

	ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
	defer cancel()
	results, err := s.psClient.CheckLinks(ctx, checkReq)
	if err != nil {
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": fmt.Sprintf("链接校验失败：%v", err)})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	available := 0
	invalid := 0
	_ = s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		for _, res := range results {
			newState := "unchecked"
			switch strings.ToLower(res.State) {
			case "ok", "valid", "available":
				newState = "available"
				available++
			case "bad", "invalid", "dead":
				newState = "permanent_invalid"
				invalid++
				_, _ = tx.ExecContext(ctx,
					`INSERT OR REPLACE INTO link_negative_cache (canonical_link_key, reason_code, expires_at, created_at) VALUES (?, 'pansou_dead', NULL, ?)`,
					res.URL, now,
				)
			case "locked", "uncertain":
				newState = "suspected"
			}
			if rid, ok := urlToID[res.URL]; ok {
				_, _ = tx.ExecContext(ctx,
					`UPDATE discovered_resource SET link_state = ?, checked_at = ?, updated_at = ? WHERE id = ?`,
					newState, now, now, rid,
				)
			}
		}
		return nil
	})

	WriteJSON(w, http.StatusOK, map[string]any{
		"checked":   len(results),
		"available": available,
		"invalid":   invalid,
		"results":   results,
	})
}

func (s *Server) handleV6Notifications(w http.ResponseWriter, _ *http.Request) {
	conditions := make([]map[string]any, 0)
	if s.panCoord != nil && s.panCoord.State().Open {
		conditions = append(conditions, map[string]any{
			"id":      "pan115:global:circuit",
			"tone":    "warning",
			"message": "115 触发风控冷却，后台请求已暂停",
			"href":    "/config?tab=115",
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":             []any{},
		"unreadCount":       0,
		"conditions":        conditions,
		"decisionInbox":     true,
		"decisionDeepLinks": true,
	})
}

func (s *Server) handleV6NotificationsAck(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":      "ok",
		"unreadCount": 0,
	})
}

func (s *Server) handleV6SettingsGet(w http.ResponseWriter, _ *http.Request) {
	tmdbDefault := "https" + "://api.themoviedb.org/3"
	tmdbAlt := "https" + "://api.tmdb.org/3"
	tmdbBase := strings.TrimSpace(os.Getenv("AUTOMEDIA_TMDB_BASE_URL"))
	if s.tmdbClient != nil && s.tmdbClient.BaseURL() != "" {
		tmdbBase = s.tmdbClient.BaseURL()
	}
	if tmdbBase == "" {
		tmdbBase = tmdbDefault
	}
	choices := []string{tmdbDefault, tmdbAlt}
	if tmdbBase != tmdbDefault && tmdbBase != tmdbAlt {
		choices = append(choices, tmdbBase)
	}
	tmdbUseProxy := strings.EqualFold(os.Getenv("AUTOMEDIA_TMDB_USE_PROXY"), "true") || os.Getenv("AUTOMEDIA_TMDB_USE_PROXY") == "1"
	pansouURL := strings.TrimSpace(os.Getenv("AUTOMEDIA_PANSOU_URL"))
	if s.psClient != nil && s.psClient.BaseURL() != "" {
		pansouURL = s.psClient.BaseURL()
	}
	pansouTokenConfigured := (s.psClient != nil && s.psClient.HasToken()) || os.Getenv("AUTOMEDIA_PANSOU_TOKEN") != ""
	tmdbConfigured := s.tmdbClient != nil || os.Getenv("AUTOMEDIA_TMDB_API_KEY") != ""

	WriteJSON(w, http.StatusOK, map[string]any{
		"assetDelivery":             map[string]any{},
		"inventory":                 map[string]any{},
		"tmdbAPIKeyConfigured":      tmdbConfigured,
		"redirectBaseURL":           "",
		"tmdbAPIBaseURL":            tmdbBase,
		"tmdbAPIBaseURLChoices":     choices,
		"tmdbUseProxy":              tmdbUseProxy,
		"pansouAPIAddress":          pansouURL,
		"pansouTokenConfigured":     pansouTokenConfigured,
		"monitoredTgChannels":       "",
		"strReplaceRules":           []any{},
		"httpProxy":                 os.Getenv("HTTP_PROXY"),
		"tempDir":                   "/MediaTemp",
		"targetDir":                 "/Media",
		"localMediaRoot":            "/media",
		"enableTgNotify":            false,
		"enableTgIntake":            false,
		"tgBotTokenConfigured":      os.Getenv("AUTOMEDIA_TG_BOT_TOKEN") != "",
		"tgChatId":                  os.Getenv("AUTOMEDIA_TG_CHAT_ID"),
		"telegramUserAPIConfigured": false,
		"resourcePrewarmScope":      "enabled",
		"organizeDedupeRule":        "replace_higher",
		"jobRetentionDays":          14,
		"taskEventRetentionDays":    14,
		"logBufferSize":             500,
	})
}

func (s *Server) handleV6TestPansou(w http.ResponseWriter, r *http.Request) {
	if s.psClient == nil || s.psClient.BaseURL() == "" {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":       "error",
			"message":      "未配置盘搜 API 地址",
			"authEnabled":  false,
			"pluginCount":  0,
			"channelCount": 0,
			"plugins":      []string{},
			"channels":     []string{},
		})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	info, err := s.psClient.HealthDetails(ctx)
	if err != nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":       "error",
			"message":      fmt.Sprintf("盘搜连接失败：%v", err),
			"authEnabled":  false,
			"pluginCount":  0,
			"channelCount": 0,
			"plugins":      []string{},
			"channels":     []string{},
		})
		return
	}
	plugins := info.Plugins
	if plugins == nil {
		plugins = []string{}
	}
	channels := info.Channels
	if channels == nil {
		channels = []string{}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":       "ok",
		"message":      fmt.Sprintf("连接正常 · %d 个插件 · %d 个频道", info.PluginCount, info.ChannelCount),
		"authEnabled":  info.AuthEnabled,
		"pluginCount":  info.PluginCount,
		"channelCount": info.ChannelCount,
		"plugins":      plugins,
		"channels":     channels,
	})
}

func (s *Server) handleV6TestTMDB(w http.ResponseWriter, r *http.Request) {
	if s.tmdbClient == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":  "error",
			"message": "未配置 TMDB API Key",
		})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	if err := s.tmdbClient.Ping(ctx); err != nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":  "error",
			"message": fmt.Sprintf("TMDB 连接失败：%v", err),
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":  "ok",
		"message": "TMDB 连接正常",
	})
}

func yearFromDate(d string) any {
	if len(d) >= 4 {
		if y, err := strconv.Atoi(d[:4]); err == nil && y > 1800 {
			return y
		}
	}
	return nil
}

func (s *Server) lookupLocalWorkState(ctx context.Context, mediaType string, tmdbID int) (subscribed bool, subID any, inLibrary bool) {
	if s.store == nil || s.store.Core == nil {
		return false, nil, false
	}
	workID := fmt.Sprintf("%s:%d", mediaType, tmdbID)
	var sid string
	if err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT id FROM subscription WHERE work_id = ? AND status != 'archived' ORDER BY created_at DESC LIMIT 1`,
		workID,
	).Scan(&sid); err == nil && sid != "" {
		subscribed = true
		subID = sid
	}
	var assetCnt int
	if err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT COUNT(*) FROM media_asset WHERE work_id = ? AND status = 'active'`,
		workID,
	).Scan(&assetCnt); err == nil && assetCnt > 0 {
		inLibrary = true
	}
	return subscribed, subID, inLibrary
}

func (s *Server) formatDiscoverySearchItem(ctx context.Context, mediaType string, r tmdb.SearchResult) map[string]any {
	dateStr := r.FirstAirDate
	if mediaType == "movie" {
		dateStr = r.ReleaseDate
	}
	posterURL := formatPosterURL(r.PosterPath)
	subscribed, subID, inLibrary := s.lookupLocalWorkState(ctx, mediaType, r.ID)
	return map[string]any{
		"id":                  r.ID,
		"tmdbId":              r.ID,
		"mediaType":           mediaType,
		"kind":                mediaType,
		"title":               r.Title,
		"name":                r.Title,
		"originalTitle":       r.OriginalTitle,
		"firstAirDate":        r.FirstAirDate,
		"releaseDate":         r.ReleaseDate,
		"year":                yearFromDate(dateStr),
		"posterPath":          r.PosterPath,
		"posterURL":           posterURL,
		"posterUrl":           posterURL,
		"subscribed":          subscribed,
		"subscriptionTracked": subscribed,
		"subscriptionId":      subID,
		"inLibrary":           inLibrary,
	}
}

func (s *Server) handleV6DiscoverySearch(w http.ResponseWriter, r *http.Request) {
	query := strings.TrimSpace(r.URL.Query().Get("query"))
	if query == "" {
		query = strings.TrimSpace(r.URL.Query().Get("q"))
	}
	if query == "" {
		WriteJSON(w, http.StatusOK, []any{})
		return
	}
	if s.tmdbClient == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "未配置 TMDB API Key"})
		return
	}
	kind := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("kind")))
	if kind == "" {
		kind = strings.ToLower(strings.TrimSpace(r.URL.Query().Get("mediaType")))
	}
	year, _ := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("year")))

	ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
	defer cancel()

	items := make([]map[string]any, 0)
	if kind == "" || kind == "all" || kind == "tv" {
		if tvHits, err := s.tmdbClient.SearchTV(ctx, query, year); err == nil {
			for _, hit := range tvHits {
				items = append(items, s.formatDiscoverySearchItem(ctx, "tv", hit))
				if len(items) >= 20 {
					break
				}
			}
		} else if kind == "tv" {
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": fmt.Sprintf("TMDB 搜索失败：%v", err)})
			return
		}
	}
	if kind == "" || kind == "all" || kind == "movie" {
		if movieHits, err := s.tmdbClient.SearchMovie(ctx, query, year); err == nil {
			for _, hit := range movieHits {
				items = append(items, s.formatDiscoverySearchItem(ctx, "movie", hit))
				if len(items) >= 30 {
					break
				}
			}
		} else if kind == "movie" {
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": fmt.Sprintf("TMDB 搜索失败：%v", err)})
			return
		}
	}
	WriteJSON(w, http.StatusOK, items)
}

func (s *Server) handleV6DiscoveryDetail(w http.ResponseWriter, r *http.Request) {
	if s.tmdbClient == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "未配置 TMDB API Key"})
		return
	}
	mediaType := strings.ToLower(strings.TrimSpace(r.PathValue("mediaType")))
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || tmdbID <= 0 || (mediaType != "tv" && mediaType != "movie") {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的媒体标识"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
	defer cancel()

	subscribed, subID, inLibrary := s.lookupLocalWorkState(ctx, mediaType, tmdbID)
	workID := fmt.Sprintf("%s:%d", mediaType, tmdbID)

	var wholeSeriesSubID any
	var archivedSubID any
	seasonSubMap := make(map[int]string)
	seasonArchivedMap := make(map[int]string)
	if s.store != nil && s.store.Core != nil {
		rows, qErr := s.store.Core.ReadDB().QueryContext(ctx,
			`SELECT id, season_number, status FROM subscription WHERE work_id = ?`, workID,
		)
		if qErr == nil {
			defer rows.Close()
			for rows.Next() {
				var sid, st string
				var sn sql.NullInt64
				if rows.Scan(&sid, &sn, &st) == nil {
					if st == "archived" {
						if sn.Valid {
							seasonArchivedMap[int(sn.Int64)] = sid
						} else if archivedSubID == nil {
							archivedSubID = sid
						}
					} else {
						if sn.Valid {
							seasonSubMap[int(sn.Int64)] = sid
						} else {
							wholeSeriesSubID = sid
						}
					}
				}
			}
		}
	}

	if mediaType == "movie" {
		details, err := s.tmdbClient.MovieDetails(ctx, tmdbID, false)
		if err != nil {
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": fmt.Sprintf("获取电影详情失败：%v", err)})
			return
		}
		genres := details.Genres
		if genres == nil {
			genres = []string{}
		}
		WriteJSON(w, http.StatusOK, map[string]any{
			"id":                        details.ID,
			"tmdbId":                    details.ID,
			"mediaType":                 "movie",
			"title":                     details.Title,
			"name":                      details.Title,
			"originalTitle":             details.OriginalTitle,
			"overview":                  details.Overview,
			"status":                    details.Status,
			"firstAirDate":              "",
			"releaseDate":               details.ReleaseDate,
			"posterPath":                details.PosterPath,
			"posterURL":                 formatPosterURL(details.PosterPath),
			"rating":                    details.Rating,
			"runtime":                   details.Runtime,
			"genres":                    genres,
			"seasons":                   []any{},
			"subscribed":                subscribed,
			"subscriptionId":            subID,
			"wholeSeriesSubscriptionId": wholeSeriesSubID,
			"archivedSubscriptionId":    archivedSubID,
			"inLibrary":                 inLibrary,
		})
		return
	}

	details, err := s.tmdbClient.TVDetails(ctx, tmdbID, false)
	if err != nil {
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": fmt.Sprintf("获取剧集详情失败：%v", err)})
		return
	}
	genres := details.Genres
	if genres == nil {
		genres = []string{}
	}
	seasons := make([]map[string]any, 0, len(details.Seasons))
	for _, sn := range details.Seasons {
		var sSubID any
		if id, ok := seasonSubMap[sn.SeasonNumber]; ok {
			sSubID = id
		}
		var sArchID any
		if id, ok := seasonArchivedMap[sn.SeasonNumber]; ok {
			sArchID = id
		}
		seasons = append(seasons, map[string]any{
			"season":                 sn.SeasonNumber,
			"name":                   sn.Name,
			"episodeCount":           sn.EpisodeCount,
			"subscriptionId":         sSubID,
			"archivedSubscriptionId": sArchID,
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                        details.ID,
		"tmdbId":                    details.ID,
		"mediaType":                 "tv",
		"title":                     details.Name,
		"name":                      details.Name,
		"originalTitle":             details.OriginalName,
		"overview":                  details.Overview,
		"status":                    details.Status,
		"firstAirDate":              details.FirstAirDate,
		"releaseDate":               "",
		"posterPath":                details.PosterPath,
		"posterURL":                 formatPosterURL(details.PosterPath),
		"rating":                    details.Rating,
		"runtime":                   nil,
		"genres":                    genres,
		"seasons":                   seasons,
		"subscribed":                subscribed,
		"subscriptionId":            subID,
		"wholeSeriesSubscriptionId": wholeSeriesSubID,
		"archivedSubscriptionId":    archivedSubID,
		"inLibrary":                 inLibrary,
	})
}

func (s *Server) handleV6SubscriptionPreview(w http.ResponseWriter, r *http.Request) {
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	seasonNum, err2 := strconv.Atoi(strings.TrimSpace(r.PathValue("season")))
	if err != nil || err2 != nil || tmdbID <= 0 || seasonNum < 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的季数参数"})
		return
	}
	airedCount := 0
	scheduleState := "unknown"
	if s.tmdbClient != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
		details, dErr := s.tmdbClient.TVDetails(ctx, tmdbID, false)
		cancel()
		if dErr == nil {
			for _, sn := range details.Seasons {
				if sn.SeasonNumber == seasonNum {
					airedCount = sn.EpisodeCount
					scheduleState = "known"
					break
				}
			}
		}
	}
	presentCount := 0
	inventoryState := "current"
	if s.store != nil && s.store.Core != nil {
		workID := fmt.Sprintf("tv:%d", tmdbID)
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT e.episode_number)
			FROM media_asset a
			JOIN media_episode e ON e.id = a.episode_id
			WHERE a.work_id = ? AND a.status = 'active' AND e.season_number = ?
		`, workID, seasonNum).Scan(&presentCount)
	}
	missingCount := airedCount - presentCount
	if missingCount < 0 {
		missingCount = 0
	}
	followFrom := presentCount + 1
	if followFrom < 1 {
		followFrom = 1
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"scheduleState":     scheduleState,
		"inventoryState":    inventoryState,
		"airedCount":        airedCount,
		"presentCount":      presentCount,
		"missingCount":      missingCount,
		"followFromEpisode": followFrom,
	})
}
