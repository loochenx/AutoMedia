package telegram

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestExtractLinksAndBotWhitelist(t *testing.T) {
	msg := "逆天邪神年番1 更新至第05集\n链接：code115://sw3ntxs2026 访问码：ab12\n备用：magnet:?xt=urn:btih:abcdef123456"
	links := ExtractLinks(msg)
	if len(links) != 2 {
		t.Fatalf("expected 2 links, got %d: %+v", len(links), links)
	}
	if links[0].LinkType != "pan115_share" || links[0].AccessCode != "ab12" {
		t.Fatalf("unexpected 115 share extraction: %+v", links[0])
	}
	if links[1].LinkType != "magnet" {
		t.Fatalf("unexpected magnet extraction: %+v", links[1])
	}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok": true,
			"result": []map[string]any{
				{
					"update_id": 101,
					"message": map[string]any{
						"message_id": 1,
						"date":       1767000000,
						"text":       msg,
						"chat":       map[string]any{"id": 888999},
					},
				},
			},
		})
	}))
	defer srv.Close()

	bot := NewBotClient("123:test", "888999", srv.URL, srv.Client())
	if !bot.IsAllowedChat("888999") || bot.IsAllowedChat("111222") {
		t.Fatalf("allowed chat whitelist mismatch")
	}
	updates, err := bot.GetUpdates(context.Background(), 0, 1)
	if err != nil || len(updates) != 1 || updates[0].UpdateID != 101 {
		t.Fatalf("GetUpdates failed: updates=%+v err=%v", updates, err)
	}
}
