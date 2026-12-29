package tmdb

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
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
