package pansou

import (
	"automedia/internal/adapter/operationgate"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/sourceguard"
)

var (
	ErrUnavailable     = errors.New("pansou service unavailable")
	ErrRateLimited     = errors.New("pansou rate limited")
	ErrSourceProtected = errors.New("pansou provider protection")
	ErrAuthRejected    = errors.New("pansou authentication rejected")
	ErrInvalidResponse = errors.New("pansou invalid response")
	ErrUnhealthy       = errors.New("pansou unhealthy service")
)

// SourceProtectionError preserves a provider's safe retry delay while
// remaining compatible with callers using errors.Is on the original classes.
type SourceProtectionError struct {
	Cause error
	Wait  time.Duration
}

func (e *SourceProtectionError) Error() string { return e.Cause.Error() }
func (e *SourceProtectionError) Unwrap() error { return e.Cause }
func ProtectionWait(err error) time.Duration {
	var e *SourceProtectionError
	if errors.As(err, &e) {
		return max(sourceguard.MinimumWait, e.Wait)
	}
	return sourceguard.MinimumWait
}
func protectedResponse(cause error, header http.Header) error {
	return &SourceProtectionError{cause, sourceguard.RetryWait(header.Get("Retry-After"), time.Now())}
}

// BindingDigest includes credentials without exposing their contents.
func (c *Client) BindingDigest() string {
	if c == nil {
		return ""
	}
	return fmt.Sprintf("%x", sha256.Sum256([]byte(c.baseURL+"\x00"+c.token)))
}

// envelopeCode accepts the existing integer and integer-string forms,
// including exact decimal/exponent number encodings. Bound input before
// rational conversion, so malicious exponents cannot allocate large numbers.
// Fractional values are rejected exactly rather than rounded via float64.
func envelopeCode(raw json.RawMessage) (int, bool) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || len(raw) > 64 || !json.Valid(raw) {
		return 0, false
	}
	if raw[0] == '"' {
		var text string
		if json.Unmarshal(raw, &text) != nil {
			return 0, false
		}
		n, e := strconv.ParseInt(text, 10, 32)
		return int(n), e == nil
	}
	if (raw[0] < '0' || raw[0] > '9') && raw[0] != '-' {
		return 0, false
	}
	text := string(raw)
	if i := strings.IndexAny(text, "eE"); i >= 0 {
		exp, e := strconv.Atoi(text[i+1:])
		if e != nil || exp < -128 || exp > 128 {
			return 0, false
		}
	}
	v, ok := new(big.Rat).SetString(text)
	if !ok || !v.IsInt() || !v.Num().IsInt64() {
		return 0, false
	}
	n := v.Num().Int64()
	if n < -2147483648 || n > 2147483647 {
		return 0, false
	}
	return int(n), true
}

// HTTPStatusError retains the status only, never a private endpoint or body.
type HTTPStatusError struct{ Code int }

func (e *HTTPStatusError) Error() string { return fmt.Sprintf("pansou returned HTTP %d", e.Code) }
func (e *HTTPStatusError) Unwrap() error { return ErrUnavailable }

// Request and transport errors may contain private URL query parameters,
// proxy credentials, Authorization or other upstream content. Don't wrap them.
func requestFailure(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return fmt.Errorf("%w: %w", ErrUnavailable, err)
	}
	return ErrUnavailable
}

var (
	keywordSepRe = regexp.MustCompile(`[^\p{L}\p{N}_]+`)
	code115Re    = regexp.MustCompile(`^[a-zA-Z0-9_-]+$`)
)

// SearchCloudTypes restricts PanSou results to links 115 can actually ingest.
var SearchCloudTypes = []string{"115", "ed2k", "magnet"}

// ResourceHit represents a normalized PanSou search match ready for Core 1 identity resolution.
type ResourceHit struct {
	Provider      string `json:"provider,omitempty"`
	SourceID      string `json:"-"`
	SourceBinding string `json:"-"`
	Title         string `json:"title"`
	Link          string `json:"link"`
	Source        string `json:"source"`
	PublishedAt   string `json:"published_at,omitempty"`
	WorkTitle     string `json:"work_title,omitempty"`
	Password      string `json:"password,omitempty"`
	LinkType      string `json:"link_type"` // "pan115_share" | "magnet" | "ed2k"
}

type LinkCheck struct {
	URL           string `json:"url"`
	State         string `json:"state"` // ok | bad | locked | unsupported | uncertain
	Summary       string `json:"summary,omitempty"`
	NormalizedURL string `json:"normalized_url,omitempty"`
	CacheHit      bool   `json:"cache_hit"`
	CacheReported bool   `json:"-"`
}

