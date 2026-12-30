package api

import (
	"context"

	"encoding/json"
	"fmt"
	"net/http"
	"net/url"

	"strings"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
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
	info, err := client.HealthDetails(ctx)
	if err != nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"status":       "error",
			"message":      "盘搜连接失败",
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
		cfg := s.effectiveConfig
		effKey, effBase, effUseProxy, effProxy := cfg.String("tmdbAPIKey"), cfg.String("tmdbAPIBaseURL"), cfg.Bool("tmdbUseProxy"), cfg.String("httpProxy")
		key := strings.TrimSpace(req.TMDBAPIKey)

		base := strings.TrimRight(strings.TrimSpace(req.TMDBAPIBaseURL), "/")
		if base == "" {
			base = effBase
		}
		if key == "" && strings.TrimRight(effBase, "/") == base && req.HTTPProxy == "" && req.TMDBUseProxy == nil {
			key = effKey
		}
		if key == "" {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "测试新地址需要重新输入凭据"})
			return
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
			"message": "TMDB 连接失败",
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
