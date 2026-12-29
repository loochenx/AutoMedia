package emby

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestEmbyTargetedRefreshPath(t *testing.T) {
	var gotToken string
	var gotPath string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotToken = r.Header.Get("X-Emby-Token")
		if r.URL.Path == "/Library/Media/Updated" {
			var payload struct {
				Updates []struct {
					Path       string `json:"Path"`
					UpdateType string `json:"UpdateType"`
				} `json:"Updates"`
			}
			_ = json.NewDecoder(r.Body).Decode(&payload)
			if len(payload.Updates) == 1 {
				gotPath = payload.Updates[0].Path
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if r.URL.Path == "/System/Ping" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer srv.Close()

	c := NewClient(srv.URL, "secret-token", srv.Client())
	if err := c.Ping(context.Background()); err != nil {
		t.Fatalf("Ping failed: %v", err)
	}
	if err := c.RefreshPath(context.Background(), "/media/动漫/逆天邪神/Season 02/逆天邪神 - S02E01.strm"); err != nil {
		t.Fatalf("RefreshPath failed: %v", err)
	}
	if gotToken != "secret-token" {
		t.Fatalf("expected X-Emby-Token=secret-token, got %q", gotToken)
	}
	if gotPath != "/media/动漫/逆天邪神/Season 02/逆天邪神 - S02E01.strm" {
		t.Fatalf("unexpected refreshed path: %q", gotPath)
	}
}
