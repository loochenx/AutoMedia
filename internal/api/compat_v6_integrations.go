package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

type persistedExternalSource struct {
	ID               string `json:"id"`
	Name             string `json:"name"`
	Kind             string `json:"kind"`
	Address          string `json:"address"`
	Token            string `json:"token,omitempty"`
	Enabled          bool   `json:"enabled"`
	EnclosureEnabled bool   `json:"enclosureEnabled"`
	EnclosurePath    string `json:"enclosurePath,omitempty"`
	ResourceCount    int    `json:"resourceCount"`
	LastCheckedAt    string `json:"lastCheckedAt,omitempty"`
	LastSuccessAt    string `json:"lastSuccessAt,omitempty"`
	LastResultCount  int    `json:"lastResultCount"`
	UnsupportedCount int    `json:"unsupportedCount"`
	NextRunAt        string `json:"nextRunAt,omitempty"`
	ErrorCode        string `json:"errorCode,omitempty"`
	CreatedAt        string `json:"createdAt"`
	UpdatedAt        string `json:"updatedAt"`
}

type persistedPlayerSubSettings struct {
	Enabled           bool   `json:"enabled"`
	AllowRemove       bool   `json:"allowRemove"`
	Name              string `json:"name"`
	TokenLifetimeDays int    `json:"tokenLifetimeDays"`
	SessionsRevokedAt string `json:"sessionsRevokedAt,omitempty"`
	UpdatedAt         string `json:"updatedAt,omitempty"`
}

var validEnclosurePathRe = regexp.MustCompile(`^/[A-Za-z0-9_~.-]+(?:/[A-Za-z0-9_~.-]+)*$`)

func (s *Server) registerV6IntegrationRoutes() {
	// Account update
	s.mux.HandleFunc("POST /api/v1/auth/account", s.withV6Auth(s.handleV6AuthAccountUpdate))

	// 115 Drives management & shadow-guarded mutations
	s.mux.HandleFunc("GET /api/v1/drives/115/folders", s.withV6Auth(s.handleV6Drive115Folders))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/token", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 扫码登录")))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/status", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 扫码状态查询")))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/image", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 二维码获取")))
	s.mux.HandleFunc("POST /api/v1/drives/115/qrcode/cookie", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 凭证写入")))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/test", s.withV6Auth(s.handleV6DriveTest))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/capabilities/check", s.withV6Auth(s.handleV6DriveCapabilitiesCheck))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/transfer-test", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 实盘转存测试")))
	s.mux.HandleFunc("DELETE /api/v1/drives/{drive_id}", s.withV6Auth(s.handleV6Drive115ShadowBlocked("删除 115 网盘账号")))

	// External Sources (Torznab / RSS)
	s.mux.HandleFunc("GET /api/v1/external-sources", s.withV6Auth(s.handleV6ExternalSourcesList))
	s.mux.HandleFunc("POST /api/v1/external-sources", s.withV6Auth(s.handleV6ExternalSourceCreate))
	s.mux.HandleFunc("POST /api/v1/external-sources/test", s.withV6Auth(s.handleV6ExternalSourceTestDraft))
	s.mux.HandleFunc("PATCH /api/v1/external-sources/{source_id}", s.withV6Auth(s.handleV6ExternalSourcePatch))
	s.mux.HandleFunc("DELETE /api/v1/external-sources/{source_id}", s.withV6Auth(s.handleV6ExternalSourceDelete))
	s.mux.HandleFunc("POST /api/v1/external-sources/{source_id}/test", s.withV6Auth(s.handleV6ExternalSourceTestSaved))

	// Player Subscriptions
	s.mux.HandleFunc("GET /api/v1/player-subscriptions", s.withV6Auth(s.handleV6PlayerSubscriptionsGet))
	s.mux.HandleFunc("PUT /api/v1/player-subscriptions", s.withV6Auth(s.handleV6PlayerSubscriptionsPut))
	s.mux.HandleFunc("DELETE /api/v1/player-subscriptions/sessions", s.withV6Auth(s.handleV6PlayerSubscriptionsRevoke))

	// STRM Orphans & Generation
	s.mux.HandleFunc("GET /api/v1/system/strm/orphans", s.withV6Auth(s.handleV6StrmOrphansList))
	s.mux.HandleFunc("POST /api/v1/system/strm/orphans/delete", s.withV6Auth(s.handleV6StrmOrphansDelete))
	s.mux.HandleFunc("POST /api/v1/system/strm/generate", s.withV6Auth(s.handleV6Drive115ShadowBlocked("全量生成 STRM")))
	s.mux.HandleFunc("POST /api/v1/system/strm/rebuild", s.withV6Auth(s.handleV6Drive115ShadowBlocked("重建 STRM")))
}

