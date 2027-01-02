package api

import (
	"automedia/internal/pipeline"
	"automedia/internal/resourcehealth"
	"automedia/internal/runtime/airing"
	"automedia/internal/runtime/orchestrator"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/tmdb"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

type v6CompatState struct {
	credentialChecks chan struct{}
	adminUser        string
	adminPass        string
	authDisabled     bool
	startedAt        time.Time
	store            *db.DualStore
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
		credentialChecks: make(chan struct{}, 2),
		adminUser:        user,
		adminPass:        pass,
		authDisabled:     authDisabled,
		startedAt:        time.Now(),
		store:            store,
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
	s.mux.HandleFunc("GET /api/v1/subscriptions/gaps/refresh/{request_id}", s.withV6Auth(s.handleV6GapRefreshReceipt))
	s.mux.HandleFunc("GET /api/v1/subscriptions/gaps/numbering-audit", s.withV6Auth(s.handleNumberingAudit))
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

	s.mux.HandleFunc("POST /api/v1/resources/{id}/bind-media", s.withV6Auth(s.bindMedia))
	s.mux.HandleFunc("PUT /api/v1/resources/{id}/source-numbering-review", s.withV6Auth(s.confirmSourceNumbering))
	s.mux.HandleFunc("POST /api/v1/jobs/{id}/cancel", s.withV6Auth(s.cancelScan))
	s.mux.HandleFunc("POST /api/v1/jobs/{id}/retry", s.withV6Auth(s.retryJob))
	s.mux.HandleFunc("POST /api/v1/library/{id}/scrape", s.withV6Auth(s.scrapeMedia))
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
	s.mux.HandleFunc("GET /api/v1/library/options", s.withV6Auth(s.handleV6LibraryOptions))
	s.mux.HandleFunc("GET /api/v1/library/{id}", s.withV6Auth(s.handleV6LibraryDetail))
	s.registerV6AssetRoutes()
	s.registerV6UpgradeAndStorageRoutes()
	s.registerV6WashRoutes()

	// Jobs & Reviews Inbox
	s.mux.HandleFunc("GET /api/v1/jobs/summary", s.withV6Auth(s.handleV6JobsSummary))
	s.mux.HandleFunc("POST /api/v1/jobs/clear-completed", s.withV6Auth(s.handleV6JobsClearCompleted))
	s.mux.HandleFunc("GET /api/v1/jobs", s.withV6Auth(s.handleV6JobsList))
	s.mux.HandleFunc("GET /api/v1/jobs/{id}", s.withV6Auth(s.handleV6JobDetail))
	s.registerV6DecisionRoutes()
	s.registerV6CloseoutRoutes()

	// Drives, Telegram, Resources, Operations, Updates, Notifications & Settings
	s.mux.HandleFunc("GET /api/v1/drives", s.withV6Auth(s.handleV6DrivesList))
	s.mux.HandleFunc("GET /api/v1/drives/115/risk-status", s.withV6Auth(s.handleV6DrivesRiskStatus))
	s.registerV6TelegramRoutes()
	s.registerDisabledRecovery()
	s.registerRecoveryFenceRoutes()
	s.registerV6IntegrationRoutes()
	s.mux.HandleFunc("GET /api/v1/resources", s.withV6Auth(s.handleV6ResourcesList))
	s.mux.HandleFunc("GET /api/v1/resources/stats", s.withV6Auth(s.handleV6ResourcesStats))
	s.mux.HandleFunc("GET /api/v1/resources/media-options", s.withV6Auth(s.handleV6ResourceMediaOptions))
	s.mux.HandleFunc("POST /api/v1/resources/check", s.withV6Auth(s.handleV6ResourcesCheck))
	s.mux.HandleFunc("POST /api/v1/resources/recheck-permanent", s.withV6Auth(s.handleV6ResourcesCheck))
	s.mux.HandleFunc("GET /api/v1/resources/{id}", s.withV6Auth(s.handleV6ResourceDetail))
	s.mux.HandleFunc("GET /api/v1/resources/{id}/episode-resolution", s.withV6Auth(s.handleV6ResourceEpisodeResolution))
	s.mux.HandleFunc("PUT /api/v1/resources/{id}/episode-resolution", s.withV6Auth(s.handleV6ResourceEpisodeResolutionPut))

	s.mux.HandleFunc("GET /api/v1/operations", s.withV6Auth(s.handleV6OperationsList))
	s.mux.HandleFunc("POST /api/v1/operations/{id}/run", s.withV6Auth(s.handleV6OperationRun))
	s.mux.HandleFunc("PUT /api/v1/operations/{id}/schedule", s.withV6Auth(s.handleV6OperationSchedule))
	s.registerV6UpdateRoutes()
	s.mux.HandleFunc("GET /api/v1/notifications", s.withV6Auth(s.handleV6Notifications))
	s.mux.HandleFunc("POST /api/v1/notifications/read", s.withV6Auth(s.handleV6NotificationsAck))
	s.mux.HandleFunc("POST /api/v1/notifications/clear", s.withV6Auth(s.handleV6NotificationsAck))
	s.registerConfigTransferRoutes()
	s.mux.HandleFunc("GET /api/v1/settings", s.withV6Auth(s.handleV6SettingsGet))
	s.mux.HandleFunc("PATCH /api/v1/settings", s.withV6Auth(s.handleV6SettingsPatch))
	s.mux.HandleFunc("PUT /api/v1/settings", s.withV6Auth(s.handleV6SettingsPatch))
	s.mux.HandleFunc("POST /api/v1/settings/test/pansou", s.withV6Auth(s.handleV6TestPansou))
	s.mux.HandleFunc("POST /api/v1/settings/test/tmdb", s.withV6Auth(s.handleV6TestTMDB))
	s.mux.HandleFunc("POST /api/v1/settings/test/telegram", s.withV6Auth(s.handleV6TestTelegram))
}

func (s *Server) withV6Auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		sess, ok, authErr := s.v6.authenticate(r)
		if authErr != nil {
			consoleUnavailable(w)
			return
		}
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
		next(w, r.WithContext(context.WithValue(r.Context(), consoleContextKey{}, sess)))
	}
}

func (s *Server) v6Components(ctx context.Context) (map[string]any, bool) {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	dbReady := s.store != nil && s.store.Core != nil && s.store.Runtime != nil
	var dbErr any
	if dbReady {
		for _, pool := range []*db.SingleWriterPool{s.store.Core, s.store.Runtime} {
			// Row.Err alone leaves a successful query holding a pool connection.
			var one int
			if err := pool.ReadDB().QueryRowContext(ctx, "SELECT 1").Scan(&one); err != nil {
				dbReady = false
				dbErr = "数据库暂不可用"
				break
			}
		}
	}
	running := !s.lifecycle.IsDraining()
	agentPlayback := map[string]any{"ready": true, "enabled": false, "lastError": nil}
	if s.agentPlayback.Enabled {
		agentPlayback = map[string]any{
			"ready":         running,
			"enabled":       true,
			"mode":          s.agentPlayback.Mode,
			"publicEnabled": s.agentPlayback.PublicEnabled,
			"lastError":     nil,
		}
	}
	expressLane := map[string]any{"ready": running, "slots": 2, "runningSlots": 0, "queued": 0, "lastError": nil}
	unattendedLane := map[string]any{"ready": running, "slots": 2, "runningSlots": 0, "queued": 0, "lastError": nil}
	if s.orch != nil {
		if st, ok := s.orch.JobCenterStats(); ok {
			laneReady := running && !st.Draining
			expressLane = map[string]any{"ready": laneReady, "slots": st.Express.Slots, "runningSlots": st.Express.Running, "queued": st.Express.Queued, "lastError": nil}
			unattendedLane = map[string]any{"ready": laneReady, "slots": st.Unattended.Slots, "runningSlots": st.Unattended.Running, "queued": st.Unattended.Queued, "lastError": nil}
		}
	}
	return map[string]any{
		"database": map[string]any{"ready": dbReady, "lastError": dbErr},
		"pipeline": map[string]any{"ready": running, "disabled": false, "lastError": nil},
		"jobWorker": map[string]any{
			"ready":    running,
			"disabled": false,
			"lanes": map[string]any{
				"express":    expressLane,
				"unattended": unattendedLane,
			},
		},
		"scheduler":     map[string]any{"ready": running, "disabled": false, "lastError": nil},
		"redirect":      map[string]any{"ready": true, "lastError": nil},
		"agentPlayback": agentPlayback,
	}, dbReady && running
}

