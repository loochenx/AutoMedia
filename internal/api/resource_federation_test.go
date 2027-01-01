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
	if e != nil || !configured || len(hits) != 0 {
		t.Fatal(hits, configured, e)
	}
	// Original public row remains addressable for browsing despite no automatic proof.
	var legacy map[string]any
	projectRead(t, s.handleV6ResourceDetail, "/api/v1/resources/ok", "ok", &legacy)
	// A private channel becomes eligible only through an actually authorized
	// normal sync with a proof-bearing transaction, never by guessing old rows.
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		return []telegram.ChannelMessage{{ID: 1, Text: "Fixture S01E01", Date: time.Now(), Links: []telegram.ExtractedLink{{Link: "code115://private-new", LinkType: "pan115_share"}}}}, nil
	}
	if w := tgSync(s, "private"); w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	hits, configured, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || !configured || len(hits) != 1 || hits[0].Link != "code115://private-new" {
		t.Fatal("private proof", hits, configured, e)
	}
	s.TelegramUserClient().SetAuthorizedForTest(&telegram.AccountUser{ID: 99})
	hits, configured, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || configured || len(hits) != 0 {
		t.Fatal("different account reused index", hits, configured, e)
	}
}

func TestTelegramIndexMaintenanceKeepsWorkProjection(t *testing.T) {
	s := tgServer(t, t.TempDir(), "one")
	tgExec(t, s, `
 INSERT INTO discovered_resource(id,title,share_url,provider,source_name,work_id,matched,created_at,updated_at) VALUES
 ('raw','Fixture S01E01','code115://same','telegram','tg:one','',0,'x','x'),
 ('projection','Fixture S01E01','code115://same','telegram','tg:one','tv:1',1,'x','x'),
 ('different','Different title','code115://same','telegram','tg:one','',0,'x','x'),
 ('raw-code','Fixture password abcd','code115://credential?password=abcd','telegram','tg:one','',0,'x','x'),
 ('projection-code','Fixture password abcd','code115://credential?password=abcd','telegram','tg:one','tv:1',1,'x','x')
 `)
	var stats map[string]any
	projectRead(t, s.handleV6TelegramStats, "/api/v1/telegram/stats", "", &stats)
	if stats["resourceCount"] != float64(3) {
		t.Fatal("TG stats double-count work projection", stats)
	}
	var list struct {
		Total int
		Items []struct{ ID string }
	}
	projectRead(t, s.handleV6ResourcesList, "/api/v1/resources", "", &list)
	if list.Total != 3 || len(list.Items) != 3 {
		t.Fatal("exact duplicate not hidden, different title must remain", list)
	}
	// The raw row deep link is still addressable although omitted from list.
	var detail map[string]any
	projectRead(t, s.handleV6ResourceDetail, "/api/v1/resources/raw", "raw", &detail)
	// Backfill the raw index only; an existing projection/receipt isn't rewritten.
	w := httptest.NewRecorder()
	s.handleV6TelegramAccessCodesBackfill(w, httptest.NewRequest("POST", "/", nil))
	if w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	var a, b string
	if e := s.store.Runtime.ReadDB().QueryRow("SELECT access_code FROM discovered_resource WHERE id='raw-code'").Scan(&a); e != nil {
		t.Fatal(e)
	}
	if e := s.store.Runtime.ReadDB().QueryRow("SELECT access_code FROM discovered_resource WHERE id='projection-code'").Scan(&b); e != nil || a != "abcd" || b != "" {
		t.Fatal("backfill wrong scope", a, b, e)
	}
	w = httptest.NewRecorder()
	s.handleV6TelegramIndexClear(w, httptest.NewRequest("POST", "/", bytes.NewReader([]byte(`{"channelId":"one"}`))))
	if w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	tgCount(t, s, "discovered_resource WHERE provider='telegram' AND work_id=''", 0)
	tgCount(t, s, "discovered_resource WHERE provider='telegram' AND work_id!=''", 2)
	projectRead(t, s.handleV6ResourceDetail, "/api/v1/resources/projection", "projection", &detail)
}

func TestChannelClearRetainsSharedProvenIndex(t *testing.T) {
	s := tgServer(t, t.TempDir(), "one", "two")
	first, ok := s.findTelegramChannel(t.Context(), "one")
	if !ok {
		t.Fatal("channel missing")
	}
	second, ok := s.findTelegramChannel(t.Context(), "two")
	if !ok {
		t.Fatal("channel missing")
	}
	ss, e := s.telegramUserClient().SyncSession()
	if e != nil {
		t.Fatal(e)
	}
	tgExec(t, s, `INSERT INTO discovered_resource(id,title,share_url,provider,source_name,created_at,updated_at) VALUES('shared','Fixture','code115://shared','telegram','tg:one','x','x')`)
	if e = s.store.Runtime.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
		for _, ch := range []persistedTelegramChannel{first, second} {
			if _, e := tx.Exec("INSERT INTO telegram_resource_origin(resource_id,channel_key,owner,channel_identity,evidence_digest) VALUES('shared',?,?,?,'fixture')", ch.ID, tgOwner(ss), tgChannelIdentity(ch)); e != nil {
				return e
			}
		}
		return nil
	}); e != nil {
		t.Fatal(e)
	}
	w := httptest.NewRecorder()
	s.handleV6TelegramIndexClear(w, httptest.NewRequest("POST", "/", bytes.NewReader([]byte(`{"channelId":"one"}`))))
	if w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	tgCount(t, s, "discovered_resource WHERE id='shared'", 1)
	tgCount(t, s, "telegram_resource_origin WHERE resource_id='shared' AND channel_key='one'", 0)
	tgCount(t, s, "telegram_resource_origin WHERE resource_id='shared' AND channel_key='two'", 1)
}
