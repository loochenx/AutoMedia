package api

import (
	"automedia/internal/adapter/pansou"
	"automedia/internal/resourcehealth"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestExplicitFreshRecheckAndDurableManualView(t *testing.T) {
	s, ds, c, csrf := settingsHTTP(t)
	ctx := context.Background()
	url := "code115://known"
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("INSERT INTO discovered_resource(id,work_id,title,share_url,link_state,created_at,updated_at) VALUES('r1','work','测试',?,'available','1','1')", url)
		if e != nil {
			return e
		}
		_, e = tx.Exec("INSERT INTO link_negative_cache(canonical_link_key,reason_code,created_at) VALUES(?,'pansou_dead','1')", url)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	const route = "/api/v1/resources/"
	var phase atomic.Int32
	check := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		res := []pansou.LinkCheck{{URL: url, State: "ok", CacheHit: phase.Load() == 1}, {URL: "code115://not-requested", State: "dead"}}
		if phase.Load() == 2 {
			if e := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { return resourcehealth.MarkDead(c, tx, url, "share_invalid") }); e != nil {
				t.Error(e)
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"code": 0, "results": res})
	}))
	defer check.Close()
	s.psClient = pansou.NewClient(pansou.Config{BaseURL: check.URL})
	for i, p := range []string{"check", "recheck-permanent", "recheck-permanent", "recheck-permanent"} {
		phase.Store(int32(i))
		w := configReq(s, "POST", route+p, `{"resourceId":"r1"}`, c, csrf)
		if w.Code != 200 {
			t.Fatalf("check %d: %d %s", i, w.Code, w.Body.String())
		}
		w = configReq(s, "GET", route+"r1", "", c, csrf)
		if w.Code != 200 || strings.Contains(w.Body.String(), `"linkState":"permanent_invalid"`) != (i < 3) {
			t.Fatalf("detail %d: %s", i, w.Body.String())
		}
		v := s.loadTaskCandidates(ctx, v6TaskContext{WorkID: "work"})
		if len(v) != 1 || (v[0]["selectionBlockCode"] == "dead_link") != (i < 3) {
			t.Fatalf("candidate %d: %+v", i, v)
		}
	}
	var cnt int
	if e := ds.Runtime.ReadDB().QueryRow("SELECT count(*) FROM link_negative_cache").Scan(&cnt); e != nil || cnt != 0 {
		t.Fatalf("unsolicited reply persisted: %d,%v", cnt, e)
	}
}