func (s *Server) telegramComponentStatus(ctx context.Context) map[string]any {
	configured := s.telegramConfigured()
	st := s.telegramUserClient().State()
	ready := !configured || st.LoggedIn
	var lastErr any
	if st.Error != "" {
		lastErr = st.Error
	}
	return map[string]any{
		"ready":      ready,
		"optional":   true,
		"configured": configured,
		"loggedIn":   st.LoggedIn,
		"lastError":  lastErr,
	}
}

func (s *Server) handleV6Readyz(w http.ResponseWriter, r *http.Request) {
	// Update clients must observe the live worker, even behind a reverse proxy.
	w.Header().Set("Cache-Control", "no-store")
	comps, ready := s.v6Components(r.Context())
	code := http.StatusOK
	if !ready {
		code = http.StatusServiceUnavailable
	}
	WriteJSON(w, code, map[string]any{
		"ready":            ready,
		"components":       comps,
		"codeBackend":      "go-v7",
		"codeProcess":      s.version,
		"suiteVersion":     s.installedVersion(),
		"updateRolledBack": s.hot != nil && s.hot.Failed(),
	})
}

func (s *Server) handleV6AuthSession(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	sess, ok, authErr := s.v6.authenticate(r)
	if authErr != nil {
		consoleUnavailable(w)
		return
	}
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
	if !s.v6.startCredentialCheck(w) {
		return
	}
	defer func() { <-s.v6.credentialChecks }()
	r.Body = http.MaxBytesReader(w, r.Body, 16<<10)
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
		Remember bool   `json:"remember"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "登录信息格式不正确"})
		return
	}
	a, err := s.v6.account(r.Context())
	if err != nil {
		consoleUnavailable(w)
		return
	}
	userOK := subtle.ConstantTimeCompare([]byte(strings.TrimSpace(req.Username)), []byte(a.username)) == 1
	passOK := s.v6.matches(a, req.Password)
	if !userOK || !passOK {
		WriteJSON(w, http.StatusUnauthorized, map[string]string{"detail": "用户名或密码错误"})
		return
	}
	sess, err := s.v6.createSession(r.Context(), a, req.Remember)
	if err != nil {
		consoleUnavailable(w)
		return
	}
	maxAge := 0
	if req.Remember {
		maxAge = 30 * 86400
	}
	http.SetCookie(w, consoleCookie(r, sess.Token, maxAge))
	WriteJSON(w, http.StatusOK, map[string]any{
		"authenticated":   true,
		"csrfToken":       sess.CSRF,
		"fileReviewScope": fileReviewScope(sess.CSRF),
	})
}

func (s *Server) handleV6AuthLogout(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if cookie, err := r.Cookie(sessionCookieName); err == nil {
		if err := s.v6.revokeSession(r.Context(), cookie.Value); err != nil {
			consoleUnavailable(w)
			return
		}
	}
	http.SetCookie(w, consoleCookie(r, "", -1))
	WriteJSON(w, http.StatusOK, map[string]any{"authenticated": false})
}

func (s *Server) handleV6AuthAccount(w http.ResponseWriter, r *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]string{"username": consolePrincipal(r).Username})
}

func (s *Server) handleV6SystemStatus(w http.ResponseWriter, r *http.Request) {
	comps, ready := s.v6Components(r.Context())
	comps["telegram"] = s.telegramComponentStatus(r.Context())
	status := "ok"
	if !ready {
		status = "degraded"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":        status,
		"uptimeSeconds": int(time.Since(s.v6.startedAt).Seconds()),
		"components":    comps,
	})
}

func (s *Server) handleV6SystemVersion(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	WriteJSON(w, http.StatusOK, map[string]string{
		"version":      strings.TrimPrefix(s.installedVersion(), "v"),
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
	boundDrive := s.effectiveConfig.String("pan115DriveId")
	for _, d := range drives {
		cookieReady := d.ID != "" && d.ID == boundDrive && s.effectiveConfig.String("pan115Cookie") != ""
		var loginApp any
		if d.ID == boundDrive && s.effectiveConfig.State("pan115LoginApp") == "stored" {
			loginApp = s.effectiveConfig.String("pan115LoginApp")
		}
		circuitState := "closed"
		if circuitOpen {
			circuitState = "open"
		}
		// A configured worker cookie is not an account-specific provider probe.
		capState := "unknown"
		caps := map[string]string{
			"account":        capState,
			"files":          capState,
			"folders":        capState,
			"receiveHistory": capState,
			"shareReceive":   capState,
		}
		var credValid any
		var checkedAt any
		if probe, ok := s.getDriveProbe(d.ID); ok && !circuitOpen {
			if probe.CredentialValid != nil {
				credValid = *probe.CredentialValid
			}
			if len(probe.Capabilities) > 0 {
				for k, v := range probe.Capabilities {
					caps[k] = v
				}
			}
			if probe.CheckedAt != "" {
				checkedAt = probe.CheckedAt
			}
		}
		out = append(out, map[string]any{
			"id":                   d.ID,
			"name":                 d.Name,
			"kind":                 d.Kind,
			"loginApp":             loginApp,
			"isDefault":            d.IsDefault,
			"configured":           true,
			"cookieConfigured":     cookieReady,
			"credentialConfigured": cookieReady,
			"credentialValid":      credValid,
			"circuitState":         circuitState,
			"capabilities":         caps,
			"capabilityCheckedAt":  checkedAt,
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

const historicalGapReason = "旧版转存结果未核实，不会重复补集"

func (s *Server) handleV6SubscriptionGaps(w http.ResponseWriter, r *http.Request) {
	counts := map[string]int{
		"all":         0,
		"review":      0,
		"processing":  0,
		"waiting":     0,
		"unavailable": 0,
		"protected":   0,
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

	limit, offset := 30, 0
	if n, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && n > 0 && n <= 100 {
		limit = n
	}
	if raw := r.URL.Query().Get("offset"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 0 {
			WriteJSON(w, 400, map[string]string{"detail": "缺集分页参数无效"})
			return
		}
		offset = n
	}
	filter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("filter")))
	if filter == "" {
		filter = "all"
	}
	if filter == "watched" { // Previously emitted by the Go adapter; keep existing bookmarks working.
		filter = "protected"
	}
	subFilter := strings.TrimSpace(r.URL.Query().Get("subscriptionId"))
	seasonFilterStr := strings.TrimSpace(r.URL.Query().Get("season"))
	episodeFilterStr := strings.TrimSpace(r.URL.Query().Get("episode"))
	var seasonFilter, episodeFilter int
	hasSeasonFilter := false
	hasEpisodeFilter := false
	if seasonFilterStr != "" {
		if v, err := strconv.Atoi(seasonFilterStr); err == nil && v >= 0 {
			seasonFilter = v
			hasSeasonFilter = true
		} else {
			WriteJSON(w, 400, map[string]string{"detail": "季数无效"})
			return
		}
	}
	if episodeFilterStr != "" {
		if v, err := strconv.Atoi(episodeFilterStr); err == nil && v >= 0 {
			episodeFilter = v
			hasEpisodeFilter = true
		} else {
			WriteJSON(w, 400, map[string]string{"detail": "集数无效"})
			return
		}
	}

	type searchSummary struct {
		Total     int
		Matched   int
		CheckedAt string
	}
	type orderSummary struct {
		ID            string
		Status        string
		FailureReason string
		FailureCode   string
	}
	workSearches := make(map[string]searchSummary)
	epOrders := make(map[string]orderSummary)
	blockedEpisodes := make(map[string]bool)
	runtimeReady := false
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
		oRows, oErr := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, canonical_episode_id,trigger_ref_id,status,failure_reason,failure_code,trigger_type,active_lock_key IS NOT NULL
			FROM acquisition_order
			WHERE status != 'cancelled' OR active_lock_key IS NOT NULL
			ORDER BY updated_at DESC,rowid DESC
		`)
		if oErr == nil {
			defer oRows.Close()
			for oRows.Next() {
				var oid, epID, subID, st, fr, fc, typ string
				var lock bool
				if oRows.Scan(&oid, &epID, &subID, &st, &fr, &fc, &typ, &lock) != nil {
					libraryReadError(w)
					return
				}
				if lock || (st == "waiting_user" && fc == "unknown_remote") {
					blockedEpisodes[epID] = true
				}
				if typ == "subscription" && st != "cancelled" {
					if _, seen := epOrders[subID+"\x00"+epID]; !seen {
						epOrders[subID+"\x00"+epID] = orderSummary{ID: oid, Status: st, FailureReason: fr, FailureCode: fc}
					}
				}
			}
			if oRows.Err() != nil {
				libraryReadError(w)
				return
			}
			runtimeReady = true
		}
	}

	// Apply the caller's exact scope and known air date before pagination. Scan to compute exact counts after runtime-state classification.
	// Another series must not hide a real, directly linked gap.
	gapQuery := `WITH ` + catalogViews + `
        SELECT s.id, s.work_id, w.title, e.id, e.season_number, e.episode_number, COALESCE(e.air_date,''), s.created_at, ` + pipeline.HistoricalHoldSQL + `, EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='unverified')
        FROM subscription s
        JOIN media_work w ON w.id=s.work_id
        JOIN subscription_display_episodes e ON e.work_id=s.work_id AND ` + visibleToSub + `
        WHERE s.status='active' AND (w.media_type='movie' OR (` + matchesScopeSQL + `))
          AND ` + validAirDateSQL + ` AND e.air_date<=?
          AND NOT ` + activeInventorySQL
	gapArgs := []any{libraryToday()}
	if subFilter != "" {
		gapQuery += " AND s.id=?"
		gapArgs = append(gapArgs, subFilter)
	}
	if hasSeasonFilter {
		gapQuery += " AND e.season_number=?"
		gapArgs = append(gapArgs, seasonFilter)
	}
	if hasEpisodeFilter {
		gapQuery += " AND e.episode_number=?"
		gapArgs = append(gapArgs, episodeFilter)
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), gapQuery+" ORDER BY w.title,e.season_number,e.episode_number,s.id,e.id", gapArgs...)
	if err != nil {
		libraryReadError(w)
		return
	}
	searchable, total := 0, 0
	defer rows.Close()
	for rows.Next() {
		var subID, workID, title, epID, airDate, createdAt string
		var sn, en int
		var unverified, held bool
		if rows.Scan(&subID, &workID, &title, &epID, &sn, &en, &airDate, &createdAt, &held, &unverified) != nil {
			libraryReadError(w)
			return
		}
		group := "waiting"
		reason := "待盘搜检索并补齐"
		taskID := epID
		hasOrder := false
		requiresDecision := false
		canSearch := runtimeReady
		searches := make([]map[string]any, 0)
		if ss, ok := workSearches[workID]; ok && ss.Total > 0 {
			statusLabel := "缓存有效"
			if ss.Matched == 0 {
				group = "unavailable"
				reason = "盘搜已检索，暂未识别到匹配作品的资源"
				statusLabel = "无匹配"
			} else {
				reason = fmt.Sprintf("渠道返回 %d 条作品相关资源，尚未核对本集", ss.Matched)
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
		if ord, ok := epOrders[subID+"\x00"+epID]; ok {
			hasOrder = true
			taskID = ord.ID
			canSearch = runtimeReady && ord.Status == "waiting_resource" && ord.FailureCode != "unknown_remote"
			switch ord.Status {
			case "waiting_user":
				group = "review"
				requiresDecision = true
			case "queued", "running":
				group = "processing"
			case "failed":
				group = "unavailable"
				requiresDecision = true
			}
			if strings.TrimSpace(ord.FailureReason) != "" {
				reason = ord.FailureReason
			}
		}
		if blockedEpisodes[epID] {
			canSearch = false
			if !requiresDecision && group != "processing" {
				group = "review"
				reason = "已有获取任务待核实，暂不补搜"
			}
		}
		if unverified {
			canSearch = false
			if !requiresDecision {
				group = "review"
				reason = "库存待核实，暂不补搜"
			}
		}
		if held {
			group, reason = "protected", historicalGapReason
			canSearch = false
			requiresDecision = false
			// Preserve an actual order ID for local read-only evidence. Never
			// fabricate a task from the historical coordinate.
		}
		if !runtimeReady {
			canSearch = false
			if !held {
				reason = "任务状态暂无法核实"
			}
		}
		var searchTarget any
		if canSearch {
			searchTarget = gapTargetID(subID, epID)
		}
		if !canSearch && !hasOrder {
			taskID = ""
		}
		counts["all"]++
		counts[group]++
		if canSearch {
			searchable++
		}
		if filter != "all" && filter != group {
			continue
		}
		total++
		if total <= offset || len(items) >= limit {
			continue
		}
		row := map[string]any{
			"subscriptionId":   subID,
			"title":            title,
			"season":           sn,
			"episode":          en,
			"taskId":           emptyToNil(taskID),
			"searchTargetId":   searchTarget,
			"group":            group,
			"reason":           reason,
			"canSearch":        canSearch,
			"requiresDecision": requiresDecision,
			"firstSeenAt":      createdAt,
			"nextSearchAt":     nil,
			"airDate":          airDate,
			"searches":         searches,
		}
		if held {
			row["watchReason"] = "historical_transfer"
		}
		items = append(items, row)
	}
	if rows.Err() != nil {
		libraryReadError(w)
		return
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
		"total":            total,
		"inventoryBlocked": 0,
		"searchable":       searchable,
		"scope":            scope,
		"counts":           counts,
		"outcomes":         []any{},
	})
}

