package telegram

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"
)

var (
	ErrWebhookConflict = errors.New("telegram bot webhook conflict (409)")
	ErrRateLimited     = errors.New("telegram bot rate limited (429)")
)

var (
	share115Re  = regexp.MustCompile(`(?i)(?:code115://[a-z0-9_-]+|(?:115\.com|115cdn\.com|anxia\.com)/s/[a-z0-9_-]+(?:\?[^\s#]+)?)`)
	magnetRe    = regexp.MustCompile(`(?i)magnet:\?xt=urn:btih:[a-z0-9]+[^\s]*`)
	ed2kRe      = regexp.MustCompile(`(?i)ed2k://\|file\|[^\s]+`)
	accessPwdRe = regexp.MustCompile(`(?:访问码|提取码|密码)[：:\s]*([a-zA-Z0-9]{4})`)
)

// ExtractedLink represents a resource reference parsed from a forwarded Telegram message.
type ExtractedLink struct {
	Link       string `json:"link"`
	LinkType   string `json:"link_type"` // pan115_share | magnet | ed2k
	AccessCode string `json:"access_code,omitempty"`
}

// ExtractLinks scans raw Telegram message text or caption for 115 shares, magnet,
// and ed2k links while capturing any nearby 4-character access code.
func ExtractLinks(text string) []ExtractedLink {
	out := make([]ExtractedLink, 0)
	seen := make(map[string]bool)

	defaultPwd := ""
	if m := accessPwdRe.FindStringSubmatch(text); len(m) == 2 {
		defaultPwd = m[1]
	}

	for _, match := range share115Re.FindAllString(text, -1) {
		norm := strings.TrimRight(match, ".,;)>]】）")
		if seen[norm] {
			continue
		}
		seen[norm] = true
		out = append(out, ExtractedLink{
			Link:       norm,
			LinkType:   "pan115_share",
			AccessCode: defaultPwd,
		})
	}
	for _, match := range magnetRe.FindAllString(text, -1) {
		if seen[match] {
			continue
		}
		seen[match] = true
		out = append(out, ExtractedLink{Link: match, LinkType: "magnet"})
	}
	for _, match := range ed2kRe.FindAllString(text, -1) {
		if seen[match] {
			continue
		}
		seen[match] = true
		out = append(out, ExtractedLink{Link: match, LinkType: "ed2k"})
	}
	return out
}

type Update struct {
	UpdateID int64 `json:"update_id"`
	Message  *struct {
		MessageID int64  `json:"message_id"`
		Date      int64  `json:"date"`
		Text      string `json:"text"`
		Caption   string `json:"caption"`
		Chat      struct {
			ID int64 `json:"id"`
		} `json:"chat"`
	} `json:"message,omitempty"`
}

// BotClient talks to Telegram Bot API via long polling with strict allowed-chat whitelisting.
type BotClient struct {
	apiBase     string
	token       string
	allowedChat string
	http        *http.Client
}

func NewBotClient(token, allowedChat, apiBase string, httpClient *http.Client) *BotClient {
	if apiBase == "" {
		apiBase = "https" + "://api.telegram.org"
	}
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 45 * time.Second}
	}
	return &BotClient{
		apiBase:     strings.TrimRight(apiBase, "/"),
		token:       strings.TrimSpace(token),
		allowedChat: strings.TrimSpace(allowedChat),
		http:        httpClient,
	}
}

func (b *BotClient) IsAllowedChat(chatID string) bool {
	return b.allowedChat != "" && strings.TrimSpace(chatID) == b.allowedChat
}

func (b *BotClient) call(ctx context.Context, method string, payload map[string]any) (json.RawMessage, error) {
	rawReq, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	endpoint := fmt.Sprintf("%s/bot%s/%s", b.apiBase, b.token, method)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(rawReq))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := b.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusConflict {
		return nil, ErrWebhookConflict
	}
	if resp.StatusCode == http.StatusTooManyRequests {
		return nil, ErrRateLimited
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	var env struct {
		OK          bool            `json:"ok"`
		Description string          `json:"description"`
		Result      json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal(raw, &env); err != nil {
		return nil, fmt.Errorf("telegram %s invalid json (http %d): %w", method, resp.StatusCode, err)
	}
	if !env.OK {
		return nil, fmt.Errorf("telegram %s failed: %s", method, env.Description)
	}
	return env.Result, nil
}

func (b *BotClient) GetUpdates(ctx context.Context, offset int64, timeoutSec int) ([]Update, error) {
	payload := map[string]any{
		"timeout":         timeoutSec,
		"allowed_updates": []string{"message", "callback_query"},
	}
	if offset > 0 {
		payload["offset"] = offset
	}
	raw, err := b.call(ctx, "getUpdates", payload)
	if err != nil {
		return nil, err
	}
	var updates []Update
	if err := json.Unmarshal(raw, &updates); err != nil {
		return nil, err
	}
	if updates == nil {
		updates = make([]Update, 0)
	}
	return updates, nil
}

func (b *BotClient) SendMessage(ctx context.Context, chatID, text string) error {
	_, err := b.call(ctx, "sendMessage", map[string]any{
		"chat_id": chatID,
		"text":    text,
	})
	return err
}
