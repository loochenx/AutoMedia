package douban

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestDoubanLookupAndAnchorMapping(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/36838657" {
			_ = json.NewEncoder(w).Encode(Subject{
				ID:            "36838657",
				Title:         "逆天邪神年番1",
				AKA:           []string{"逆天邪神第二季", "逆天邪神 第2季"},
				Year:          "2026",
				EpisodesCount: 52,
			})
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()

	c := NewClient(srv.URL, srv.Client())
	c.minGap = 0
	sub, found, err := c.LookupSubject(context.Background(), "36838657")
	if err != nil || !found {
		t.Fatalf("expected subject 36838657, found=%v err=%v", found, err)
	}
	anchor := sub.ToExternalAnchor("tv:235920", 2)
	if anchor.Provider != "douban" || anchor.ExternalID != "36838657" || anchor.MappedSeason == nil || *anchor.MappedSeason != 2 {
		t.Fatalf("unexpected anchor: %+v", anchor)
	}
	if len(anchor.Aliases) != 2 {
		t.Fatalf("expected 2 aliases, got %+v", anchor.Aliases)
	}
}
