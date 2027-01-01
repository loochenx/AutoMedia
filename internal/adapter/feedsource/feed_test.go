package feedsource

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
)

func TestFeedBoundaries(t *testing.T) {
	var redirected atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { redirected.Add(1) }))
	defer target.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("configured token absent")
		}
		switch r.URL.Path {
		case "/redirect":
			http.Redirect(w, r, target.URL, 302)
		case "/challenge":
			w.Header().Set("cf-mitigated", "challenge")
			fmt.Fprint(w, "<html>verify</html>")
		default:
			fmt.Fprintf(w, `<rss><channel><item><title>Fixture S01E01</title><link>code115://fixture?password=abcd</link><enclosure url="%s/never-download"/><description>密码:zzzz</description></item></channel></rss>`, target.URL)
		}
	}))
	defer server.Close()
	src := Source{Kind: "rss", ID: "fixture", Token: "fixture", Enabled: true, Address: server.URL}
	h, e := Search(context.Background(), src, "Fixture")
	if e != nil || len(h) != 1 || h[0].Link != "code115://fixture?password=abcd" || h[0].Password != "abcd" {
		t.Fatal(h, e)
	}
	src.Address = server.URL + "/redirect"
	if _, e = Search(context.Background(), src, "Fixture"); e == nil {
		t.Fatal("accepted redirect")
	}
	src.Address = server.URL + "/challenge"
	var protect *Protection
	if _, e = Search(context.Background(), src, "Fixture"); !errors.As(e, &protect) {
		t.Fatal("missing challenge protection", e)
	}
	if redirected.Load() != 0 {
		t.Fatal("unapproved target contacted")
	}
}