func (s *Server) handleV6SystemConnections(w http.ResponseWriter, _ *http.Request) {
	WriteJSON(w, http.StatusOK, map[string]any{
		"pan115":              s.loadCloudDrives(),
		"driveManagementMode": "deployment",
	})
}

func (s *Server) handleV6Dashboard(w http.ResponseWriter, r *http.Request) {
	var subsCount, worksCount, activeTasks, completedTasks, failedTasks, importedRecently, importedPreviously int
	now := time.Now().UTC()
	recentCutoff := now.AddDate(0, 0, -7).Format(time.RFC3339)
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM subscription WHERE status != 'archived'`).Scan(&subsCount)
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM media_work`).Scan(&worksCount)
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM media_asset WHERE status = 'active' AND created_at >= ?`, recentCutoff).Scan(&importedRecently)
		_ = s.store.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM media_asset WHERE status = 'active' AND created_at < ?`, recentCutoff).Scan(&importedPreviously)
	}
	if s.store != nil && s.store.Runtime != nil {
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(DISTINCT canonical_episode_id) FROM acquisition_order WHERE status IN ('queued','running','waiting_user') AND active_lock_key IS NOT NULL`).Scan(&activeTasks)
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status = 'succeeded'`).Scan(&completedTasks)
		_ = s.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status = 'failed'`).Scan(&failedTasks)
	}

	var nextRun any
	if s.store != nil && s.store.Core != nil {
		var bestKey string
		var bestAt time.Time
		for _, key := range []string{"subscription.reconcile", "resource.refresh"} {
			sched := orchestrator.Schedule{Enabled: key == "subscription.reconcile", Cron: "*/15 * * * *"}
			var raw string
			err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT value_json FROM app_config WHERE section='operation_schedule' AND key=?`, key).Scan(&raw)
			if err == nil {
				if json.Unmarshal([]byte(raw), &sched) != nil {
					continue
				}
			} else if !errors.Is(err, sql.ErrNoRows) {
				continue
			}
			if !sched.Enabled {
				continue
			}
			at, nErr := orchestrator.NextRun(sched.Cron, now)
			if nErr != nil || at.IsZero() {
				continue
			}
			if bestAt.IsZero() || at.Before(bestAt) {
				bestAt = at
				bestKey = key
			}
		}
		if !bestAt.IsZero() {
			nextRun = map[string]any{"id": bestKey, "at": bestAt.UTC().Format(time.RFC3339)}
		}
	}

	enrichOrders := func(query string) []map[string]any {
		out := make([]map[string]any, 0)
		if s.store == nil || s.store.Runtime == nil {
			return out
		}
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), query)
		if err != nil {
			return out
		}
		type ordRow struct{ id, workID, epID, state, updatedAt string }
		var list []ordRow
		for rows.Next() {
			var it ordRow
			if rows.Scan(&it.id, &it.workID, &it.epID, &it.state, &it.updatedAt) == nil {
				list = append(list, it)
			}
		}
		rows.Close()
		for _, it := range list {
			title := it.workID
			var season, episode any
			if s.store.Core != nil {
				_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT title FROM media_work WHERE id=?`, it.workID).Scan(&title)
				var sn, ep int
				if s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT season_number, episode_number FROM media_episode WHERE id=?`, it.epID).Scan(&sn, &ep) == nil {
					season = sn
					episode = ep
				}
			}
			row := map[string]any{
				"id":        it.id,
				"title":     title,
				"season":    season,
				"episode":   episode,
				"state":     it.state,
				"updatedAt": it.updatedAt,
			}
			if it.state == "succeeded" {
				row["completedAt"] = it.updatedAt
			}
			out = append(out, row)
		}
		return out
	}
	recentImported := enrichOrders(`SELECT id, work_id, COALESCE(canonical_episode_id, ''), status, updated_at FROM acquisition_order WHERE status = 'succeeded' AND stage = 'deliver' ORDER BY updated_at DESC LIMIT 5`)
	recentFailed := enrichOrders(`SELECT id, work_id, COALESCE(canonical_episode_id, ''), status, updated_at FROM acquisition_order WHERE status IN ('failed','waiting_user') ORDER BY updated_at DESC LIMIT 5`)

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
	if client := s.getPansouClient(); client != nil && client.BaseURL() != "" {
		pansouConn["configured"] = true
		pansouConn["lastCheckedAt"] = time.Now().UTC().Format(time.RFC3339)
		probeCtx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		info, err := s.sourceRuntime().ProbePanSou(probeCtx, client)
		cancel()
		if err == nil {
			pansouConn["healthy"] = true
			pansouConn["ready"] = true
			pansouConn["authEnabled"] = info.AuthEnabled
			pansouConn["pluginCount"] = info.PluginCount
			pansouConn["channelCount"] = info.ChannelCount
		} else {
			if errors.Is(err, orchestrator.ErrSourceProtection) {
				pansouConn["errorCode"] = "source_protected"
			} else if errors.Is(err, orchestrator.ErrSourceBusy) {
				pansouConn["errorCode"] = "source_busy"
			} else {
				pansouConn["errorCode"] = "unreachable"
			}
		}
	}
	tmdbConfigured := s.getTMDBClient() != nil
	tgConfigured := s.telegramConfigured()
	tgReady := s.telegramUserClient().State().LoggedIn

	drives := s.loadCloudDrives()
	WriteJSON(w, http.StatusOK, map[string]any{
		"connections": map[string]any{
			"inventory": map[string]any{"configured": true, "ready": true, "status": "ok"},
			"pan115":    drives,
			"pansou":    pansouConn,
			"tmdb":      map[string]any{"configured": tmdbConfigured, "ready": tmdbConfigured},
			"telegram":  map[string]any{"configured": tgConfigured, "ready": tgReady},
		},
		"stats": map[string]any{
			"subscriptions":      subsCount,
			"libraryItems":       worksCount,
			"activeTasks":        activeTasks,
			"completedTasks":     completedTasks,
			"failedTasks":        failedTasks,
			"importedRecently":   importedRecently,
			"importedPreviously": importedPreviously,
		},
		"nextRun":        nextRun,
		"recentImported": recentImported,
		"recentFailed":   recentFailed,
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

	query := "WITH " + catalogViews + `
		SELECT s.id, w.title, w.original_title, w.primary_tmdb_id, s.season_number,
		       w.media_type, s.status, w.poster_path, COALESCE(s.quality_policy_json, '{}'),
		       COALESCE(s.source_pref_json, '{}'), s.created_at, s.updated_at,
  (SELECT count(*) FROM subscription_display_episodes e WHERE e.work_id=s.work_id AND ` + visibleToSub + ` AND
   (w.media_type='movie' OR (` + matchesScopeSQL + `)) AND ` + pipeline.EligibleAirDateSQL + ` AND NOT ` + activeInventorySQL + `)
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		` + where + `
		ORDER BY s.created_at DESC
	`

	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), query, libraryToday())
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	defer rows.Close()

	for rows.Next() {
		var id, title, origTitle, mediaType, status, posterPath, qualityJSON, sourceJSON, createdAt, updatedAt string
		var tmdbID, missingCount int
		var season sql.NullInt64
		if err := rows.Scan(&id, &title, &origTitle, &tmdbID, &season, &mediaType, &status, &posterPath, &qualityJSON, &sourceJSON, &createdAt, &updatedAt, &missingCount); err != nil {
			libraryReadError(w)
			return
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
			"category":        subscriptionCategory(qualityJSON),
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
			"missingCount":    missingCount,
			"createdAt":       createdAt,
			"updatedAt":       updatedAt,
		})
	}
	if rows.Err() != nil {
		libraryReadError(w)
		return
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

	var prefs subQualityPolicy
	_ = json.Unmarshal([]byte(qualityJSON), &prefs)
	episodeOrderMap := make(map[string]map[string]any)
	tasksList := make([]map[string]any, 0)
	activeTaskCount := 0
	if s.store.Runtime != nil {
		oRows, oErr := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, canonical_episode_id, stage, status, selected_resource_id, failure_code, failure_reason, retry_count, created_at, updated_at
			FROM acquisition_order
			WHERE work_id = ? AND trigger_ref_id=?
			ORDER BY updated_at DESC,rowid DESC
		`, workID, subID)
		if oErr == nil {
			defer oRows.Close()
			for oRows.Next() {
				var oid, epID, stg, st, selRes, fCode, fReason, cAt, uAt string
				var rCnt int
				if oRows.Scan(&oid, &epID, &stg, &st, &selRes, &fCode, &fReason, &rCnt, &cAt, &uAt) == nil {
					tObj := map[string]any{
						"id":                 oid,
						"canonicalEpisodeId": epID,
						"stage":              stg,
						"state":              st,
						"status":             st,
						"selectedResourceId": emptyToNil(selRes),
						"failureCode":        emptyToNil(fCode),
						"failureReason":      emptyToNil(fReason),
						"retryCount":         rCnt,
						"createdAt":          cAt,
						"updatedAt":          uAt,
					}
					tasksList = append(tasksList, tObj)
					if _, exists := episodeOrderMap[epID]; !exists && st != "cancelled" {
						episodeOrderMap[epID] = tObj
					}
				}
			}
		}
	}

	activeSubscription := status == "active"
	episodes := make([]map[string]any, 0)
	presentCount := 0
	missingCount := 0
	expectedCount := 0
	inventoryState, inventoryScans := s.subscriptionInventory(r.Context())
	epRows, qErr := s.store.Core.ReadDB().QueryContext(r.Context(), `WITH `+catalogViews+` SELECT e.id,e.season_number,e.episode_number,e.title,e.air_date,
 CASE WHEN NOT coalesce(`+validAirDateSQL+`,0) THEN 'unknown' WHEN e.air_date<=? THEN 'due' ELSE 'scheduled' END,
 EXISTS(SELECT 1 FROM media_asset a JOIN inventory_asset f ON f.asset_id=a.id AND f.path=a.strm_path WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='active' AND f.state='present' AND f.scan_id IN (SELECT value FROM json_each(?))),
 `+activeInventorySQL+`,EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='unverified'), `+pipeline.HistoricalHoldSQL+`
 FROM subscription s JOIN subscription_display_episodes e ON e.work_id=s.work_id AND `+visibleToSub+`
 WHERE s.id=? AND (?='movie' OR (`+matchesScopeSQL+`)) ORDER BY e.season_number,e.episode_number`, libraryToday(), inventoryScans, id, mediaType)
	if qErr != nil {
		libraryReadError(w)
		return
	}
	defer epRows.Close()
	for epRows.Next() {
		var epID, epTitle, airDate, airState string
		var sn, en int
		var present, registered, unverified, held bool
		if err := epRows.Scan(&epID, &sn, &en, &epTitle, &airDate, &airState, &present, &registered, &unverified, &held); err != nil {
			libraryReadError(w)
			return
		}
		status, inv := "missing", "missing"
		if present {
			presentCount++
			status, inv = "completed", "present"
		} else if unverified || registered {
			status, inv = "unverified", "unverified"
		} else if inventoryState != "current" {
			status, inv = "unverified", "unknown"
		} else if airState == "scheduled" {
			status = "not_aired"
		} else if airState == "unknown" {
			status = "air_date_unknown"
		}
		if airState == "due" {
			expectedCount++
			if inv == "missing" {
				missingCount++
			}
		}
		var taskIDVal any
		if ord, ok := episodeOrderMap[epID]; ok && !registered {
			taskIDVal = ord["id"]
			if st, _ := ord["status"].(string); st != "" {
				status = st
				if activeSubscription && ((!unverified && !held) || ord["failureCode"] == "unknown_remote") && (st == "queued" || st == "running" || st == "waiting_user" || st == "waiting_resource") {
					activeTaskCount++
				}
			}
		}
		row := map[string]any{"season": sn, "episode": en, "title": epTitle, "airDate": airDate, "aired": airState == "due", "airState": airState, "inventoryState": inv, "status": status, "taskId": taskIDVal}
		// Carry the persisted hold, not a guess based on a synthetic ID or a missing date.
		// Preserve the actual task status and inventory fact independently of the hold.
		if held && !registered && airState == "due" {
			row["watchReason"] = "historical_transfer"
			row["functionLabel"] = historicalGapReason
		}
		episodes = append(episodes, row)
	}
	if epRows.Err() != nil {
		libraryReadError(w)
		return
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

	result := map[string]any{
		"id":              id,
		"workId":          workID,
		"title":           title,
		"originalTitle":   origTitle,
		"tmdbId":          tmdbID,
		"season":          seasonVal,
		"category":        subscriptionCategory(qualityJSON),
		"startEpisode":    startEp,
		"preferredSource": prefSrc,
		"resolution":      res,
		"quality":         qual,
		"kind":            mediaType,
		"enabled":         status == "active",
		"status":          status,
		"archivedAt":      archivedAtValue(status, updatedAt),
		"inventoryState":  inventoryState,
		"posterURL":       formatPosterURL(posterPath),
		"episodes":        episodes,
		"tasks":           tasksList,
		"presentCount":    presentCount,
		"expectedCount":   expectedCount,
		"syncEpisodes":    prefs.SyncEpisodes,
		"taskCount":       len(episodes),
		"activeTaskCount": activeTaskCount,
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
	}
	if mediaType == "tv" && status == "active" && s.effectiveConfig.Bool("observeSubscriptionAiring") {
		view, err := airing.Read(r.Context(), s.store.Core.ReadDB(), id, time.Now())
		if err != nil {
			view = airing.View{State: "unknown", Unregistered: []airing.Gap{}}
		}
		result["airingObservation"] = view
	}
	WriteJSON(w, http.StatusOK, result)
}

func (s *Server) syncSubscriptionEpisodes(ctx context.Context, subID, mediaType string, tmdbID int, season *int, fallbackReleaseDate ...string) int {
	if s.store == nil || s.store.Core == nil || tmdbID <= 0 {
		return 0
	}
	workID := fmt.Sprintf("%s:%d", mediaType, tmdbID)
	now := time.Now().UTC().Format(time.RFC3339)
	syncCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()

	if mediaType == "movie" {
		var releaseDate, title, origTitle, posterPath string
		var yearVal any
		if client := s.getTMDBClient(); client != nil {
			if md, err := client.MovieDetails(syncCtx, tmdbID, false); err == nil && md.ID == tmdbID {
				releaseDate = md.ReleaseDate
				title = md.Title
				origTitle = md.OriginalTitle
				posterPath = md.PosterPath
				yearVal = yearFromDate(md.ReleaseDate)
			}
		}
		if strings.TrimSpace(releaseDate) == "" && len(fallbackReleaseDate) > 0 {
			releaseDate = strings.TrimSpace(fallbackReleaseDate[0])
			if yearVal == nil {
				yearVal = yearFromDate(releaseDate)
			}
		}
		epID := fmt.Sprintf("movie:%d:S00E00", tmdbID)
		err := s.store.Core.Write(syncCtx, func(wctx context.Context, tx *sql.Tx) error {
			if posterPath != "" || yearVal != nil {
				_, err := tx.ExecContext(wctx, `
					UPDATE media_work SET
						poster_path = CASE WHEN poster_path = '' THEN ? ELSE poster_path END,
						original_title = CASE WHEN original_title = '' THEN ? ELSE original_title END,
						year = COALESCE(year, ?),
						updated_at = ?
					WHERE id = ?`, posterPath, origTitle, yearVal, now, workID)
				if err != nil {
					return err
				}
			}
			_, err := tx.ExecContext(wctx, `
				INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
				VALUES (?, ?, 0, 0, ?, ?)
				ON CONFLICT(id) DO UPDATE SET
					air_date = CASE WHEN media_episode.air_date = '' THEN excluded.air_date ELSE media_episode.air_date END,
					title = CASE WHEN excluded.title != '' THEN excluded.title ELSE media_episode.title END
			`, epID, workID, releaseDate, title)
			return err
		})
		if err != nil {
			s.logEvent("ERROR", "subscriptions", "电影资料保存失败")
			return 0
		}
		return 1
	}
	client := s.getTMDBClient()
	if client == nil {
		return 0
	}
	n, err := airing.RefreshSubscription(syncCtx, s.store.Core, client, subID, tmdbID, season)
	if err != nil {
		s.logEvent("WARNING", "subscriptions", "未能核实订阅分集，保留已有记录")
	}
	return n
}

func (s *Server) ensureSubscriptionEpisodes(ctx context.Context, subID string) {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(subID) == "" {
		return
	}
	var workID, mediaType string
	var tmdbID int
	var season sql.NullInt64
	if err := s.store.Core.ReadDB().QueryRowContext(ctx, `
		SELECT s.work_id, w.media_type, w.primary_tmdb_id, s.season_number
		FROM subscription s JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ? AND s.status='active'
	`, subID).Scan(&workID, &mediaType, &tmdbID, &season); err != nil {
		return
	}
	var snPtr *int
	if season.Valid && season.Int64 > 0 {
		v := int(season.Int64)
		snPtr = &v
	}
	s.syncSubscriptionEpisodes(ctx, subID, mediaType, tmdbID, snPtr)
}

func validMediaCategory(category string) bool {
	switch category {
	case "", "电影", "剧集", "动漫", "综艺":
		return true
	}
	return false
}

func subscriptionCategory(raw string) any {
	var policy subQualityPolicy
	if json.Unmarshal([]byte(raw), &policy) == nil && validMediaCategory(policy.Category) {
		return emptyToNil(policy.Category)
	}
	return nil
}

var errSubscriptionExists = errors.New("已有订阅")

func (s *Server) handleV6SubscriptionCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		FutureOnly      bool   `json:"futureOnly"`
		SyncEpisodes    bool   `json:"syncEpisodes"`
		Title           string `json:"title"`
		Category        string `json:"category"`
		FirstAirDate    string `json:"firstAirDate"`
		ReleaseDate     string `json:"releaseDate"`
		OriginalTitle   string `json:"originalTitle"`
		TMDBID          int    `json:"tmdbId"`
		Season          *int   `json:"season"`
		StartEpisode    int    `json:"startEpisode"`
		PreferredSource string `json:"preferredSource"`
		Quality         string `json:"quality"`
		Kind            string `json:"kind"`
		PosterPath      string `json:"posterPath"`
		Resolution      string `json:"resolution"`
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
	startEp := req.StartEpisode
	if startEp < 1 {
		startEp = 1
	}
	if !validMediaCategory(req.Category) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "媒体分类无效"})
		return
	}
	date := req.FirstAirDate
	if mediaType == "movie" {
		date = req.ReleaseDate
	}
	if req.Season != nil && *req.Season < 1 {
		WriteJSON(w, 400, map[string]string{"detail": "请选择有效季度"})
		return
	}
	if req.FutureOnly {
		if mediaType != "tv" || req.Season == nil {
			WriteJSON(w, 400, map[string]string{"detail": "仅追后续需要指定季"})
			return
		}
		if s.rangePreview(r.Context(), req.TMDBID, *req.Season, 1)["followFromEpisode"] != startEp {
			WriteJSON(w, 409, map[string]string{"detail": "播期已变化或未核实，请重新预览"})
			return
		}
	}
	policyBytes, _ := json.Marshal(map[string]any{
		"syncEpisodes":  req.SyncEpisodes && mediaType == "tv",
		"category":      req.Category,
		"resolution":    req.Resolution,
		"quality":       req.Quality,
		"start_episode": startEp,
	})
	sourceBytes, _ := json.Marshal(map[string]any{
		"preferredSource": req.PreferredSource,
	})

	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx,
			`INSERT OR IGNORE INTO media_work (id, media_type, primary_tmdb_id, title, original_title, poster_path, year, updated_at)
			 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
			workID, mediaType, req.TMDBID, strings.TrimSpace(req.Title), req.OriginalTitle, req.PosterPath, yearFromDate(date), now,
		); err != nil {
			return err
		}
		var seasonVal any
		if req.Season != nil && *req.Season > 0 {
			seasonVal = *req.Season
		}
		var other string
		if e := tx.QueryRowContext(ctx, `SELECT id FROM subscription WHERE work_id=? AND (season_number IS ? OR (status!='archived' AND (season_number IS NULL OR ? IS NULL))) LIMIT 1`, workID, seasonVal, seasonVal).Scan(&other); e == nil {
			return errSubscriptionExists
		} else if !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		_, err := tx.ExecContext(ctx,
			`INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, auto_upgrade, created_at, updated_at)
			 VALUES (?, ?, ?, 'active', ?, ?, 0, ?, ?)`,
			subID, workID, seasonVal, string(policyBytes), string(sourceBytes), now, now,
		)
		return err
	})
	if errors.Is(err, errSubscriptionExists) {
		WriteJSON(w, 409, map[string]string{"detail": "这个范围已有订阅，请查看或恢复原订阅"})
		return
	}
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "无法保存订阅"})
		return
	}
	s.syncSubscriptionEpisodes(r.Context(), subID, mediaType, req.TMDBID, req.Season, date)

	var jobID any
	if !strings.HasSuffix(r.URL.Path, "/create-only") && s.orch != nil {
		if id, jErr := s.orch.EnqueueReconcile(r.Context(), subID, jobcenter.LaneExpress, "create"); jErr == nil && id != "" {
			jobID = id
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"id":        subID,
		"title":     strings.TrimSpace(req.Title),
		"category":  subscriptionCategory(string(policyBytes)),
		"tmdbId":    req.TMDBID,
		"season":    req.Season,
		"kind":      mediaType,
		"enabled":   true,
		"status":    "active",
		"restored":  false,
		"jobId":     jobID,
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

func (s *Server) handleV6JobsSummary(w http.ResponseWriter, r *http.Request) {
	counts := newJobCounts()
	functions := map[string]map[string]int{}
	for group := range jobKindsByFunction {
		functions[group] = newJobCounts()
	}
	if s.store == nil || s.store.Runtime == nil {
		jobReadError(w)
		return
	}
	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `SELECT job_kind, status, `+reconcileSearchSQL+` AS reconcile_search, COUNT(*) FROM job_run WHERE `+visibleJobHistory+` GROUP BY job_kind, status, reconcile_search`)
	if err != nil {
		jobReadError(w)
		return
	}
	defer rows.Close()
	for rows.Next() {
		var kind, st string
		var n int
		var reconcileSearch bool
		if err := rows.Scan(&kind, &st, &reconcileSearch, &n); err != nil {
			jobReadError(w)
			return
		}
		counts[st] += n
		functions[jobFunction(kind, reconcileSearch)][st] += n
	}
	if rows.Err() != nil {
		jobReadError(w)
		return
	}
	counts["active"] = counts["queued"] + counts["running"]
	counts["attention"] = counts["failed"]
	for _, fn := range functions {
		fn["active"] = fn["queued"] + fn["running"]
		fn["attention"] = fn["failed"]
	}
	WriteJSON(w, 200, map[string]any{"counts": counts, "functions": functions, "clearableCount": counts["succeeded"] + counts["cancelled"], "clearableFailedCount": counts["failed"], "decisionInbox": true, "decisionDeepLinks": true})
}

func formatV6JobRow(id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt string, reconcileSearch bool) map[string]any {
	var payload map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &payload)

	module := "system"
	title := kind
	summary := ""
	source := "manual"
	if payload != nil {
		if src, ok := payload["source"].(string); ok && src != "" {
			source = src
		}
	}
	switch kind {
	case "resource_refresh":
		module, title = "resources", "资源刷新"
		summary, _ = payload["summary"].(string)
	case "player_subscription_change":
		module, title = "subscriptions", "播放器订阅变更"
		summary, _ = payload["summary"].(string)
	case "subscription_reconcile", "resource_refresh_item":
		module = "subscriptions"
		label := "订阅对账"
		if source == "prewarm" || kind == "resource_refresh_item" {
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
				if rs, ok := payload["source_results"].([]any); ok && len(rs) > 0 && pansouHits == 0 {
					matched, _ := payload["matched_hits"].(float64)
					summary += fmt.Sprintf(" · 识别命中 %d 条", int(matched))
				} else if hasHits && (pansouHits > 0 || source == "prewarm") {
					matched, _ := payload["matched_hits"].(float64)
					blocked, _ := payload["blocked_hits"].(float64)
					summary += fmt.Sprintf(" · 盘搜 %d 条（命中 %d，拦截 %d）", int(pansouHits), int(matched), int(blocked))
				}
				if shadow, _ := payload["shadow_mode"].(bool); shadow {
					summary += "（影子只读）"
				}
			}
		}
	case "telegram_sync", "telegram_index_recent":
		module = "resources"
		if kind == "telegram_sync" {
			title = "Telegram 频道同步"
			if name, _ := payload["title"].(string); name != "" {
				title += " · " + name
			}
			summary, _ = payload["summary"].(string)
		} else {
			title = "Telegram 近期索引"
			if n, ok := payload["processedCount"].(float64); ok {
				added, _ := payload["uniqueResourceCount"].(float64)
				summary = fmt.Sprintf("已读 %d 条消息，新增 %d 条资源", int(n), int(added))
			}
		}
		if status == "failed" && lastErr != "" {
			summary = lastErr
		}
	case "library_scan":
		module = "library"
		title = "媒体库巡检"
		if payload != nil {
			if works, ok := payload["works"].(float64); ok {
				assets, _ := payload["assets"].(float64)
				summary = fmt.Sprintf("%d 部作品 · %d 条活跃资产", int(works), int(assets))
			}
		}
	case "telegram_access_codes_backfill":
		module, title = "resources", "回填 Telegram 提取码"
	case "telegram_access_codes_reconcile":
		module, title = "resources", "复核 Telegram 提取码"
	case "confirm_file":
		module = "subscriptions"
		title = "核验原文件并入库"
	case "pack_scan":
		module = "subscriptions"
		title = "扫描分享文件"
	case "pack_delivery":
		module = "subscriptions"
		title = "转存已确认文件"
	case "temp_import_group_action":
		module, title = "library", "人工入库 · 指定文件"
	case "temp_import_run":
		module = "library"
		title = "人工入库"
	case "episode_identity_sync":
		module, title = "system", "同步编号资料"
		summary, _ = payload["summary"].(string)
	case "library_scrape":
		module = "library"
		title = "更新 TMDB 资料"
	case "temp_organize_preview":
		module = "system"
		title = "整理 115 临时目录（预演）"
		if payload != nil {
			if sText, ok := payload["summary"].(string); ok {
				summary = sText
			}
		}
	case "strm_generate_preview":
		module = "system"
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
		"function":  jobFunction(kind, reconcileSearch),
		"kind":      kind,
		"title":     title,
		"state":     status,
		"lane":      lane,
		"source":    source,
		"summary":   summary,
		"lastError": lastErrVal, "canCancel": kind == "pack_scan" && (status == "queued" || status == "running"), "canRetry": status == "failed" && (kind == "pack_scan" || kind == "library_scrape"),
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
	s.ensureSubscriptionEpisodes(r.Context(), subID)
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
	s.ensureSubscriptionEpisodes(r.Context(), subID)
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

func (s *Server) handleV6JobDetail(w http.ResponseWriter, r *http.Request) {
	row, err := s.readTrackedJob(r.Context(), strings.TrimSpace(r.PathValue("id")), true)
	if errors.Is(err, sql.ErrNoRows) {
		WriteJSON(w, 404, map[string]string{"detail": "作业不存在"})
		return
	}
	if err != nil {
		jobReadError(w)
		return
	}
	WriteJSON(w, 200, row)
}

func (s *Server) handleV6JobsClearCompleted(w http.ResponseWriter, r *http.Request) {
	s.hideTerminalJobHistory(w, r, false)
}

func resourceState(state string) string {
	switch state {
	case "available":
		return "ok"
	case "suspected":
		return "suspected_invalid"
	}
	return state
}
func transferTypeForLink(linkType string) string {
	if linkType == "pan115_share" {
		return "share"
	}
	return checkerType(linkType)
}
func checkerType(linkType string) string {
	switch linkType {
	case "magnet":
		return "magnet"
	case "ed2k":
		return "ed2k"
	default:
		return "115"
	}
}

// A verified work projection and its identical raw Telegram resource are
// separate durable rows but not two choices in the global catalog. Hide only
// the exact metadata duplicate. IDs and detail endpoints remain addressable.
const resourceGlobalProjection = `NOT (discovered_resource.provider='telegram' AND discovered_resource.work_id='' AND EXISTS(
    SELECT 1 FROM discovered_resource p
    WHERE p.work_id!='' AND p.provider=discovered_resource.provider AND p.source_name=discovered_resource.source_name
      AND p.share_url=discovered_resource.share_url AND p.access_code=discovered_resource.access_code
      AND p.title=discovered_resource.title AND p.link_type=discovered_resource.link_type
      AND p.link_state=discovered_resource.link_state AND p.matched=1 AND p.blocked=0
 ))`

func (s *Server) loadResourceStatsSummary(ctx context.Context) map[string]any {
	var total, available, unchecked, suspected, invalid int
	var latestAt any
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `SELECT `+resourcehealth.StateExpr+`, COUNT(*) FROM discovered_resource WHERE `+resourceGlobalProjection+` GROUP BY 1`)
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
		if s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT MAX(updated_at) FROM discovered_resource WHERE `+resourceGlobalProjection).Scan(&maxTS) == nil && maxTS.Valid {
			latestAt = maxTS.String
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
	cursor := r.URL.Query().Get("cursor")
	if cursor == "" {
		cursor = r.URL.Query().Get("offset")
	}
	if cursor != "" {
		n, err := strconv.ParseUint(cursor, 10, 31)
		if err != nil {
			WriteJSON(w, 400, map[string]string{"detail": "资源分页位置无效"})
			return
		}
		offset = int(n)
	}
	switch linkState {
	case "ok":
		linkState = "available"
	case "suspected_invalid":
		linkState = "suspected"
	}
	where := "WHERE 1=1"
	if workIDFilter == "" {
		where += " AND " + resourceGlobalProjection
	}
	args := make([]any, 0)
	if q != "" {
		where += " AND (title LIKE ? OR work_title LIKE ? OR share_url LIKE ?)"
		pat := "%" + q + "%"
		args = append(args, pat, pat, pat)
	}
	if transferType == "magnet" || transferType == "ed2k" {
		where += " AND link_type = ?"
		args = append(args, transferType)
	} else if transferType == "share" || transferType == "115" || transferType == "pan115_share" {
		where += " AND link_type = 'pan115_share'"
	}
	if provider != "" && provider != "all" {
		where += " AND provider = ?"
		args = append(args, provider)
	}
	if linkState != "" && linkState != "all" {
		where += " AND " + resourcehealth.StateExpr + " = ?"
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
		       matched, blocked, resolve_reason, coverage_label, `+resourcehealth.StateExpr+`, published_at, updated_at
		FROM discovered_resource `+where+`
		ORDER BY matched DESC, blocked ASC, updated_at DESC, id ASC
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
				"linkState":          resourceState(state),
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
					"workId": id, "mediaKind": mediaType,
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
		       matched, blocked, resolve_reason, coverage_label, `+resourcehealth.StateExpr+`, published_at, checked_at, updated_at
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
		var tmdbID int
		if s.store.Core != nil {
			_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT media_type,primary_tmdb_id,title FROM media_work WHERE id=?", workID).Scan(&structuredKind, &tmdbID, &workTitle)
		}
		match := "automatic"
		if reason == "manual_binding" {
			match = "confirmed"
		}
		mediaBindings = append(mediaBindings, map[string]any{
			"id": workID, "matchState": match, "media": map[string]any{"id": workID, "title": workTitle, "mediaKind": structuredKind, "tmdbId": tmdbID},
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
			"id": id, "resultCode": resourceState(state), "createdAt": checkedAt, "checkedAt": checkedAt,
			"state":    state,
			"provider": "pansou",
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
		"linkState":           resourceState(state),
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

	// Read optional persisted manual episode resolution override.
	savedRev := 1
	savedMode := "auto"
	var savedVariant any
	var savedSourceTMDB any
	savedStatus := ""
	var savedTargets []map[string]any
	var pMode, pVariant, pTargetsJSON, pStatus string
	var pSourceTMDB sql.NullInt64
	if pErr := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT mode, COALESCE(variant_id, ''), source_tmdb_id, COALESCE(targets_json, '[]'), status, revision
		FROM resource_episode_resolution WHERE resource_id = ?
	`, resID).Scan(&pMode, &pVariant, &pSourceTMDB, &pTargetsJSON, &pStatus, &savedRev); pErr == nil {
		if pMode != "" {
			savedMode = pMode
		}
		if pVariant != "" {
			savedVariant = pVariant
		}
		if pSourceTMDB.Valid {
			savedSourceTMDB = int(pSourceTMDB.Int64)
		}
		savedStatus = pStatus
		_ = json.Unmarshal([]byte(pTargetsJSON), &savedTargets)
	}

	selectedMode := savedMode
	selectedVariant := savedVariant
	selectedSourceTMDB := savedSourceTMDB
	if pm := strings.TrimSpace(r.URL.Query().Get("previewMode")); pm != "" {
		selectedMode = pm
		if pv := strings.TrimSpace(r.URL.Query().Get("previewVariantId")); pv != "" {
			selectedVariant = pv
		} else {
			selectedVariant = nil
		}
		if ps := strings.TrimSpace(r.URL.Query().Get("previewSourceTmdbId")); ps != "" {
			if n, convErr := strconv.Atoi(ps); convErr == nil {
				selectedSourceTMDB = n
			}
		} else {
			selectedSourceTMDB = nil
		}
	}

	var sn, ep int
	if _, scanErr := fmt.Sscanf(strings.ToUpper(strings.TrimSpace(cov)), "S%dE%d", &sn, &ep); scanErr == nil && ep > 0 {
		status := "ambiguous"
		if blocked == 1 {
			status = "excluded"
		} else if matched == 1 {
			status = "resolved"
		}
		if savedStatus != "" {
			status = savedStatus
		}
		if reason == "" {
			reason = status
		}
		var primaryTMDB any
		var targets []map[string]any
		if len(savedTargets) > 0 {
			targets = savedTargets
			if tmdbID > 0 {
				primaryTMDB = tmdbID
			}
		} else if tmdbID > 0 {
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
			"revision":        savedRev,
			"pendingDecision": nil,
			"selected": map[string]any{
				"mode":         selectedMode,
				"sourceTmdbId": selectedSourceTMDB,
				"variantId":    selectedVariant,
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

func (s *Server) handleV6ResourceEpisodeResolutionPut(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子模式或运行库未就绪，不可修改剧集编号"})
		return
	}
	resID := strings.TrimSpace(r.PathValue("id"))
	var req struct {
		StatementID      string `json:"statementId"`
		OriginID         string `json:"originId"`
		Episodes         []int  `json:"episodes"`
		ExpectedRevision int    `json:"expectedRevision"`
		Mode             string `json:"mode"`
		VariantID        *string `json:"variantId"`
		SourceTMDBID     *int   `json:"sourceTmdbId"`
		ExpectedTargets  []struct {
			DeclaredEpisode int    `json:"declaredEpisode"`
			EpisodeID       string `json:"episodeId"`
			Output          *struct {
				TMDBID  int `json:"tmdbId"`
				Season  int `json:"season"`
				Episode int `json:"episode"`
			} `json:"output"`
		} `json:"expectedTargets"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "编号参数格式无效"})
		return
	}
	validModes := map[string]bool{"auto": true, "native": true, "continuous": true, "seasonal": true}
	if !validModes[req.Mode] || len(req.Episodes) == 0 || req.StatementID != "stmt_"+resID {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "编号确认参数不完整或声明不匹配"})
		return
	}

	var notFound, conflict bool
	nextRev := 0
	now := time.Now().UTC().Format(time.RFC3339)
	variant := ""
	if req.VariantID != nil {
		variant = strings.TrimSpace(*req.VariantID)
	}
	var srcTMDB any
	if req.SourceTMDBID != nil {
		srcTMDB = *req.SourceTMDBID
	}
	targetRows := make([]map[string]any, 0, len(req.ExpectedTargets))
	for _, t := range req.ExpectedTargets {
		row := map[string]any{"episodeId": t.EpisodeID}
		if t.Output != nil {
			coord := map[string]any{"season": t.Output.Season, "episode": t.Output.Episode}
			row["output"] = map[string]any{"tmdbId": t.Output.TMDBID, "season": t.Output.Season, "episode": t.Output.Episode}
			row["continuous"] = []map[string]any{coord}
			row["seasonal"] = []map[string]any{coord}
		}
		targetRows = append(targetRows, row)
	}
	targetsJSON, _ := json.Marshal(targetRows)

	err := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		var exists string
		if qErr := tx.QueryRowContext(c, `SELECT id FROM discovered_resource WHERE id = ?`, resID).Scan(&exists); errors.Is(qErr, sql.ErrNoRows) {
			notFound = true
			return nil
		} else if qErr != nil {
			return qErr
		}
		curRev := 1
		qErr := tx.QueryRowContext(c, `SELECT revision FROM resource_episode_resolution WHERE resource_id = ?`, resID).Scan(&curRev)
		if qErr != nil && !errors.Is(qErr, sql.ErrNoRows) {
			return qErr
		}
		if req.ExpectedRevision != curRev {
			conflict = true
			return nil
		}
		nextRev = curRev + 1
		if _, uErr := tx.ExecContext(c, `
			INSERT INTO resource_episode_resolution(resource_id, statement_id, origin_id, mode, variant_id, source_tmdb_id, targets_json, revision, status, updated_at)
			VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'resolved', ?)
			ON CONFLICT(resource_id) DO UPDATE SET
				statement_id = excluded.statement_id,
				origin_id = excluded.origin_id,
				mode = excluded.mode,
				variant_id = excluded.variant_id,
				source_tmdb_id = excluded.source_tmdb_id,
				targets_json = excluded.targets_json,
				revision = excluded.revision,
				status = 'resolved',
				updated_at = excluded.updated_at
		`, resID, req.StatementID, req.OriginID, req.Mode, variant, srcTMDB, string(targetsJSON), nextRev, now); uErr != nil {
			return uErr
		}
		if len(req.ExpectedTargets) == 1 && req.ExpectedTargets[0].Output != nil && req.ExpectedTargets[0].Output.Episode > 0 {
			out := req.ExpectedTargets[0].Output
			cov := fmt.Sprintf("S%02dE%02d", out.Season, out.Episode)
			if _, uErr := tx.ExecContext(c, `
				UPDATE discovered_resource
				SET coverage_label = ?, matched = 1, resolve_reason = 'manual_resolution', updated_at = ?
				WHERE id = ?
			`, cov, now, resID); uErr != nil {
				return uErr
			}
		}
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": "保存剧集编号确认失败"})
		return
	}
	if notFound {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资源不存在"})
		return
	}
	if conflict {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "编号版本已变化，请刷新后重试"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"statementId": req.StatementID,
		"revision":    nextRev,
		"status":      "resolved",
	})
}

func (s *Server) handleV6ResourcesCheck(w http.ResponseWriter, r *http.Request) {
	client := s.getPansouClient()
	if client == nil || s.store == nil || s.store.Runtime == nil {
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
			`SELECT id, share_url, link_type FROM discovered_resource WHERE `+resourcehealth.StateExpr+` = 'unchecked' ORDER BY matched DESC, updated_at DESC LIMIT ?`,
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
		if _, seen := urlToID[t.URL]; seen {
			continue
		}
		checkReq = append(checkReq, map[string]string{"url": t.URL, "type": checkerType(t.Type)})
		urlToID[t.URL] = t.ID
	}

	var version *resourcehealth.Version
	if strings.HasSuffix(r.URL.Path, "/recheck-permanent") {
		if len(ids) != 1 || len(targets) != 1 {
			WriteJSON(w, 400, map[string]string{"detail": "请选择一个失效资源"})
			return
		}
		v, e := resourcehealth.Snapshot(r.Context(), s.store.Runtime.ReadDB(), targets[0].URL)
		if e != nil {
			WriteJSON(w, 503, map[string]string{"detail": "无法核对链接失效记录"})
			return
		}
		version = &v
	}
	ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
	defer cancel()
	results, err := s.sourceRuntime().CheckPanSouLinks(ctx, client, checkReq)
	if err != nil {
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "链接校验失败：" + pansouOperationError(err)})
		return
	}

	results, available, invalid, err := s.recordLinkChecks(r.Context(), results, urlToID, version)
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "无法保存链接检查结果"})
		return
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"checked":   len(results),
		"available": available,
		"invalid":   invalid,
		"results":   results,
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

// The API exposes only known diagnostic categories, never upstream errors or
// request addresses. Preserve the HTTP status for a generic provider rejection.
func tmdbDiscoveryError(err error) string {
	var status *tmdb.HTTPStatusError
	switch {
	case errors.Is(err, tmdb.ErrAuthRejected):
		return "请检查 API Key"
	case errors.Is(err, tmdb.ErrRateLimited):
		return "请求受限，请稍后再试"
	case errors.Is(err, tmdb.ErrInvalidResponse):
		return "服务返回格式错误"
	case errors.As(err, &status):
		return fmt.Sprintf("服务返回 HTTP %d", status.Code)
	default:
		return "服务暂不可用"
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
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "TMDB 搜索失败：" + tmdbDiscoveryError(err)})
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
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "TMDB 搜索失败：" + tmdbDiscoveryError(err)})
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
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "获取电影详情失败：" + tmdbDiscoveryError(err)})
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
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "获取剧集详情失败：" + tmdbDiscoveryError(err)})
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
	start := 1
	if raw := r.URL.Query().Get("startEpisode"); raw != "" {
		start, err = strconv.Atoi(raw)
		if err != nil || start < 1 {
			WriteJSON(w, 400, map[string]string{"detail": "起始集无效"})
			return
		}
	}
	WriteJSON(w, 200, s.rangePreview(r.Context(), tmdbID, seasonNum, start))
}

func (s *Server) rangePreview(ctx context.Context, tmdbID, season, start int) map[string]any {
	out := map[string]any{"scheduleState": "unavailable", "inventoryState": "unavailable", "followFromEpisode": nil, "airedCount": nil, "presentCount": nil, "missingCount": nil}
	client := s.getTMDBClient()
	if client == nil || s.store == nil || s.store.Core == nil {
		return out
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	details, err := client.AiringManifest(ctx, tmdbID)
	if err != nil {
		return out
	}
	var sn tmdb.SeasonSummary
	for _, item := range details.Seasons {
		if item.SeasonNumber == season {
			if sn.ID != 0 {
				return out
			}
			sn = item
		}
	}
	if sn.ID == 0 || sn.EpisodeCount <= 0 {
		return out
	}
	eps, err := client.SeasonAiring(ctx, tmdbID, season, sn.ID)
	if err != nil || len(eps) != sn.EpisodeCount {
		return out
	}
	due := map[int]bool{}
	last, firstFuture := 0, len(eps)+1
	today := libraryToday()
	for _, ep := range eps {
		if _, err := time.Parse(time.DateOnly, ep.Date); err != nil || ep.Number > len(eps) || strings.HasPrefix(ep.Date, "0000") {
			out["scheduleState"] = "partial"
			return out
		}
		if ep.Date <= today {
			last = max(last, ep.Number)
			if ep.Number >= start {
				due[ep.Number] = true
			}
		} else {
			firstFuture = min(firstFuture, ep.Number)
		}
	}
	if last >= firstFuture {
		out["scheduleState"] = "partial"
		return out
	}
	out["scheduleState"] = "known"
	out["airedCount"] = len(due)

	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT e.episode_number,MAX(a.status='active') FROM media_asset a JOIN media_episode e ON e.id=a.episode_id AND a.work_id=e.work_id WHERE a.work_id=? AND e.season_number=? AND a.status IN ('active','unverified') GROUP BY e.episode_number`, fmt.Sprintf("tv:%d", tmdbID), season)
	if err != nil {
		return out
	}
	defer rows.Close()
	present := 0
	for rows.Next() {
		var ep int
		var valid bool
		if rows.Scan(&ep, &valid) != nil {
			return out
		}
		if due[ep] {
			if !valid {
				return out
			}
			present++
		}
	}
	if rows.Err() != nil {
		return out
	}
	out["followFromEpisode"] = last + 1
	out["inventoryState"] = "current"
	out["presentCount"] = present
	out["missingCount"] = len(due) - present
	return out
}
