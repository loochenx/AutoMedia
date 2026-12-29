package pansou

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestNormalizeKeywordAndSearchParsing(t *testing.T) {
	if got := NormalizeKeyword("灵魂摆渡·蝴蝶梦！"); got != "灵魂摆渡 蝴蝶梦" {
		t.Fatalf("unexpected keyword: %q", got)
	}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/search":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"code":    0,
				"message": "success",
				"data": map[string]any{
					"total": 2,
					"merged_by_type": map[string]any{
						"115": []map[string]any{
							{
								"url":      "code115://sw3ntxs2026",
								"password": "ab12",
								"note":     "逆天邪神年番1 更新至第05集 4K",
								"source":   "tg:guoman",
							},
						},
						"magnet": []map[string]any{
							{
								"url":    "magnet:?xt=urn:btih:0123456789abcdef",
								"note":   "逆天邪神 S02E05.mkv",
								"source": "bt",
							},
						},
					},
				},
			})
		case "/api/health":
			_ = json.NewEncoder(w).Encode(map[string]any{"status": "ok"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	c := NewClient(Config{BaseURL: srv.URL, Token: "tok-1"})
	if err := c.Health(context.Background()); err != nil {
		t.Fatalf("Health failed: %v", err)
	}
	hits, err := c.Search(context.Background(), "逆天邪神年番1", false)
	if err != nil {
		t.Fatalf("Search failed: %v", err)
	}
	if len(hits) != 2 {
		t.Fatalf("expected 2 hits, got %d", len(hits))
	}
	if hits[0].LinkType != "pan115_share" || !strings.Contains(hits[0].Link, "password=ab12") {
		t.Fatalf("expected 115 share with password, got %+v", hits[0])
	}
	if hits[1].LinkType != "magnet" {
		t.Fatalf("expected magnet hit, got %+v", hits[1])
	}
}
