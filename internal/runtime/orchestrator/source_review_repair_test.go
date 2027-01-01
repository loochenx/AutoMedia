package orchestrator

import (
	"automedia/internal/adapter/feedsource"
	"automedia/internal/adapter/pansou"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

func TestPanSouChallengePersistedAndManualProbeStops(t *testing.T) {
	for _, status := range []int{403, 503} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			old, _ := setupDelivery(t)
			var calls, manual atomic.Int32
			ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Retry-After", "14400")
				w.WriteHeader(status)
				fmt.Fprint(w, "<html><title>CAPTCHA verification required</title></html>")
			}))
			defer ps.Close()
			fallback := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { manual.Add(1); fmt.Fprint(w, "<rss><channel/></rss>") }))
			defer fallback.Close()
			o := New(old.store, old.jc, pansou.NewClient(pansou.Config{BaseURL: ps.URL, Token: "fixture"}), nil, old.cfg)
			if r := o.lookupSources(context.Background(), "fixture", sourcePolicy{}); !errors.Is(r.err, ErrSourceProtection) {
				t.Fatal(r.err)
			}
			var until int64
			if e := o.store.Runtime.ReadDB().QueryRow("SELECT retry_after FROM source_poll_state WHERE source_key='global'").Scan(&until); e != nil || until-time.Now().Unix() < 14395 {
				t.Fatal(until, e)
			}
			next := New(o.store, o.jc, o.pansou, nil, o.cfg)
			seedFeed(t, next, "fallback", "rss", fallback.URL, true)
			if r := next.lookupSources(context.Background(), "fixture", sourcePolicy{}); !errors.Is(r.err, ErrSourceProtection) {
				t.Fatal(r.err)
			}
			if _, e := next.ProbeExternalSource(context.Background(), feedsource.Source{ID: "fallback", Kind: "rss", Address: fallback.URL, Enabled: true}); !errors.Is(e, ErrSourceProtection) || calls.Load() != 1 || manual.Load() != 0 {
				t.Fatal(e, calls.Load(), manual.Load())
			}
		})
	}
}
func TestSourceBudgetFairAcrossDatabaseRestartAndDeactivation(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	var calls [13]atomic.Int32
	endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var i int
		fmt.Sscanf(r.URL.Path, "/%d", &i)
		calls[i].Add(1)
		fmt.Fprint(w, "<rss><channel/></rss>")
	}))
	defer endpoint.Close()
	open := func() (*db.DualStore, *jobcenter.Center, *Orchestrator) {
		d, e := db.OpenDualStore(ctx, dir)
		if e != nil {
			t.Fatal(e)
		}
		j := jobcenter.New(jobcenter.DefaultConfig())
		return d, j, New(d, j, nil, nil, Config{})
	}
	d, j, o := open()
	for i := 0; i < 12; i++ {
		kind := "torznab"
		if i == 11 {
			kind = "rss"
		}
		seedFeed(t, o, fmt.Sprintf("s%02d", i), kind, fmt.Sprintf("%s/%d", endpoint.URL, i), true)
	}
	r := o.lookupSources(ctx, "fixture", sourcePolicy{PreferredSource: "torznab"})
	if r.err != nil {
		t.Fatal(r.err)
	}
	sum := func() int32 {
		var n int32
		for i := range calls {
			n += calls[i].Load()
		}
		return n
	}
	if sum() != 10 || calls[11].Load() != 0 {
		t.Fatal("first round budget", sum())
	}
	if e := j.Drain(ctx); e != nil {
		t.Fatal(e)
	}
	if e := d.Close(ctx); e != nil {
		t.Fatal(e)
	}
	d, j, o = open()
	defer d.Close(ctx)
	defer j.Drain(ctx)
	// Delete the previous cursor source, and admit a new one beyond the boundary.
	if e := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("UPDATE app_config SET value_json=json_set(value_json,'$.enabled',json('false')) WHERE section='external_sources' AND key='s09'")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	seedFeed(t, o, "s12", "torznab", endpoint.URL+"/12", true)
	r = o.lookupSources(ctx, "fixture", sourcePolicy{PreferredSource: "torznab"})
	if r.err != nil || sum() != 20 || calls[9].Load() != 1 || calls[10].Load() != 1 || calls[11].Load() != 1 || calls[12].Load() != 1 {
		t.Fatal("fair window lost across restart or visited disabled source", r.err, sum(), calls[9].Load(), calls[10].Load(), calls[11].Load(), calls[12].Load())
	}
}

func TestExplicitProbeAdmissionAndBoundedWait(t *testing.T) {
	o, _ := setupDelivery(t)
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer server.Close()
	src := feedsource.Source{ID: "fixture", Kind: "rss", Address: server.URL}
	o.sourceMu.Lock()
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if _, e := o.ProbeExternalSource(ctx, src); !errors.Is(e, ErrSourceBusy) {
		o.sourceMu.Unlock()
		t.Fatal(e)
	}
	o.sourceMu.Unlock()
	stale := errors.New("stale source snapshot")
	if _, e := o.ProbeExternalSource(context.Background(), src, func(context.Context) error { return stale }); !errors.Is(e, stale) || calls.Load() != 0 {
		t.Fatal(e, calls.Load())
	}
}