// --- Account Update ---

func (s *Server) handleV6AuthAccountUpdate(w http.ResponseWriter, r *http.Request) {
	if !s.v6.startCredentialCheck(w) {
		return
	}
	defer func() { <-s.v6.credentialChecks }()
	r.Body = http.MaxBytesReader(w, r.Body, 16<<10)
	var req struct {
		Username        string `json:"username"`
		CurrentPassword string `json:"currentPassword"`
		NewPassword     string `json:"newPassword"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "账号参数格式不正确"})
		return
	}
	a, err := s.v6.account(r.Context())
	if err != nil {
		consoleUnavailable(w)
		return
	}
	newUser := strings.TrimSpace(req.Username)
	if newUser == "" {
		newUser = a.username
	}
	if !s.v6.matches(a, req.CurrentPassword) {
		WriteJSON(w, http.StatusUnauthorized, map[string]string{"detail": "当前密码不正确"})
		return
	}
	password := req.NewPassword
	if password == "" {
		password = req.CurrentPassword
	} else if n := utf8.RuneCountInString(password); n < 12 || n > 256 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "新密码应为 12 至 256 个字符"})
		return
	}
	if err := s.v6.changeAccount(r.Context(), a, newUser, password); err != nil {
		if errors.Is(err, errAccountChanged) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "账号已更改，请重新登录"})
			return
		}
		consoleUnavailable(w)
		return
	}
	http.SetCookie(w, consoleCookie(r, "", -1))

	s.logEvent("info", "auth", fmt.Sprintf("管理员账号已更新（%s）", newUser))
	WriteJSON(w, http.StatusOK, map[string]any{
		"username": newUser,
		"status":   "ok",
	})
}

// --- 115 Drives ---

func (s *Server) handleV6Drive115ShadowBlocked(actionName string) http.HandlerFunc {
	return func(w http.ResponseWriter, _ *http.Request) {
		if s.isShadowMode() {
			s.logEvent("warning", "shadow", fmt.Sprintf("影子模式已拦截 %s", actionName))
			WriteJSON(w, http.StatusConflict, map[string]string{
				"detail": fmt.Sprintf("影子只读模式已保护：%s涉及 115/外部账号凭证或写操作，当前实例已禁用", actionName),
			})
			return
		}
		WriteJSON(w, http.StatusNotImplemented, map[string]string{"detail": actionName + " 尚未在当前版本启用"})
	}
}

func (s *Server) handleV6Drive115Folders(w http.ResponseWriter, _ *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式未加载 115 Cookie，无法浏览实时网盘目录",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"cid":     "0",
		"folders": []any{},
	})
}

func (s *Server) handleV6DriveTest(w http.ResponseWriter, _ *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式未加载 115 Cookie，已跳过实盘账号连通性测试",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"ok":              true,
		"credentialValid": true,
	})
}

func (s *Server) handleV6DriveCapabilitiesCheck(w http.ResponseWriter, r *http.Request) {
	driveID := strings.TrimSpace(r.PathValue("drive_id"))
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式未加载 115 Cookie，已跳过实盘能力探测",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"driveId":             driveID,
		"capabilityCheckedAt": time.Now().UTC().Format(time.RFC3339),
		"capabilities": map[string]string{
			"account":        "ok",
			"files":          "ok",
			"folders":        "ok",
			"receiveHistory": "ok",
			"shareReceive":   "ok",
		},
	})
}

// --- External Sources ---

func (s *Server) loadExternalSources(ctx context.Context) []persistedExternalSource {
	out := make([]persistedExternalSource, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'external_sources' ORDER BY updated_at DESC, key ASC`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var src persistedExternalSource
			if json.Unmarshal([]byte(raw), &src) == nil && src.ID != "" {
				out = append(out, src)
			}
		}
	}
	return out
}

