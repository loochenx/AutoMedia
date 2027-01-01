package api

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/netroute"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/settings"
)

const (
	defaultTMDBBaseURL = "https" + "://api.themoviedb.org/3"
	altTMDBBaseURL     = "https" + "://api.tmdb.org/3"
)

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

// A bodyless request is the existing "test running configuration" API. A
// present body must be one strict object; never fall back to stored credentials
// when a user-provided diagnostic request is malformed.
func diagnosticBody(w http.ResponseWriter, r *http.Request, dst any, keys ...string) bool {
	b, e := io.ReadAll(http.MaxBytesReader(w, r.Body, 256<<10))
	if e != nil {
		configFailure(w, 413, "测试参数过大或无法读取")
		return false
	}
	if len(b) == 0 {
		return true
	}
	m, e := settings.ParseObject(b)
	if e != nil || !configKeys(m, keys...) {
		configError(w, settings.ErrInvalid)
		return false
	}
	for _, v := range m {
		if bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
			configError(w, settings.ErrInvalid)
			return false
		}
	}
	if json.Unmarshal(b, dst) != nil {
		configError(w, settings.ErrInvalid)
		return false
	}
	return true
}
func (s *Server) handleV6TestPansou(w http.ResponseWriter, r *http.Request) {
	var req struct {
		PansouAPIAddress string `json:"pansouAPIAddress"`
		PansouToken      string `json:"pansouToken"`
	}
	if !diagnosticBody(w, r, &req, "pansouAPIAddress", "pansouToken") {
		return
	}

	client := s.getPansouClient()
	addr := strings.TrimRight(strings.TrimSpace(req.PansouAPIAddress), "/")
	if addr != "" || strings.TrimSpace(req.PansouToken) != "" {
		if addr == "" {
			addr = s.effectiveConfig.String("pansouAPIAddress")
		}
		if err := settings.ValidateDiagnosticValue("pansouAPIAddress", addr); err != nil {
			configError(w, err)
			return
		}
		tok := strings.TrimSpace(req.PansouToken)
		if tok == "" {
			if addr == strings.TrimRight(s.effectiveConfig.String("pansouAPIAddress"), "/") {
				tok = s.effectiveConfig.String("pansouToken")
			}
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
	info, err := s.sourceRuntime().ProbePanSou(ctx, client)
	if err != nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":       "error",
			"message":      pansouProbeError(err),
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
	message := fmt.Sprintf("服务响应正常 · %d 个插件 · %d 个频道", info.PluginCount, info.ChannelCount)
	if info.AuthEnabled {
		message += " · 凭据未验证"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":       "ok",
		"message":      message,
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
	if !diagnosticBody(w, r, &req, "tmdbAPIKey", "tmdbAPIBaseURL", "tmdbUseProxy", "httpProxy") {
		return
	}

	client := s.getTMDBClient()
	if strings.TrimSpace(req.TMDBAPIKey) != "" || strings.TrimSpace(req.TMDBAPIBaseURL) != "" || strings.TrimSpace(req.HTTPProxy) != "" || req.TMDBUseProxy != nil {
		cfg := s.effectiveConfig
		effKey, effBase, effUseProxy, effProxy := cfg.String("tmdbAPIKey"), cfg.String("tmdbAPIBaseURL"), cfg.Bool("tmdbUseProxy"), cfg.String("httpProxy")
		key := strings.TrimSpace(req.TMDBAPIKey)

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
		if err := settings.ValidateDiagnosticValue("tmdbAPIBaseURL", base); err != nil {
			configError(w, err)
			return
		}
		if proxyURL != "" {
			if err := settings.ValidateDiagnosticValue("httpProxy", proxyURL); err != nil {
				configError(w, err)
				return
			}
		}
		if key == "" && strings.TrimRight(effBase, "/") == base && useProxy == effUseProxy && (!useProxy || proxyURL == effProxy) {
			key = effKey
		}
		if key == "" {
			configFailure(w, 400, "测试新地址或代理需要重新输入凭据")
			return
		}
		if !useProxy {
			proxyURL = ""
		}
		hc := netroute.NewHTTP(proxyURL, netroute.DeploymentBypass(), 15*time.Second)
		defer hc.CloseIdleConnections()
		client = tmdb.NewClient(tmdb.Config{
			APIKey:     key,
			BaseURL:    base,
			HTTPClient: hc,
		})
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
			"message": tmdbProbeError(err),
		})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":  "ok",
		"message": "TMDB 连接正常",
	})
}

func (s *Server) handleV6TestTelegram(w http.ResponseWriter, r *http.Request) {
	WriteJSON(w, http.StatusNotImplemented, map[string]string{"status": "unsupported", "message": "当前版本不支持验证机器人连接；未发送测试消息。"})
}

// Never forward an upstream error, body, URL or credential to the browser.
func pansouProbeError(err error) string {
	switch {
	case errors.Is(err, orchestrator.ErrSourceProtection):
		return "盘搜请求受限或需验证，已暂停来源请求"
	case errors.Is(err, orchestrator.ErrSourceBusy):
		return "资源来源正在检索，本次未执行测试"
	case errors.Is(err, pansou.ErrAuthRejected):
		return "盘搜拒绝访问，请检查认证配置"
	case errors.Is(err, pansou.ErrRateLimited):
		return "盘搜请求受限，请稍后再试"
	case errors.Is(err, pansou.ErrInvalidResponse):
		return "未收到有效的盘搜健康响应"
	case errors.Is(err, pansou.ErrUnhealthy):
		return "盘搜服务未正常运行"
	default:
		return "盘搜连接失败"
	}
}

// Ordinary candidate searches and link checks share the same safe
// provider categories. Never expose config URLs, credentials or raw messages.
func pansouOperationError(err error) string {
	var status *pansou.HTTPStatusError
	switch {
	case errors.Is(err, orchestrator.ErrSourceProtection):
		return "请求受限或需验证，已暂停来源请求"
	case errors.Is(err, orchestrator.ErrSourceBusy):
		return "资源来源正在检索，本次未执行请求"
	case errors.Is(err, pansou.ErrAuthRejected):
		return "请检查盘搜认证配置"
	case errors.Is(err, pansou.ErrRateLimited):
		return "请求受限，请稍后再试"
	case errors.Is(err, pansou.ErrInvalidResponse):
		return "服务返回格式错误"
	case errors.As(err, &status):
		return fmt.Sprintf("服务返回 HTTP %d", status.Code)
	default:
		return "服务暂不可用"
	}
}

func tmdbProbeError(err error) string {
	switch {
	case errors.Is(err, tmdb.ErrAuthRejected):
		return "TMDB 拒绝凭据，请检查 API Key"
	case errors.Is(err, tmdb.ErrRateLimited):
		return "TMDB 请求受限，请稍后再试"
	case errors.Is(err, tmdb.ErrInvalidResponse):
		return "未收到有效的 TMDB 配置响应"
	default:
		return "TMDB 连接失败"
	}
}
