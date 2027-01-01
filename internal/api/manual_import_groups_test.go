package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/pathmap"
)

func parseFixtureJob(t *testing.T, raw string) string {
	t.Helper()
	var p struct{ JobID string }
	if json.Unmarshal([]byte(raw), &p) != nil || p.JobID == "" {
		t.Fatal(raw)
	}
	return p.JobID
}
func waitFixtureJob(t *testing.T, s *Server, id, want string) {
	t.Helper()
	for i := 0; i < 500; i++ {
		var got, msg string
		if err := s.store.Runtime.ReadDB().QueryRow("SELECT status,last_error FROM job_run WHERE id=?", id).Scan(&got, &msg); err != nil {
			t.Fatal(err)
		}
		if got == want {
			return
		}
		if got == "succeeded" || got == "failed" || got == "cancelled" {
			t.Fatalf("job %s got %s want %s: %s", id, got, want, msg)
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("job did not finish", id)
}

func TestVerifiedImportGroupSelectionAndPreflightRetry(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	orch := orchestrator.New(d, jc, nil, nil, orchestrator.Config{})
	s.AttachOrchestrator(orch)
	core := func(query string) {
		t.Helper()
		if err := d.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(c, query); return err }); err != nil {
			t.Fatal(err)
		}
	}
	core(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','x','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:1:S01E01','tv:1',1,1,'2020-01-01')`)
	var lists, moves, receives atomic.Int32
	var movedFile atomic.Value
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/files/getid":
			fmt.Fprint(w, `{"state":true,"id":"71"}`)
		case "/files":
			lists.Add(1)
			fmt.Fprint(w, `{"state":true,"data":[{"fid":"001","cid":"71","pc":"pc-secret","n":"fixture.S01E01.720p.mkv","s":1000},{"fid":"002","cid":"71","pc":"pc-secret2","n":"fixture.S01E01.1080p.mkv","s":2000}]}`)
		case "/files/move":
			moves.Add(1)
			_ = r.ParseForm()
			movedFile.Store(r.Form.Encode())
			fmt.Fprint(w, `{"state":true}`)
		case "/files/edit":
			fmt.Fprint(w, `{"state":true}`)
		case "/share/receive":
			receives.Add(1)
			w.WriteHeader(400)
		default:
			t.Errorf("unexpected fake path %s", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	defer fixture.Close()
	defer jc.Drain(t.Context())
	coord := pan115.NewCoordinator(0, nil)
	provider := pan115.NewClient(pan115.ClientConfig{WebAPIBase: fixture.URL}, coord)
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	deps := orchestrator.DeliveryDeps{Executor: pipeline.NewExecutor(provider, provider, coord, paths, orchestrator.NewSQLiteIntentStore(d), nil, nil, nil), AccountBinding: "account-original", PlayBaseURL: "http://fixture.invalid/play"}
	orch.SetDelivery(deps)
	req := func(method, path, body string, status int) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, body, c, csrf)
		if w.Code != status {
			t.Fatalf("%s got %d want %d %s", path, w.Code, status, w.Body)
		}
		return w.Body.String()
	}
	var scope struct{ ScopeToken string }
	_ = json.Unmarshal([]byte(req("GET", "temp-import/sources", "", 200)), &scope)
	run := parseFixtureJob(t, req("POST", "temp-import/runs", fmt.Sprintf(`{"scopeToken":%q}`, scope.ScopeToken), 202))
	waitFixtureJob(t, s, run, "succeeded")
	rawReceipt := func(id string) string {
		t.Helper()
		var raw string
		if err := d.Runtime.ReadDB().QueryRow("SELECT payload_json FROM job_run WHERE id=?", id).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		return raw
	}
	originalReceipt := rawReceipt(run)

	if moves.Load() != 0 {
		t.Fatal("ambiguous candidate auto-moved")
	}
	groupPath := "temp-import/runs/" + run + "/groups/2"
	revision := func(want string) uint64 {
		t.Helper()
		response := req("GET", groupPath, "", 200)
		if strings.Contains(response, "pc-secret") || strings.Contains(response, "account-original") || !strings.Contains(response, want) {
			t.Fatal(response)
		}
		var view struct{ Revision uint64 }
		_ = json.Unmarshal([]byte(response), &view)
		return view.Revision
	}
	rev := revision(`"canImport":true`)
	body := func(rev uint64, ep int) string {
		return fmt.Sprintf(`{"revision":%d,"tmdbId":1,"kind":"tv","season":1,"episode":%d,"fileId":"2"}`, rev, ep)
	}
	before := lists.Load()
	// Old uncertain transfer is not a candidate for another move, even if its
	// filename and subscription now appear valid. This check is local only.
	key := inboxSourceKey(&importCandidate{Binding: "account-original", File: storage.RemoteFile{RemoteID: "001"}})
	tgExec(t, s, fmt.Sprintf(`INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,error_code,created_at,updated_at) VALUES('historical-unknown','local_adopt',%q,'',%q,'/Temp/人工入库','unknown_remote','unknown_remote','1','1')`, key, key))
	blockedPath := "temp-import/runs/" + run + "/groups/1"
	var blocked struct {
		Revision  uint64
		CanImport bool
	}
	_ = json.Unmarshal([]byte(req("GET", blockedPath, "", 200)), &blocked)
	if blocked.CanImport {
		t.Fatal("unknown source eligible")
	}
	req("POST", blockedPath+"/import", fmt.Sprintf(`{"revision":%d,"tmdbId":1,"kind":"tv","season":1,"episode":1,"fileId":"1"}`, blocked.Revision), 409)

	req("POST", groupPath+"/import", body(rev, 2), 409)
	req("POST", groupPath+"/import", body(rev+1, 1), 409)
	wrong := deps
	wrong.AccountBinding = "wrong-account"
	orch.SetDelivery(wrong)
	req("POST", groupPath+"/import", body(rev, 1), 409)
	orch.SetDelivery(deps)
	if lists.Load() != before {
		t.Fatal("unapproved provider access")
	}
	// Hold the single express worker until the target is changed: this yields a
	// real not_started receipt without any external write or transfer intent.
	gate, started := make(chan struct{}), make(chan struct{})
	if err := jc.Submit(jobcenter.Job{ID: "fixture-gate", Lane: jobcenter.LaneExpress, Run: func(c context.Context) error {
		close(started)
		select {
		case <-gate:
		case <-c.Done():
		}
		return nil
	}}); err != nil {
		t.Fatal(err)
	}
	<-started
	first := parseFixtureJob(t, req("POST", groupPath+"/import", body(rev, 1), 202))
	core("UPDATE subscription SET status='paused' WHERE id='sub'")
	close(gate)
	waitFixtureJob(t, s, first, "failed")
	firstReceipt := rawReceipt(first)
	if moves.Load() != 0 || lists.Load() != before {
		t.Fatal("preflight touched provider")
	}
	tgCount(t, s, "transfer_execution", 1)
	tgCount(t, s, "transfer_execution WHERE id='historical-unknown' AND state='unknown_remote'", 1)
	core("UPDATE subscription SET status='active' WHERE id='sub'")
	rev2 := revision(`"canRetry":true`)
	second := parseFixtureJob(t, req("POST", groupPath+"/retry", body(rev2, 1), 202))
	waitFixtureJob(t, s, second, "succeeded")
	if rawReceipt(run) != originalReceipt || rawReceipt(first) != firstReceipt {
		t.Fatal("old receipts rewritten")
	}

	if moves.Load() != 1 || receives.Load() != 0 || !strings.Contains(fmt.Sprint(movedFile.Load()), "002") {
		t.Fatal(moves.Load(), receives.Load(), movedFile.Load())
	}
	req("POST", groupPath+"/retry", body(rev2, 1), 409)
	revision(`"status":"imported"`)
	req("GET", "jobs/"+first, "", 200)
	req("GET", "jobs/"+second, "", 200)
	if raw := req("GET", "jobs/track?ids="+first+","+second, "", 200); !strings.Contains(raw, `"missingIds":[]`) {
		t.Fatal(raw)
	}
	tgCount(t, s, "job_run WHERE job_kind='temp_import_group_action'", 2)
	tgCount(t, s, "transfer_execution WHERE id='historical-unknown' AND state='unknown_remote'", 1)

	var n int
	if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM media_asset WHERE episode_id='tv:1:S01E01' AND status='active'").Scan(&n); err != nil || n != 1 {
		t.Fatal(n, err)
	}
}
