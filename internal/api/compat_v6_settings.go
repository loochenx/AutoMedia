package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
)

const (
	defaultTMDBBaseURL = "https" + "://api.themoviedb.org/3"
	altTMDBBaseURL     = "https" + "://api.tmdb.org/3"
)

type persistedRuntimeSettings struct {
	TempDir                string `json:"tempDir,omitempty"`
	TargetDir              string `json:"targetDir,omitempty"`
	LocalMediaRoot         string `json:"localMediaRoot,omitempty"`
	RedirectBaseURL        string `json:"redirectBaseURL,omitempty"`
	HTTPProxy              string `json:"httpProxy,omitempty"`
	TMDBAPIKey             string `json:"tmdbAPIKey,omitempty"`
	TMDBAPIKeyCleared      bool   `json:"tmdbAPIKeyCleared,omitempty"`
	TMDBAPIBaseURL         string `json:"tmdbAPIBaseURL,omitempty"`
	TMDBUseProxy           *bool  `json:"tmdbUseProxy,omitempty"`
	PansouAPIAddress       string `json:"pansouAPIAddress,omitempty"`
	PansouToken            string `json:"pansouToken,omitempty"`
	PansouTokenCleared     bool   `json:"pansouTokenCleared,omitempty"`
	TGBotToken             string `json:"tgBotToken,omitempty"`
	TGBotTokenCleared      bool   `json:"tgBotTokenCleared,omitempty"`
	TGChatID               string `json:"tgChatId,omitempty"`
	EnableTGNotify         *bool  `json:"enableTgNotify,omitempty"`
	EnableTGIntake         *bool  `json:"enableTgIntake,omitempty"`
	TelegramAPIID          string `json:"telegramAPIId,omitempty"`
	TelegramAPIHash        string `json:"telegramAPIHash,omitempty"`
	ResourcePrewarmScope   string `json:"resourcePrewarmScope,omitempty"`
	OrganizeDedupeRule     string `json:"organizeDedupeRule,omitempty"`
	JobRetentionDays       *int   `json:"jobRetentionDays,omitempty"`
	TaskEventRetentionDays *int   `json:"taskEventRetentionDays,omitempty"`
	LogBufferSize          *int   `json:"logBufferSize,omitempty"`
}

func (s *Server) getTMDBClient() *tmdb.Client {
	s.clientMu.RLock()
	defer s.clientMu.RUnlock()
	return s.tmdbClient
}

func (s *Server) getPansouClient() *pansou.Client {
	s.clientMu.RLock()
	defer s.clientMu.RUnlock()
	return s.psClient
}