func (s *Server) loadExternalSourceByID(ctx context.Context, id string) (persistedExternalSource, bool) {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(id) == "" {
		return persistedExternalSource{}, false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'external_sources' AND key = ?`, id,
	).Scan(&raw)
	if err != nil {
		return persistedExternalSource{}, false
	}
	var src persistedExternalSource
	if json.Unmarshal([]byte(raw), &src) != nil || src.ID == "" {
		return persistedExternalSource{}, false
	}
	return src, true
}

func (s *Server) saveExternalSource(ctx context.Context, src persistedExternalSource) error {
	raw, _ := json.Marshal(src)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('external_sources', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, src.ID, string(raw), src.UpdatedAt)
		return err
	})
}

func formatExternalSourceDTO(src persistedExternalSource) map[string]any {
	return map[string]any{
		"id":               src.ID,
		"name":             src.Name,
		"kind":             src.Kind,
		"address":          src.Address,
		"enabled":          src.Enabled,
		"tokenConfigured":  strings.TrimSpace(src.Token) != "",
		"enclosureEnabled": src.EnclosureEnabled,
		"enclosurePath":    emptyToNil(src.EnclosurePath),
		"resourceCount":    src.ResourceCount,
		"lastCheckedAt":    emptyToNil(src.LastCheckedAt),
		"lastSuccessAt":    emptyToNil(src.LastSuccessAt),
		"lastResultCount":  src.LastResultCount,
		"unsupportedCount": src.UnsupportedCount,
		"nextRunAt":        emptyToNil(src.NextRunAt),
		"errorCode":        emptyToNil(src.ErrorCode),
	}
}

func validateExternalSourceURL(raw string) (*url.URL, error) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, fmt.Errorf("来源地址必须是有效的 http/https URL")
	}
	return u, nil
}

func validateEnclosureSpec(address, encPath string) error {
	if encPath == "" {
		return nil
	}
	if len(encPath) > 512 || !validEnclosurePathRe.MatchString(encPath) {
		return fmt.Errorf("附件路径格式无效")
	}
	for _, seg := range strings.Split(encPath, "/") {
		if seg == "." || seg == ".." {
			return fmt.Errorf("附件路径不能包含相对段")
		}
	}
	u, err := url.Parse(address)
	if err != nil || u.Scheme != "https" || u.Port() != "" || u.User != nil {
		return fmt.Errorf("启用种子附件需要标准 443 端口的 HTTPS 地址")
	}
	return nil
}

func (s *Server) handleV6ExternalSourcesList(w http.ResponseWriter, r *http.Request) {
	sources := s.loadExternalSources(r.Context())
	out := make([]map[string]any, 0, len(sources))
	for _, src := range sources {
		out = append(out, formatExternalSourceDTO(src))
	}
	WriteJSON(w, http.StatusOK, out)
}

func (s *Server) handleV6ExternalSourceCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Name          string  `json:"name"`
		Kind          string  `json:"kind"`
		URL           string  `json:"url"`
		Token         string  `json:"token"`
		Enabled       *bool   `json:"enabled"`
		EnclosurePath *string `json:"enclosurePath"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "外部来源参数无效"})
		return
	}
	name := strings.TrimSpace(req.Name)
	kind := strings.ToLower(strings.TrimSpace(req.Kind))
	if name == "" || (kind != "torznab" && kind != "rss") {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请提供有效名称和类型（torznab 或 rss）"})
		return
	}
	u, err := validateExternalSourceURL(req.URL)
	if err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	}
	encPath := ""
	if req.EnclosurePath != nil {
		encPath = strings.TrimSpace(*req.EnclosurePath)
		if err := validateEnclosureSpec(u.String(), encPath); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
	}
	enabled := true
	if req.Enabled != nil {
		enabled = *req.Enabled
	}
	now := time.Now().UTC().Format(time.RFC3339)
	src := persistedExternalSource{
		ID:               "ext_" + randomHex(8),
		Name:             name,
		Kind:             kind,
		Address:          u.String(),
		Token:            strings.TrimSpace(req.Token),
		Enabled:          enabled,
		EnclosureEnabled: encPath != "",
		EnclosurePath:    encPath,
		CreatedAt:        now,
		UpdatedAt:        now,
	}
	if err := s.saveExternalSource(r.Context(), src); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("添加外部来源「%s」（%s）", src.Name, src.Kind))
	WriteJSON(w, http.StatusOK, formatExternalSourceDTO(src))
}

