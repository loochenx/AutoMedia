package tmdb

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

func TestTMDBClientTVDetailsAndCASHash(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/tv/235920":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":             235920,
				"name":           "逆天邪神",
				"original_name":  "逆天邪神",
				"status":         "Returning Series",
				"first_air_date": "2023-09-29",
				"seasons": []map[string]any{
					{"season_number": 1, "episode_count": 30, "name": "第 1 季"},
					{"season_number": 2, "episode_count": 52, "name": "年番1"},
				},
				"translations": map[string]any{
					"translations": []map[string]any{
						{"iso_639_1": "en", "iso_3166_1": "US", "data": map[string]any{"name": "Against the Gods"}},
					},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	c := NewClient(Config{APIKey: "test-key", BaseURL: srv.URL})
	d1, err := c.TVDetails(context.Background(), 235920, false)
	if err != nil {
		t.Fatalf("TVDetails failed: %v", err)
	}
	if d1.EnglishTitle != "Against the Gods" || len(d1.Seasons) != 2 || d1.SnapshotHash == "" {
		t.Fatalf("unexpected details: %+v", d1)
	}
	// Second call must hit cache.
	if _, err := c.TVDetails(context.Background(), 235920, false); err != nil {
		t.Fatalf("cached TVDetails failed: %v", err)
	}
	if calls != 1 {
		t.Fatalf("expected 1 HTTP call due to cache, got %d", calls)
	}
}

type tmdbTestTransport func(*http.Request) (*http.Response, error)

func (f tmdbTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type failingBody struct{ closed bool }

func (*failingBody) Read([]byte) (int, error) { return 0, errors.New("fixture-private-body") }
func (b *failingBody) Close() error           { b.closed = true; return nil }

func TestTMDBProviderFailureNeverLeaksRequestOrUpstreamDetails(t *testing.T) {
	ctx := context.Background()
	const key = "fixture-private-key"
	const host = "fixture-private-endpoint.invalid"
	const query = "fixture-private-query"
	base := "https://" + host
	body := &failingBody{}
	for _, tc := range []struct {
		name, base string
		transport  tmdbTestTransport
		want       error
		code       int
	}{
		{"request construction", "https://%zz." + host, func(*http.Request) (*http.Response, error) { t.Fatal("malformed URL hit transport"); return nil, nil }, ErrUnavailable, 0},
		{"malicious transport error", base, func(r *http.Request) (*http.Response, error) {
			return nil, fmt.Errorf("fixture-private-transport: %s", r.URL.String())
		}, ErrUnavailable, 0},
		{"body IO error", base, func(*http.Request) (*http.Response, error) { return &http.Response{StatusCode: 200, Body: body}, nil }, ErrUnavailable, 0},
		{"invalid JSON", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("<fixture-private-response>"))}, nil
		}, ErrInvalidResponse, 0},
		{"auth rejected", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 401, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrAuthRejected, 0},
		{"rate limited", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 429, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrRateLimited, 0},
		{"not found", base, func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 404, Body: io.NopCloser(strings.NewReader("fixture-private-response"))}, nil
		}, ErrUnavailable, 404},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := NewClient(Config{BaseURL: tc.base, APIKey: key, HTTPClient: &http.Client{Transport: tc.transport}})
			// Exercise every method that decodes ordinary TMDB results.
			operations := []func() error{
				func() error { _, err := client.SearchTV(ctx, query, 0); return err },
				func() error { _, err := client.SearchMovie(ctx, query, 0); return err },
				func() error { _, err := client.TVDetails(ctx, 1, true); return err },
				func() error { _, err := client.MovieDetails(ctx, 1, true); return err },
				func() error { _, err := client.EpisodeGroups(ctx, 1); return err },
				func() error { _, err := client.TVSeasonEpisodes(ctx, 1, 1); return err },
			}
			for _, run := range operations {
				err := run()
				if !errors.Is(err, tc.want) || strings.Contains(err.Error(), "fixture-private-") {
					t.Fatalf("expected safe provider category (%s)", tc.name)
				}
				if tc.code != 0 {
					var st *HTTPStatusError
					if !errors.As(err, &st) || st.Code != tc.code {
						t.Fatal("provider status lost")
					}
				}
			}
		})
	}
	if !body.closed {
		t.Fatal("failed response body was not closed")
	}
}

func TestSeasonAiringRejectsWrongIdentityAndRepeatedCoordinates(t *testing.T) {
	for _, body := range []string{`{"id":11,"season_number":2,"episodes":[{"show_id":74,"season_number":2,"episode_number":36,"id":31}]}`, `{"id":12,"season_number":2,"episodes":[{"show_id":75,"season_number":2,"episode_number":36,"id":31}]}`, `{"id":12,"season_number":2,"episodes":[{"show_id":74,"season_number":1,"episode_number":36,"id":31}]}`, `{"id":12,"season_number":2,"episodes":[{"show_id":74,"season_number":2,"episode_number":36,"id":31},{"show_id":74,"season_number":2,"episode_number":36,"id":32}]}`} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte(body)) }))
		client := NewClient(Config{BaseURL: s.URL, APIKey: "test"})
		_, err := client.SeasonAiring(context.Background(), 74, 2, 12)
		s.Close()
		if !errors.Is(err, ErrInvalidResponse) {
			t.Fatal(err)
		}
	}
}

func TestAiringManifestNotSharedWithDetailCacheAndRequiresExplicitCoordinates(t *testing.T) {
	for _, tc := range []struct {
		value string
		valid bool
	}{
		{`{"id":74,"seasons":[{"id":12,"season_number":0,"episode_count":0}]}`, true},
		{`{"id":75,"seasons":[{"id":12,"season_number":1,"episode_count":3}]}`, false},
		{`{"id":74,"seasons":[{"id":12,"episode_count":3}]}`, false},
		{`{"id":74,"seasons":[{"id":12,"season_number":1}]}`, false},
	} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/tv/74" || r.URL.Query().Has("append_to_response") {
				t.Error("unexpected endpoint")
			}
			w.Write([]byte(tc.value))
		}))
		client := NewClient(Config{BaseURL: s.URL, APIKey: "test"})
		_, err := client.AiringManifest(context.Background(), 74)
		s.Close()
		if (err == nil) != tc.valid || len(client.tvCache) != 0 {
			t.Fatalf("result=%v cache size=%d", err, len(client.tvCache))
		}
	}
}

func TestAiringSpecialRequiresEpisodeSeasonField(t *testing.T) {
	for _, tc := range []struct {
		episode string
		ok      bool
	}{
		{`{"id":42,"show_id":74,"episode_number":1}`, false}, {`{"id":42,"show_id":74,"season_number":0,"episode_number":1}`, true},
	} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Write([]byte(`{"id":12,"season_number":0,"episodes":[` + tc.episode + `]}`))
		}))
		client := NewClient(Config{BaseURL: s.URL, APIKey: "test"})
		out, err := client.SeasonAiring(context.Background(), 74, 0, 12)
		s.Close()
		if tc.ok != (err == nil) || tc.ok && (len(out) != 1 || out[0].ID != 42 || out[0].Show != 74 || out[0].Season != 0) {
			t.Fatalf("result %+v: %v", out, err)
		}
	}
}