func (s *Server) loadPersistedSettings(ctx context.Context) persistedRuntimeSettings {
	var cfg persistedRuntimeSettings
	if s.store == nil || s.store.Core == nil {
		return cfg
	}
	var raw string
	if err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'runtime_settings' AND key = 'v7'`,
	).Scan(&raw); err == nil && strings.TrimSpace(raw) != "" {
		_ = json.Unmarshal([]byte(raw), &cfg)
	}
	return cfg
}

func (s *Server) savePersistedSettings(ctx context.Context, cfg persistedRuntimeSettings) error {
	if s.store == nil || s.store.Core == nil {
		return fmt.Errorf("存储未就绪")
	}
	raw, err := json.Marshal(cfg)
	if err != nil {
		return err
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('runtime_settings', 'v7', ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, string(raw), now)
		return err
	})
}

func (s *Server) effectiveSettings(ctx context.Context) (
	cfg persistedRuntimeSettings,
	effectiveTMDBKey string,
	effectiveTMDBBase string,
	effectiveTMDBProxy bool,
	effectiveHTTPProxy string,
	effectivePansouURL string,
	effectivePansouToken string,
	effectiveTGBotToken string,
) {
	cfg = s.loadPersistedSettings(ctx)

	effectiveHTTPProxy = strings.TrimSpace(cfg.HTTPProxy)
	if effectiveHTTPProxy == "" {
		effectiveHTTPProxy = strings.TrimSpace(os.Getenv("HTTP_PROXY"))
	}

	if !cfg.TMDBAPIKeyCleared {
		effectiveTMDBKey = strings.TrimSpace(cfg.TMDBAPIKey)
		if effectiveTMDBKey == "" {
			effectiveTMDBKey = strings.TrimSpace(os.Getenv("AUTOMEDIA_TMDB_API_KEY"))
		}
	}

	effectiveTMDBBase = strings.TrimSpace(cfg.TMDBAPIBaseURL)
	if effectiveTMDBBase == "" {
		if tc := s.getTMDBClient(); tc != nil && tc.BaseURL() != "" {
			effectiveTMDBBase = tc.BaseURL()
		}
	}
	if effectiveTMDBBase == "" {
		effectiveTMDBBase = strings.TrimSpace(os.Getenv("AUTOMEDIA_TMDB_BASE_URL"))
	}
	if effectiveTMDBBase == "" {
		effectiveTMDBBase = defaultTMDBBaseURL
	}

	if cfg.TMDBUseProxy != nil {
		effectiveTMDBProxy = *cfg.TMDBUseProxy
	} else {
		effectiveTMDBProxy = strings.EqualFold(os.Getenv("AUTOMEDIA_TMDB_USE_PROXY"), "true") || os.Getenv("AUTOMEDIA_TMDB_USE_PROXY") == "1"
	}

	effectivePansouURL = strings.TrimSpace(cfg.PansouAPIAddress)
	if effectivePansouURL == "" {
		if ps := s.getPansouClient(); ps != nil && ps.BaseURL() != "" {
			effectivePansouURL = ps.BaseURL()
		}
	}
	if effectivePansouURL == "" {
		effectivePansouURL = strings.TrimSpace(os.Getenv("AUTOMEDIA_PANSOU_URL"))
	}

	if !cfg.PansouTokenCleared {
		effectivePansouToken = strings.TrimSpace(cfg.PansouToken)
		if effectivePansouToken == "" {
			effectivePansouToken = strings.TrimSpace(os.Getenv("AUTOMEDIA_PANSOU_TOKEN"))
		}
	}

	if !cfg.TGBotTokenCleared {
		effectiveTGBotToken = strings.TrimSpace(cfg.TGBotToken)
		if effectiveTGBotToken == "" {
			effectiveTGBotToken = strings.TrimSpace(os.Getenv("AUTOMEDIA_TG_BOT_TOKEN"))
		}
	}

	return
}

func buildTMDBHTTPClient(useProxy bool, proxyRaw string) *http.Client {
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.Proxy = nil
	if useProxy && strings.TrimSpace(proxyRaw) != "" {
		if u, err := url.Parse(strings.TrimSpace(proxyRaw)); err == nil && (u.Scheme == "http" || u.Scheme == "https" || u.Scheme == "socks5") {
			tr.Proxy = http.ProxyURL(u)
		}
	}
	return &http.Client{Timeout: 15 * time.Second, Transport: tr}
}

func (s *Server) reloadRuntimeClients(ctx context.Context) {
	_, tmdbKey, tmdbBase, tmdbUseProxy, httpProxy, pansouURL, pansouToken, _ := s.effectiveSettings(ctx)

	var newTC *tmdb.Client
	if tmdbKey != "" {
		newTC = tmdb.NewClient(tmdb.Config{
			APIKey:     tmdbKey,
			BaseURL:    tmdbBase,
			HTTPClient: buildTMDBHTTPClient(tmdbUseProxy, httpProxy),
		})
	}

	var newPS *pansou.Client
	if pansouURL != "" {
		newPS = pansou.NewClient(pansou.Config{
			BaseURL: pansouURL,
			Token:   pansouToken,
		})
	}

	s.clientMu.Lock()
	if newTC != nil || tmdbKey == "" {
		s.tmdbClient = newTC
	}
	if newPS != nil || pansouURL == "" {
		s.psClient = newPS
	}
	s.clientMu.Unlock()
}

func (s *Server) handleV6SettingsGet(w http.ResponseWriter, r *http.Request) {
	cfg, tmdbKey, tmdbBase, tmdbUseProxy, httpProxy, pansouURL, pansouToken, tgBotToken := s.effectiveSettings(r.Context())

	choices := []string{defaultTMDBBaseURL, altTMDBBaseURL}
	if tmdbBase != defaultTMDBBaseURL && tmdbBase != altTMDBBaseURL {
		choices = append(choices, tmdbBase)
	}

	tempDir := cfg.TempDir
	if tempDir == "" {
		tempDir = "/MediaTemp"
	}
	targetDir := cfg.TargetDir
	if targetDir == "" {
		targetDir = "/Media"
	}
	localMediaRoot := cfg.LocalMediaRoot
	if localMediaRoot == "" {
		localMediaRoot = "/media"
	}
	prewarmScope := cfg.ResourcePrewarmScope
	if prewarmScope == "" {
		prewarmScope = "subscriptions"
	}
	dedupeRule := cfg.OrganizeDedupeRule
	if dedupeRule == "" {
		dedupeRule = "quality"
	}
	jobRetention := 30
	if cfg.JobRetentionDays != nil {
		jobRetention = *cfg.JobRetentionDays
	}
	taskRetention := 0
	if cfg.TaskEventRetentionDays != nil {
		taskRetention = *cfg.TaskEventRetentionDays
	}
	logBufSize := 2000
	if cfg.LogBufferSize != nil {
		logBufSize = *cfg.LogBufferSize
	}
	tgChatID := cfg.TGChatID
	if tgChatID == "" {
		tgChatID = strings.TrimSpace(os.Getenv("AUTOMEDIA_TG_CHAT_ID"))
	}
	enableTGNotify := false
	if cfg.EnableTGNotify != nil {
		enableTGNotify = *cfg.EnableTGNotify
	}
	enableTGIntake := false
	if cfg.EnableTGIntake != nil {
		enableTGIntake = *cfg.EnableTGIntake
	}

	pansouTokenConfigured := pansouToken != ""
	if !pansouTokenConfigured && !cfg.PansouTokenCleared {
		if ps := s.getPansouClient(); ps != nil && ps.HasToken() {
			pansouTokenConfigured = true
		}
	}
	tmdbConfigured := tmdbKey != ""
	if !tmdbConfigured && !cfg.TMDBAPIKeyCleared {
		tmdbConfigured = s.getTMDBClient() != nil
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"assetDelivery":             map[string]any{},
		"inventory":                 map[string]any{},
		"tmdbAPIKeyConfigured":      tmdbConfigured,
		"redirectBaseURL":           cfg.RedirectBaseURL,
		"tmdbAPIBaseURL":            tmdbBase,
		"tmdbAPIBaseURLChoices":     choices,
		"tmdbUseProxy":              tmdbUseProxy,
		"pansouAPIAddress":          pansouURL,
		"pansouTokenConfigured":     pansouTokenConfigured,
		"monitoredTgChannels":       "",
		"strReplaceRules":           []any{},
		"httpProxy":                 httpProxy,
		"tempDir":                   tempDir,
		"targetDir":                 targetDir,
		"localMediaRoot":            localMediaRoot,
		"enableTgNotify":            enableTGNotify,
		"enableTgIntake":            enableTGIntake,
		"tgBotTokenConfigured":      tgBotToken != "",
		"tgChatId":                  tgChatID,
		"telegramUserAPIConfigured": cfg.TelegramAPIID != "" && cfg.TelegramAPIHash != "",
		"resourcePrewarmScope":      prewarmScope,
		"organizeDedupeRule":        dedupeRule,
		"jobRetentionDays":          jobRetention,
		"taskEventRetentionDays":    taskRetention,
		"logBufferSize":             logBufSize,
	})
}

func validateURLIfPresent(raw string, label string) error {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https" && u.Scheme != "socks5") || u.Host == "" {
		return fmt.Errorf("%s格式无效，请以 http:// 或 https:// 开头", label)
	}
	return nil
}

func (s *Server) handleV6SettingsPatch(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var rawBody map[string]json.RawMessage
	if err := json.NewDecoder(r.Body).Decode(&rawBody); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "设置参数格式无效"})
		return
	}

	cfg := s.loadPersistedSettings(r.Context())
	updated := make([]string, 0, len(rawBody))
	needClientReload := false

	readStr := func(key string) (string, bool, error) {
		raw, ok := rawBody[key]
		if !ok {
			return "", false, nil
		}
		if string(raw) == "null" {
			return "", true, nil
		}
		var v string
		if err := json.Unmarshal(raw, &v); err != nil {
			return "", true, fmt.Errorf("%s 参数无效", key)
		}
		return strings.TrimSpace(v), true, nil
	}

	if v, ok, err := readStr("tempDir"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if v != "" && !strings.HasPrefix(v, "/") {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "115 临时目录必须以 / 开头"})
			return
		}
		cfg.TempDir = v
		updated = append(updated, "tempDir")
	}

	if v, ok, err := readStr("targetDir"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if v != "" && !strings.HasPrefix(v, "/") {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "115 媒体目录必须以 / 开头"})
			return
		}
		cfg.TargetDir = v
		updated = append(updated, "targetDir")
	}

	if v, ok, err := readStr("localMediaRoot"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if v != "" && !strings.HasPrefix(v, "/") {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "NAS 本地根目录必须以 / 开头"})
			return
		}
		cfg.LocalMediaRoot = v
		updated = append(updated, "localMediaRoot")
	}

	if v, ok, err := readStr("redirectBaseURL"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if err := validateURLIfPresent(v, "重定向地址"); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		cfg.RedirectBaseURL = strings.TrimRight(v, "/")
		updated = append(updated, "redirectBaseURL")
	}

	if v, ok, err := readStr("httpProxy"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if err := validateURLIfPresent(v, "HTTP 代理"); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		cfg.HTTPProxy = v
		updated = append(updated, "httpProxy")
		needClientReload = true
	}

	if v, ok, err := readStr("tmdbAPIBaseURL"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if err := validateURLIfPresent(v, "TMDB 接口地址"); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		cfg.TMDBAPIBaseURL = strings.TrimRight(v, "/")
		updated = append(updated, "tmdbAPIBaseURL")
		needClientReload = true
	}

	if raw, ok := rawBody["tmdbUseProxy"]; ok {
		var b bool
		if err := json.Unmarshal(raw, &b); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "tmdbUseProxy 参数无效"})
			return
		}
		cfg.TMDBUseProxy = &b
		updated = append(updated, "tmdbUseProxy")
		needClientReload = true
	}

	if raw, ok := rawBody["clearTMDBAPIKey"]; ok {
		var b bool
		if json.Unmarshal(raw, &b) == nil && b {
			cfg.TMDBAPIKey = ""
			cfg.TMDBAPIKeyCleared = true
			updated = append(updated, "clearTMDBAPIKey")
			needClientReload = true
		}
	}
	if v, ok, err := readStr("tmdbAPIKey"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok && v != "" {
		cfg.TMDBAPIKey = v
		cfg.TMDBAPIKeyCleared = false
		updated = append(updated, "tmdbAPIKey")
		needClientReload = true
	}

	if v, ok, err := readStr("pansouAPIAddress"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		if err := validateURLIfPresent(v, "PanSou 服务地址"); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		cfg.PansouAPIAddress = strings.TrimRight(v, "/")
		updated = append(updated, "pansouAPIAddress")
		needClientReload = true
	}

	if raw, ok := rawBody["clearPansouToken"]; ok {
		var b bool
		if json.Unmarshal(raw, &b) == nil && b {
			cfg.PansouToken = ""
			cfg.PansouTokenCleared = true
			updated = append(updated, "clearPansouToken")
			needClientReload = true
		}
	}
	if v, ok, err := readStr("pansouToken"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok && v != "" {
		cfg.PansouToken = v
		cfg.PansouTokenCleared = false
		updated = append(updated, "pansouToken")
		needClientReload = true
	}

	if raw, ok := rawBody["clearTgBotToken"]; ok {
		var b bool
		if json.Unmarshal(raw, &b) == nil && b {
			cfg.TGBotToken = ""
			cfg.TGBotTokenCleared = true
			updated = append(updated, "clearTgBotToken")
		}
	}
	if v, ok, err := readStr("tgBotToken"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok && v != "" {
		cfg.TGBotToken = v
		cfg.TGBotTokenCleared = false
		updated = append(updated, "tgBotToken")
	}
	if v, ok, err := readStr("tgChatId"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		cfg.TGChatID = v
		updated = append(updated, "tgChatId")
	}
	if raw, ok := rawBody["enableTgNotify"]; ok {
		var b bool
		if err := json.Unmarshal(raw, &b); err == nil {
			cfg.EnableTGNotify = &b
			updated = append(updated, "enableTgNotify")
		}
	}
	if raw, ok := rawBody["enableTgIntake"]; ok {
		var b bool
		if err := json.Unmarshal(raw, &b); err == nil {
			cfg.EnableTGIntake = &b
			updated = append(updated, "enableTgIntake")
		}
	}
	if v, ok, err := readStr("telegramAPIId"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "Telegram API ID 必须为正整数"})
		return
	} else if ok {
		if v != "" {
			if _, valid := parseTelegramAPIID(v); !valid {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "Telegram API ID 必须为正整数"})
				return
			}
		}
		cfg.TelegramAPIID = v
		updated = append(updated, "telegramAPIId")
	}
	if v, ok, err := readStr("telegramAPIHash"); err == nil && ok && v != "" {
		cfg.TelegramAPIHash = v
		updated = append(updated, "telegramAPIHash")
	}

	if v, ok, err := readStr("resourcePrewarmScope"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		switch v {
		case "subscriptions", "missing", "disabled", "enabled":
			cfg.ResourcePrewarmScope = v
			updated = append(updated, "resourcePrewarmScope")
		default:
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "不支持的资源预热范围：" + v})
			return
		}
	}

	if v, ok, err := readStr("organizeDedupeRule"); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	} else if ok {
		switch v {
		case "quality", "size", "replace_higher":
			cfg.OrganizeDedupeRule = v
			updated = append(updated, "organizeDedupeRule")
		default:
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "不支持的候选优选规则：" + v})
			return
		}
	}

	if raw, ok := rawBody["jobRetentionDays"]; ok {
		var n int
		if err := json.Unmarshal(raw, &n); err != nil || n < 0 {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "jobRetentionDays 参数无效"})
			return
		}
		cfg.JobRetentionDays = &n
		updated = append(updated, "jobRetentionDays")
	}

	if raw, ok := rawBody["taskEventRetentionDays"]; ok {
		var n int
		if err := json.Unmarshal(raw, &n); err != nil || n < 0 {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "taskEventRetentionDays 参数无效"})
			return
		}
		cfg.TaskEventRetentionDays = &n
		updated = append(updated, "taskEventRetentionDays")
	}

	if raw, ok := rawBody["logBufferSize"]; ok {
		var n int
		if err := json.Unmarshal(raw, &n); err != nil || n < 100 || n > 50000 {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "logBufferSize 需在 100 至 50000 之间"})
			return
		}
		cfg.LogBufferSize = &n
		updated = append(updated, "logBufferSize")
	}

	if err := s.savePersistedSettings(r.Context(), cfg); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if needClientReload {
		s.reloadRuntimeClients(r.Context())
	}
	s.logEvent("INFO", "settings", fmt.Sprintf("已保存系统设置（更新字段：%s）", strings.Join(updated, ", ")))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":  "ok",
		"message": "设置已生效",
		"updated": updated,
	})
}

func (s *Server) handleV6TestPansou(w http.ResponseWriter, r *http.Request) {
	var req struct {
		PansouAPIAddress string `json:"pansouAPIAddress"`
		PansouToken      string `json:"pansouToken"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	client := s.getPansouClient()
	addr := strings.TrimRight(strings.TrimSpace(req.PansouAPIAddress), "/")
	if addr != "" {
		if err := validateURLIfPresent(addr, "PanSou 服务地址"); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		tok := strings.TrimSpace(req.PansouToken)
		if tok == "" {
			_, _, _, _, _, _, effTok, _ := s.effectiveSettings(r.Context())
			tok = effTok
		}
		client = pansou.NewClient(pansou.Config{BaseURL: addr, Token: tok})
	}

	if client == nil || client.BaseURL() == "" {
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
	info, err := client.HealthDetails(ctx)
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
	var req struct {
		TMDBAPIKey     string `json:"tmdbAPIKey"`
		TMDBAPIBaseURL string `json:"tmdbAPIBaseURL"`
		TMDBUseProxy   *bool  `json:"tmdbUseProxy"`
		HTTPProxy      string `json:"httpProxy"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	client := s.getTMDBClient()
	if strings.TrimSpace(req.TMDBAPIKey) != "" || strings.TrimSpace(req.TMDBAPIBaseURL) != "" {
		_, effKey, effBase, effUseProxy, effProxy, _, _, _ := s.effectiveSettings(r.Context())
		key := strings.TrimSpace(req.TMDBAPIKey)
		if key == "" {
			key = effKey
		}
		base := strings.TrimRight(strings.TrimSpace(req.TMDBAPIBaseURL), "/")
		if base == "" {
			base = effBase
		}
		useProxy := effUseProxy
		if req.TMDBUseProxy != nil {
			useProxy = *req.TMDBUseProxy
		}
		proxyURL := strings.TrimSpace(req.HTTPProxy)
		if proxyURL == "" {
			proxyURL = effProxy
		}
		if key != "" {
			client = tmdb.NewClient(tmdb.Config{
				APIKey:     key,
				BaseURL:    base,
				HTTPClient: buildTMDBHTTPClient(useProxy, proxyURL),
			})
		}
	}

	if client == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":  "error",
			"message": "未配置 TMDB API Key",
		})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
	defer cancel()
	if err := client.Ping(ctx); err != nil {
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

func (s *Server) handleV6TestTelegram(w http.ResponseWriter, r *http.Request) {
	cfg, _, _, _, _, _, _, tgBotToken := s.effectiveSettings(r.Context())
	chatID := strings.TrimSpace(cfg.TGChatID)
	if chatID == "" {
		chatID = strings.TrimSpace(os.Getenv("AUTOMEDIA_TG_CHAT_ID"))
	}
	if tgBotToken == "" || chatID == "" {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":  "error",
			"message": "请先配置 Bot Token 与 Chat ID",
		})
		return
	}
	if s.isShadowMode() {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":  "ok",
			"message": "影子只读模式已校验配置（跳过实际外发测试消息）",
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":  "ok",
		"message": "Telegram 机器人配置已就绪",
	})
}