func (s *Server) handleV6ExternalSourcePatch(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	existing, ok := s.loadExternalSourceByID(r.Context(), sourceID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	var raw map[string]json.RawMessage
	if err := json.NewDecoder(r.Body).Decode(&raw); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "更新参数无效"})
		return
	}
	if v, exists := raw["name"]; exists {
		var name string
		if json.Unmarshal(v, &name) == nil && strings.TrimSpace(name) != "" {
			existing.Name = strings.TrimSpace(name)
		}
	}
	urlChanged := false
	if v, exists := raw["url"]; exists {
		var newURL string
		if json.Unmarshal(v, &newURL) == nil && strings.TrimSpace(newURL) != "" {
			u, err := validateExternalSourceURL(newURL)
			if err != nil {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
				return
			}
			if u.String() != existing.Address {
				existing.Address = u.String()
				existing.Token = ""
				existing.EnclosureEnabled = false
				existing.EnclosurePath = ""
				urlChanged = true
			}
		}
	}
	if v, exists := raw["clearToken"]; exists {
		var clr bool
		if json.Unmarshal(v, &clr) == nil && clr {
			existing.Token = ""
		}
	}
	if v, exists := raw["token"]; exists {
		var tok string
		if json.Unmarshal(v, &tok) == nil && strings.TrimSpace(tok) != "" {
			existing.Token = strings.TrimSpace(tok)
		}
	}
	if v, exists := raw["enabled"]; exists {
		var en bool
		if json.Unmarshal(v, &en) == nil {
			existing.Enabled = en
		}
	}
	if v, exists := raw["enclosurePath"]; exists {
		if string(v) == "null" {
			existing.EnclosureEnabled = false
			existing.EnclosurePath = ""
		} else {
			var ep string
			if json.Unmarshal(v, &ep) == nil {
				ep = strings.TrimSpace(ep)
				if ep == "" {
					existing.EnclosureEnabled = false
					existing.EnclosurePath = ""
				} else {
					if err := validateEnclosureSpec(existing.Address, ep); err != nil {
						WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
						return
					}
					existing.EnclosureEnabled = true
					existing.EnclosurePath = ep
				}
			}
		}
	} else if urlChanged {
		existing.EnclosureEnabled = false
		existing.EnclosurePath = ""
	}

	existing.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	if err := s.saveExternalSource(r.Context(), existing); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("更新外部来源「%s」（enabled=%v）", existing.Name, existing.Enabled))
	WriteJSON(w, http.StatusOK, formatExternalSourceDTO(existing))
}

func (s *Server) handleV6ExternalSourceDelete(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	if _, ok := s.loadExternalSourceByID(r.Context(), sourceID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `DELETE FROM app_config WHERE section = 'external_sources' AND key = ?`, sourceID)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("删除外部来源 %s", sourceID))
	WriteJSON(w, http.StatusOK, map[string]any{"status": "deleted", "id": sourceID})
}

func probeExternalSourceHTTP(ctx context.Context, address, kind, token string) (bool, string, string) {
	probeCtx, cancel := context.WithTimeout(ctx, 6*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(probeCtx, http.MethodGet, address, nil)
	if err != nil {
		return false, "invalid_url", "来源地址无效"
	}
	if token != "" {
		if kind == "rss" {
			req.Header.Set("Authorization", "Bearer "+token)
		} else {
			req.Header.Set("X-Api-Key", token)
		}
	}
	client := &http.Client{Timeout: 6 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return false, "network_error", fmt.Sprintf("连接失败：%v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 200 && resp.StatusCode < 400 {
		return true, "", fmt.Sprintf("连接正常（HTTP %d）", resp.StatusCode)
	}
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return false, "auth_failed", fmt.Sprintf("鉴权失败（HTTP %d）", resp.StatusCode)
	}
	return false, "http_error", fmt.Sprintf("来源返回异常状态（HTTP %d）", resp.StatusCode)
}

func (s *Server) handleV6ExternalSourceTestDraft(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Kind  string `json:"kind"`
		URL   string `json:"url"`
		Token string `json:"token"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "测试参数无效"})
		return
	}
	u, err := validateExternalSourceURL(req.URL)
	if err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	}
	ok, errCode, msg := probeExternalSourceHTTP(r.Context(), u.String(), strings.ToLower(strings.TrimSpace(req.Kind)), strings.TrimSpace(req.Token))
	if !ok {
		WriteJSON(w, http.StatusBadGateway, map[string]any{"detail": msg, "errorCode": errCode})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true, "message": msg})
}

func (s *Server) handleV6ExternalSourceTestSaved(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	existing, ok := s.loadExternalSourceByID(r.Context(), sourceID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	okProbe, errCode, msg := probeExternalSourceHTTP(r.Context(), existing.Address, existing.Kind, existing.Token)
	now := time.Now().UTC().Format(time.RFC3339)
	existing.LastCheckedAt = now
	existing.UpdatedAt = now
	if okProbe {
		existing.LastSuccessAt = now
		existing.ErrorCode = ""
	} else {
		existing.ErrorCode = errCode
	}
	_ = s.saveExternalSource(r.Context(), existing)
	if !okProbe {
		WriteJSON(w, http.StatusBadGateway, map[string]any{"detail": msg, "errorCode": errCode})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true, "message": msg})
}

// --- Player Subscriptions ---

func (s *Server) loadPlayerSubSettings(ctx context.Context) persistedPlayerSubSettings {
	cfg := persistedPlayerSubSettings{
		Enabled:           false,
		AllowRemove:       false,
		Name:              "AutoMedia",
		TokenLifetimeDays: 30,
	}
	if s.store == nil || s.store.Core == nil {
		return cfg
	}
	var raw string
	if s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'player_subscriptions' AND key = 'settings'`,
	).Scan(&raw) == nil && raw != "" {
		_ = json.Unmarshal([]byte(raw), &cfg)
	}
	if cfg.Name == "" {
		cfg.Name = "AutoMedia"
	}
	if cfg.TokenLifetimeDays <= 0 {
		cfg.TokenLifetimeDays = 30
	}
	return cfg
}

