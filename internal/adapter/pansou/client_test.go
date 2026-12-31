package pansou

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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

type pansouTestTransport func(*http.Request) (*http.Response, error)

func (f pansouTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type privateReadError struct{ closed bool }

func (*privateReadError) Read([]byte) (int, error) { return 0, errors.New("fixture-private-read") }
func (b *privateReadError) Close() error           { b.closed = true; return nil }

func TestPanSouProviderFailureNeverLeaksRequestOrResponse(t *testing.T) {
	ctx := context.Background()
	base := "https://fixture-private-endpoint.invalid?key=fixture-private-query"
	const token = "fixture-private-token"
	brokenBody := &privateReadError{}
	for _, tc := range []struct {
		name, base string
		transport  pansouTestTransport
		want       error
		status     int
	}{
		{"invalid URL", "https://%zz.fixture-private-endpoint.invalid", func(*http.Request) (*http.Response, error) {
			t.Fatal("invalid request reached provider")
			return nil, nil
		}, ErrUnavailable, 0},
		{"bad transport", base, func(r *http.Request) (*http.Response, error) {
			return nil, fmt.Errorf("fixture-private-error %s %s", r.URL.String(), r.Header.Get("Authorization"))
		}, ErrUnavailable, 0},
		{"body read failure", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: brokenBody}, nil
		}, ErrUnavailable, 0},
		{"bad JSON", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("<fixture-private-response>"))}, nil
		}, ErrInvalidResponse, 0},
		{"report fail", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"success":false,"message":"fixture-private-response"}`))}, nil
		}, ErrUnavailable, 0},
		{"report auth failure", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"code":401,"message":"fixture-private-response"}`))}, nil
		}, ErrAuthRejected, 0},
		{"report limited", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"code":"429","message":"fixture-private-response"}`))}, nil
		}, ErrRateLimited, 0},
		{"bad status", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"code":"fixture-private-response"}`))}, nil
		}, ErrInvalidResponse, 0},
		{"auth HTTP", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 403, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrAuthRejected, 0},
		{"rate HTTP", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 429, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrRateLimited, 0},
		{"other HTTP", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 502, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrUnavailable, 502},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := NewClient(Config{BaseURL: tc.base, Token: token, HTTPClient: &http.Client{Transport: tc.transport}})
			for _, operation := range []func() error{
				func() error { _, e := c.Search(ctx, "fixture-private-title", true); return e },
				func() error {
					_, e := c.CheckLinks(ctx, []map[string]string{{"url": "code115://fixture-share"}})
					return e
				},
			} {
				e := operation()
				if !errors.Is(e, tc.want) || strings.Contains(e.Error(), "fixture-private-") {
					t.Fatal("wrong or unsafe provider error category")
				}
				if tc.status != 0 {
					var st *HTTPStatusError
					if !errors.As(e, &st) || st.Code != tc.status {
						t.Fatal("lost safe provider HTTP status")
					}
				}
			}
		})
	}
	if !brokenBody.closed {
		t.Fatal("failed response body not closed")
	}
}

func TestPanSouOrdinaryValidResponseCompatibility(t *testing.T) {
	for _, fixture := range []string{
		`{"code":0,"message":"success","data":{"total":0}}`,
		`{"code":"200","success":true,"data":{"total":0}}`,
		`{"status":"ok","data":{"total":0}}`,
	} {
		rows, e := parseSearchResponse([]byte(fixture))
		if e != nil || len(rows) != 0 {
			t.Fatal("valid zero-result receipt lost")
		}
	}
	c := NewClient(Config{BaseURL: "https://fixture.invalid", HTTPClient: &http.Client{Transport: pansouTestTransport(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"code":0,"results":[{"url":"code115://fixture-share","state":"bad","summary":"expired"}]}`))}, nil
	})}})
	rows, e := c.CheckLinks(context.Background(), []map[string]string{{"url": "code115://fixture-share"}})
	if e != nil || len(rows) != 1 || rows[0].State != "bad" || rows[0].Summary != "expired" {
		t.Fatal("changed valid link-check response")
	}
}