// Missing freshness metadata is not a certificate for clearing a permanent block.
func (l *LinkCheck) UnmarshalJSON(raw []byte) error {
	type plain LinkCheck
	var v struct {
		plain
		Hit *bool `json:"cache_hit"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		return err
	}
	*l = LinkCheck(v.plain)
	if v.Hit != nil {
		l.CacheHit = *v.Hit
		l.CacheReported = true
	}
	return nil
}

type Config struct {
	BaseURL    string
	Token      string
	HTTPClient *http.Client
}

type Client struct {
	baseURL string
	token   string
	http    *http.Client
}

func NewClient(cfg Config) *Client {
	hc := cfg.HTTPClient
	if hc == nil {
		// PanSou is typically self-hosted on Docker/LAN; bypass HTTP_PROXY by default.
		hc = &http.Client{
			Timeout: 45 * time.Second,
			Transport: &http.Transport{
				Proxy:           nil,
				MaxIdleConns:    16,
				IdleConnTimeout: 60 * time.Second,
			},
		}
	}
	// A redirect is a second HTTP request outside the admitted endpoint and
	// can conceal the first response's explicit challenge. Inspect the
	// configured endpoint's response directly, even with an injected client.
	guardedHTTP := *hc
	guardedHTTP.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &Client{
		baseURL: strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/"),
		token:   strings.TrimSpace(cfg.Token),
		http:    &guardedHTTP,
	}
}

// NormalizeKeyword replaces punctuation with spaces so PanSou token matching
// matches titles like "八仙！" or "灵魂摆渡·蝴蝶梦".
func NormalizeKeyword(query string) string {
	trimmed := strings.TrimSpace(query)
	if trimmed == "" {
		return ""
	}
	cleaned := strings.TrimSpace(keywordSepRe.ReplaceAllString(trimmed, " "))
	if cleaned == "" {
		return trimmed
	}
	return strings.Join(strings.Fields(cleaned), " ")
}

func (c *Client) doJSON(ctx context.Context, method, endpoint string, reqBody any) ([]byte, error) {
	if c.baseURL == "" {
		return nil, fmt.Errorf("%w: base url not configured", ErrUnavailable)
	}
	var reader io.Reader
	if reqBody != nil {
		raw, err := json.Marshal(reqBody)
		if err != nil {
			return nil, ErrInvalidResponse
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+endpoint, reader)
	if err != nil {
		return nil, requestFailure(ctx)
	}
	if reqBody != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	release, gateErr := operationgate.Admit(ctx, false)
	if gateErr != nil {
		return nil, gateErr
	}
	defer release()
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, requestFailure(ctx)
	}
	defer resp.Body.Close()

	if sourceguard.HeaderProtected(resp.Header) || resp.StatusCode == http.StatusMethodNotAllowed {
		return nil, protectedResponse(ErrSourceProtected, resp.Header)
	}
	if resp.StatusCode == http.StatusTooManyRequests {
		return nil, protectedResponse(ErrRateLimited, resp.Header)
	}
	const maxResponse = 8 << 20
	limit := int64(maxResponse + 1)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		limit = 64 << 10
	}
	raw, readErr := io.ReadAll(io.LimitReader(resp.Body, limit))
	if sourceguard.ExplicitChallenge(resp.Header, raw) {
		return nil, protectedResponse(ErrSourceProtected, resp.Header)
	}
	// Application-level 405/429 also carry an HTTP Retry-After when present.
	var signal struct {
		Code json.RawMessage `json:"code"`
	}
	if json.Unmarshal(raw, &signal) == nil {
		if code, ok := envelopeCode(signal.Code); ok {
			switch code {
			case 405:
				return nil, protectedResponse(ErrSourceProtected, resp.Header)
			case 429:
				return nil, protectedResponse(ErrRateLimited, resp.Header)
			}
		}
	}
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return nil, fmt.Errorf("%w: %w", ErrUnavailable, ErrAuthRejected)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, &HTTPStatusError{Code: resp.StatusCode}
	}
	if readErr != nil {
		return nil, requestFailure(ctx)
	}
	if len(raw) > maxResponse {
		return nil, ErrInvalidResponse
	}

	return raw, nil
}

// Search queries PanSou across 115/ed2k/magnet and returns normalized ResourceHits.
func (c *Client) Search(ctx context.Context, query string, refresh bool) ([]ResourceHit, error) {
	payload := map[string]any{
		"kw":          NormalizeKeyword(query),
		"res":         "merge",
		"src":         "all",
		"cloud_types": SearchCloudTypes,
		"refresh":     refresh,
	}
	raw, err := c.doJSON(ctx, http.MethodPost, "/api/search", payload)
	if err != nil {
		return nil, err
	}
	return parseSearchResponse(raw)
}

type HealthInfo struct {
	Status       string   `json:"status"`
	AuthEnabled  bool     `json:"auth_enabled"`
	PluginCount  int      `json:"plugin_count"`
	ChannelCount int      `json:"channel_count"`
	Plugins      []string `json:"plugins,omitempty"`
	Channels     []string `json:"channels,omitempty"`
}

func (c *Client) BaseURL() string {
	if c == nil {
		return ""
	}
	return c.baseURL
}

func (c *Client) HasToken() bool {
	return c != nil && c.token != ""
}

func (c *Client) Health(ctx context.Context) error {
	_, err := c.HealthDetails(ctx)
	return err
}

func (c *Client) HealthDetails(ctx context.Context) (HealthInfo, error) {
	raw, err := c.doJSON(ctx, http.MethodGet, "/api/health", nil)
	if err != nil {
		if errors.Is(err, ErrAuthRejected) || errors.Is(err, ErrRateLimited) || errors.Is(err, ErrSourceProtected) {
			return HealthInfo{}, err
		}
		return HealthInfo{}, ErrUnavailable
	}
	// The upstream health endpoint is public even when authentication is
	// enabled. It proves a PanSou service response, not Token validity.
	// https://github.com/fish2018/pansou#健康检查
	var payload struct {
		Success       *bool    `json:"success"`
		Code          *int     `json:"code"`
		Status        string   `json:"status"`
		AuthEnabled   bool     `json:"auth_enabled"`
		PluginCount   int      `json:"plugin_count"`
		PluginsCount  int      `json:"plugins_count"`
		ChannelCount  int      `json:"channel_count"`
		ChannelsCount int      `json:"channels_count"`
		Plugins       []string `json:"plugins"`
		Channels      []string `json:"channels"`
		Liveness      struct {
			PluginTotal  int `json:"plugin_total"`
			ChannelTotal int `json:"channel_total"`
		} `json:"liveness"`
	}
	if json.Unmarshal(raw, &payload) != nil || strings.TrimSpace(payload.Status) == "" {
		return HealthInfo{}, ErrInvalidResponse
	}
	if payload.Status != "ok" || (payload.Success != nil && !*payload.Success) ||
		(payload.Code != nil && *payload.Code != 0 && *payload.Code != 200) {
		return HealthInfo{}, ErrUnhealthy
	}
	for _, count := range []int{payload.PluginCount, payload.PluginsCount, payload.ChannelCount, payload.ChannelsCount, payload.Liveness.PluginTotal, payload.Liveness.ChannelTotal} {
		if count < 0 {
			return HealthInfo{}, ErrInvalidResponse
		}
	}
	pluginCount := payload.PluginCount
	if pluginCount == 0 {
		pluginCount = payload.PluginsCount
	}
	if pluginCount == 0 {
		pluginCount = payload.Liveness.PluginTotal
	}
	if pluginCount == 0 && len(payload.Plugins) > 0 {
		pluginCount = len(payload.Plugins)
	}
	channelCount := payload.ChannelCount
	if channelCount == 0 {
		channelCount = payload.ChannelsCount
	}
	if channelCount == 0 {
		channelCount = payload.Liveness.ChannelTotal
	}
	if channelCount == 0 && len(payload.Channels) > 0 {
		channelCount = len(payload.Channels)
	}
	return HealthInfo{
		Status:       payload.Status,
		AuthEnabled:  payload.AuthEnabled,
		PluginCount:  pluginCount,
		ChannelCount: channelCount,
		Plugins:      payload.Plugins,
		Channels:     payload.Channels,
	}, nil
}

func (c *Client) CheckLinks(ctx context.Context, items []map[string]string) ([]LinkCheck, error) {
	if len(items) == 0 {
		return make([]LinkCheck, 0), nil
	}
	raw, err := c.doJSON(ctx, http.MethodPost, "/api/check/links", map[string]any{"items": items})
	if err != nil {
		return nil, err
	}
	if _, err := resultEnvelope(raw); err != nil {
		return nil, err
	}
	var envelope struct {
		Results []LinkCheck `json:"results"`
		Data    []LinkCheck `json:"data"`
	}
	if err := json.Unmarshal(raw, &envelope); err != nil {
		return nil, ErrInvalidResponse
	}
	rows := envelope.Results
	if len(rows) == 0 {
		rows = envelope.Data
	}
	if rows == nil {
		rows = make([]LinkCheck, 0)
	}
	return rows, nil
}

// Reject explicit provider failure envelopes without using an upstream
// message as an error. Older self-hosted versions also use numeric strings for
// their application code; retain that compatible form of the success receipt.
func resultEnvelope(raw []byte) (map[string]any, error) {
	var doc map[string]any
	if json.Unmarshal(raw, &doc) != nil || doc == nil {
		return nil, ErrInvalidResponse
	}
	if _, exists := doc["code"]; exists {
		var signal struct {
			Code json.RawMessage `json:"code"`
		}
		if json.Unmarshal(raw, &signal) != nil {
			return nil, ErrInvalidResponse
		}
		code, ok := envelopeCode(signal.Code)
		if !ok {
			return nil, ErrInvalidResponse
		}
		switch code {
		case 0, 200:
		case 401, 403:
			return nil, fmt.Errorf("%w: %w", ErrUnavailable, ErrAuthRejected)
		case 429:
			return nil, ErrRateLimited
		case 405:
			return nil, ErrSourceProtected
		default:
			return nil, ErrUnavailable
		}
	}
	if value, exists := doc["success"]; exists {
		b, ok := value.(bool)
		if !ok {
			return nil, ErrInvalidResponse
		}
		if !b {
			return nil, ErrUnavailable
		}
	}
	if value, exists := doc["error"]; exists {
		switch v := value.(type) {
		case nil:
		case string:
			if v != "" {
				return nil, ErrUnavailable
			}
		case bool:
			if v {
				return nil, ErrUnavailable
			}
		default:
			return nil, ErrUnavailable
		}
	}
	return doc, nil
}

func parseSearchResponse(raw []byte) ([]ResourceHit, error) {
	doc, err := resultEnvelope(raw)
	if err != nil {
		return nil, err
	}
	data, _ := doc["data"].(map[string]any)
	if data == nil {
		data = doc
	}
	if total, ok := data["total"].(float64); ok && total == 0 {
		if _, hasMerged := data["merged_by_type"]; !hasMerged {
			return make([]ResourceHit, 0), nil
		}
	}
	grouped, _ := data["merged_by_type"].(map[string]any)
	if grouped == nil {
		grouped, _ = data["mergedByType"].(map[string]any)
	}
	if grouped == nil {
		return make([]ResourceHit, 0), nil
	}

	hits := make([]ResourceHit, 0)
	for _, cloudType := range SearchCloudTypes {
		rows, _ := grouped[cloudType].([]any)
		for _, r := range rows {
			item, ok := r.(map[string]any)
			if !ok {
				continue
			}
			link := firstString(item, "url", "link", "path")
			if link == "" {
				continue
			}
			if code115Re.MatchString(link) {
				link = "code115://" + link
			}
			linkType := classifyLinkType(link)
			if linkType == "" {
				continue
			}
			pwd := ""
			if linkType == "pan115_share" {
				pwd = firstString(item, "password")
				if pwd != "" && !strings.Contains(link, "password=") {
					sep := "?"
					if strings.Contains(link, "?") {
						sep = "&"
					}
					link += sep + "password=" + url.QueryEscape(pwd)
				}
			}
			title := firstString(item, "note", "title", "name")
			if title == "" {
				title = "115 资源"
			}
			source := firstString(item, "source", "channel")
			if source == "" {
				source = "盘搜"
			}
			hits = append(hits, ResourceHit{
				Title:       title,
				Link:        link,
				Source:      source,
				PublishedAt: firstString(item, "datetime"),
				WorkTitle:   firstString(item, "work_title", "workTitle"),
				Password:    pwd,
				LinkType:    linkType,
			})
		}
	}
	return hits, nil
}

func classifyLinkType(link string) string {
	lower := strings.ToLower(link)
	switch {
	case strings.HasPrefix(lower, "magnet:?"):
		return "magnet"
	case strings.HasPrefix(lower, "ed2k://"):
		return "ed2k"
	case strings.HasPrefix(lower, "code115://"):
		return "pan115_share"
	case strings.Contains(lower, "/s/") && (strings.Contains(lower, "115.com") || strings.Contains(lower, "115cdn.com") || strings.Contains(lower, "anxia.com")):
		return "pan115_share"
	default:
		return ""
	}
}

func firstString(m map[string]any, keys ...string) string {
	for _, k := range keys {
		if s, ok := m[k].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	return ""
}
