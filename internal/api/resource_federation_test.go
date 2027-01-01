package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/telegram"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func TestResourceRefreshHTTPBatchAndPlanSeparation(t *testing.T) {
	ctx := context.Background()
	s, d := newAuthFixture(t, t.TempDir())
	defer d.Close(ctx)
	jc := jobcenter.New(jobcenter.DefaultConfig())
	defer jc.Drain(ctx)
	o := orchestrator.New(d, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	s.AttachOrchestrator(o)
	var calls atomic.Int32
	feed := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, "<rss><channel></channel></rss>")
	}))
	defer feed.Close()
	c, csrf := authLoginFixture(t, s, "automedia", "automedia", false)
	request := func(method, path string, body any) *httptest.ResponseRecorder {
		raw, _ := json.Marshal(body)
		r := httptest.NewRequest(method, path, bytes.NewReader(raw))
		r.AddCookie(c)
		r.Header.Set("X-CSRF-Token", csrf)
		w := httptest.NewRecorder()
		s.Handler().ServeHTTP(w, r)
		return w
	}
	if w := request("POST", "/api/v1/external-sources", map[string]any{"name": "synthetic fixture", "kind": "rss", "url": feed.URL, "enabled": true}); w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	if e := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x'); INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','x','x')")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	var list struct {
		Items []struct {
			ID              string
			Available       bool
			Active, LastRun map[string]any
		}
	}
	read := func() {
		list.Items = nil
		w := request("GET", "/api/v1/operations", nil)
		if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &list) != nil {
			t.Fatal(w.Code, w.Body.String())
		}
	}
	read()
	for _, i := range list.Items {
		if i.ID == "resource.refresh" && !i.Available {
			t.Fatal("RSS-only plan unavailable")
		}
	}
	var job, again struct {
		JobID        string
		Deduplicated bool
	}
	w := request("POST", "/api/v1/operations/resource.refresh/run", nil)
	if w.Code != 202 || json.Unmarshal(w.Body.Bytes(), &job) != nil || job.JobID == "" {
		t.Fatal(w.Code, w.Body.String())
	}
	w = request("POST", "/api/v1/operations/resource.refresh/run", nil)
	if w.Code != 202 || json.Unmarshal(w.Body.Bytes(), &again) != nil || again.JobID != job.JobID || !again.Deduplicated || job.Deduplicated {
		t.Fatal(w.Code, w.Body.String())
	}
	read()
	for _, i := range list.Items {
		switch i.ID {
		case "resource.refresh":
			if i.Active["jobId"] != job.JobID {
				t.Fatal(i)
			}
		case "subscription.reconcile":
			if i.Active != nil || i.LastRun != nil {
				t.Fatal("refresh masquerading as reconcile", i)
			}
		}
	}
	jc.Start(1, 1)
	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		w = request("GET", "/api/v1/jobs/"+job.JobID, nil)
		var rec struct {
			State  string
			Result struct {
				Planned, Succeeded int
				Items              []struct{ JobID, State string }
			}
		}
		if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &rec) != nil {
			t.Fatal(w.Code, w.Body.String())
		}
		if rec.State == "succeeded" {
			if rec.Result.Planned != 1 || rec.Result.Succeeded != 1 || len(rec.Result.Items) != 1 || rec.Result.Items[0].State != "succeeded" || calls.Load() != 1 {
				t.Fatal(rec, calls.Load())
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("batch not complete", w.Body.String())
}

func TestAuthorizedTGLocalIndexReadWithoutRPC(t *testing.T) {
	s := tgServer(t, t.TempDir())
	ss, e := s.telegramUserClient().SyncSession()
	if e != nil {
		t.Fatal(e)
	}
	owner := tgOwner(ss)
	ctx := context.Background()
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		t.Fatal("local catalog performed RPC")
		return nil, nil
	}
	for _, ch := range []persistedTelegramChannel{{ID: "ok", ChannelID: "@ok", Username: "ok", Enabled: true, CreatedAt: "2026-01-01T00:00:00Z", UpdatedAt: "2026-01-02T00:00:00Z"}, {ID: "disabled", ChannelID: "@off", Username: "off", CreatedAt: "2026-01-01T00:00:00Z", UpdatedAt: "2026-01-02T00:00:00Z"}, {ID: "private", ChannelID: "private", Title: "Private", Enabled: true, CreatedAt: "2026-01-01T00:00:00Z", UpdatedAt: "2026-01-02T00:00:00Z"}} {
		if e = s.saveTelegramChannel(ctx, ch); e != nil {
			t.Fatal(e)
		}
		ch.owner = owner
		ch.LastSyncedAt = ch.UpdatedAt
		if e = s.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { return saveTGCheckpoint(c, tx, ch) }); e != nil {
			t.Fatal(e)
		}
	}
	tgExec(t, s, `INSERT INTO discovered_resource(id,title,share_url,provider,source_name,created_at,updated_at) VALUES('ok','Fixture S01E01','code115://ok','telegram','tg:@ok','2026-01-02T00:00:00Z','2026-01-02T00:00:00Z'),('other','Fixture S01E01','code115://other','telegram','tg:@off','2026-01-02T00:00:00Z','2026-01-02T00:00:00Z'),('private','Fixture S01E01','code115://private','telegram','tg:Private','2026-01-02T00:00:00Z','2026-01-02T00:00:00Z'),('old','Fixture S01E01','code115://old','telegram','tg:@ok','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')`)
	hits, configured, e := s.telegramCatalog(ctx, "Fixture")
	if e != nil || !configured || len(hits) != 1 || hits[0].Link != "code115://ok" {
		t.Fatal(hits, configured, e)
	}
	// A private channel becomes eligible only through an actually authorized
	// normal sync with a proof-bearing transaction, never by guessing old rows.
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		return []telegram.ChannelMessage{{ID: 1, Text: "Fixture S01E01", Date: time.Now(), Links: []telegram.ExtractedLink{{Link: "code115://private-new", LinkType: "pan115_share"}}}}, nil
	}
	if w := tgSync(s, "private"); w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	hits, configured, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || !configured || len(hits) != 2 {
		t.Fatal("private proof", hits, configured, e)
	}
	s.TelegramUserClient().SetAuthorizedForTest(&telegram.AccountUser{ID: 99})
	hits, configured, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || configured || len(hits) != 0 {
		t.Fatal("different account reused index", hits, configured, e)
	}
}