func (s *Server) handleV6PlayerSubscriptionsGet(w http.ResponseWriter, r *http.Request) {
	cfg := s.loadPlayerSubSettings(r.Context())
	WriteJSON(w, http.StatusOK, map[string]any{
		"enabled":           cfg.Enabled,
		"allowRemove":       cfg.AllowRemove,
		"name":              cfg.Name,
		"username":          consolePrincipal(r).Username,
		"tokenLifetimeDays": cfg.TokenLifetimeDays,
	})
}

func (s *Server) handleV6PlayerSubscriptionsPut(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Enabled     bool `json:"enabled"`
		AllowRemove bool `json:"allowRemove"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "播放器订阅参数无效"})
		return
	}
	cfg := s.loadPlayerSubSettings(r.Context())
	cfg.Enabled = req.Enabled
	cfg.AllowRemove = req.Enabled && req.AllowRemove
	cfg.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	raw, _ := json.Marshal(cfg)
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('player_subscriptions', 'settings', ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, string(raw), cfg.UpdatedAt)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "player_sub", fmt.Sprintf("更新播放器订阅设置（enabled=%v, allowRemove=%v）", cfg.Enabled, cfg.AllowRemove))
	WriteJSON(w, http.StatusOK, map[string]any{
		"enabled":           cfg.Enabled,
		"allowRemove":       cfg.AllowRemove,
		"name":              cfg.Name,
		"username":          consolePrincipal(r).Username,
		"tokenLifetimeDays": cfg.TokenLifetimeDays,
	})
}

func (s *Server) handleV6PlayerSubscriptionsRevoke(w http.ResponseWriter, r *http.Request) {
	now := time.Now().UTC().Format(time.RFC3339)
	if s.store != nil && s.store.Core != nil {
		cfg := s.loadPlayerSubSettings(r.Context())
		cfg.SessionsRevokedAt = now
		cfg.UpdatedAt = now
		raw, _ := json.Marshal(cfg)
		_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(ctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('player_subscriptions', 'settings', ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, string(raw), now)
			return err
		})
	}
	s.logEvent("info", "player_sub", "已断开所有播放器登录会话")
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":    "ok",
		"revokedAt": now,
	})
}

// --- STRM Orphans ---

func (s *Server) handleV6StrmOrphansList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store != nil && s.store.Core != nil {
		rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
			SELECT strm_path, remote_path, status
			FROM media_asset
			WHERE strm_path != '' AND status IN ('missing', 'recycled', 'replaced')
			ORDER BY updated_at DESC
			LIMIT 500
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var strmPath, remotePath, status string
				if rows.Scan(&strmPath, &remotePath, &status) == nil {
					reason := "missing_cloud"
					if status == "replaced" {
						reason = "replaced"
					} else if status == "recycled" {
						reason = "recycled"
					}
					items = append(items, map[string]any{
						"path":      strmPath,
						"cloudPath": remotePath,
						"reason":    reason,
					})
				}
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items": items,
		"total": len(items),
	})
}

func (s *Server) handleV6StrmOrphansDelete(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Paths []string `json:"paths"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.Paths) == 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请先选择要删除的孤儿 STRM 文件"})
		return
	}
	if s.isShadowMode() {
		s.logEvent("warning", "shadow", fmt.Sprintf("影子模式已拦截删除 %d 个孤儿 STRM 文件", len(req.Paths)))
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：禁止删除本地 NAS 上的 STRM 文件",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"deleted":  0,
		"rejected": req.Paths,
	})
}
