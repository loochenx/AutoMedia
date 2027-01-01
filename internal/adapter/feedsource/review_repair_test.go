package feedsource

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestCodeDoesNotCrossShareBoundaries(t *testing.T) {
	src := Source{Kind: "rss", Name: "fixture"}
	for _, tc := range []struct {
		desc string
		want []string
	}{
		{"code115://first 提取码:AAAA; code115://second 提取码:BBBB", []string{"", ""}},
		{"code115://first?password=AAAA; code115://second 提取码:BBBB", []string{"AAAA", ""}},
		{"code115://first 提取码:AAAA; code115://first", []string{"AAAA"}},
		{"code115://first 提取码:AAAA; 密码:BBBB", []string{""}},
	} {
		hits, e := Parse([]byte(fmt.Sprintf("<rss><channel><item><title>Fixture</title><description>%s</description></item></channel></rss>", tc.desc)), src)
		if e != nil || len(hits) != len(tc.want) {
			t.Fatal(tc.desc, hits, e)
		}
		for i, h := range hits {
			if h.Password != tc.want[i] {
				t.Fatal(tc.desc, h.Password, tc.want[i])
			}
		}
	}
}
func TestFeedAndProbeChallengeBeforeStatus(t *testing.T) {
	for _, kind := range []string{"rss", "torznab"} {
		t.Run(kind, func(t *testing.T) {
			for _, status := range []int{403, 503, 429, 405} {
				t.Run(fmt.Sprint(status), func(t *testing.T) {
					srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						w.Header().Set("Retry-After", "14400")
						w.WriteHeader(status)
						fmt.Fprint(w, "<html><title>CAPTCHA verification required</title></html>")
					}))
					defer srv.Close()
					src := Source{Kind: kind, Address: srv.URL}
					for _, probe := range []bool{false, true} {
						var e error
						if probe {
							_, e = Probe(context.Background(), src)
						} else {
							_, e = Search(context.Background(), src, "Fixture")
						}
						var protect *Protection
						if !errors.As(e, &protect) || protect.Wait < 4*time.Hour {
							t.Fatal(status, probe, e)
						}
					}
				})
			}
		})
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(403); fmt.Fprint(w, "Forbidden") }))
	defer srv.Close()
	if _, e := Search(context.Background(), Source{Kind: "rss", Address: srv.URL}, "Fixture"); !errors.Is(e, ErrAuth) {
		t.Fatal("ordinary 403", e)
	}
}
