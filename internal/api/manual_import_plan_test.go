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

	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/pathmap"
)

func TestExplicitManualAssignmentRealMockDelivery(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false)
}
func TestExplicitManualAssignmentUncertainMoveNeverRetries(t *testing.T) {
	runManualAssignmentFixture(t, true, false, false, false)
}
func TestExplicitManualAssignmentReviewKnownFile(t *testing.T) {
	runManualAssignmentFixture(t, false, true, false, false)
}
func TestExplicitManualAssignmentPreflightOnlyRetry(t *testing.T) {
	runManualAssignmentFixture(t, false, false, true, false)
}
func TestExplicitManualAssignmentOtherEpisodeOfProtectedWork(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, true)
}
func runManualAssignmentFixture(t *testing.T, unknownMove, reviewKnown, preflight, historical bool) {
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
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:1:S01E01','tv:1',1,1,'2020-01-01'),('tv:1:S01E02','tv:1',1,2,'2020-01-01'),('tv:1:S01E03','tv:1',1,3,'2020-01-01');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,state,title,created_at,updated_at) VALUES('anchor','tv:1','tmdb_alias','17','active','alias','x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at) VALUES('redirect','anchor','tmdb_alias','17',2,8,'tv:1:S01E02','active','x')`)
	if historical {
		// Exact finite pair means the held episode stays protected without
		// freezing the entire work. No protection is deleted to allow E02.
		core(`INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at) VALUES('held-pair','anchor','tmdb_alias','17',2,9,'tv:1:S01E03','active','x');
		INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('old','2020-01-01T00:00:00Z','tv:1',1,3,'2020-01-01',1)`)
	}
	var lists, moves, receives atomic.Int32
	var movedFile atomic.Value
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/files/getid":
			fmt.Fprint(w, `{"state":true,"id":"71"}`)
		case "/files":
			lists.Add(1)
			name := "unclear.E9999.720p.mkv"
			if reviewKnown || historical {
				name = "fixture.S01E01.720p.mkv"
			}
			fmt.Fprintf(w, `{"state":true,"data":[{"fid":"001","cid":"71","pc":"pc-secret","n":%q,"s":1000},{"fid":"002","cid":"71","pc":"pc-secret2","n":"unrelated.E9999.1080p.mkv","s":2000},{"fid":"003","cid":"71","pc":"pc-old","n":"old-unknown.mkv","s":3000}]}`, name)
		case "/files/move":
			moves.Add(1)
			_ = r.ParseForm()
			movedFile.Store(r.Form.Encode())
			if unknownMove {
				fmt.Fprint(w, `{"state":false}`)
				return
			}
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
	run := parseFixtureJob(t, req("POST", "temp-import/runs", fmt.Sprintf(`{"scopeToken":%q,"reviewOnly":%t}`, scope.ScopeToken, reviewKnown), 202))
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
	tgExec(t, s, `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,received_files_json,created_at,updated_at) VALUES('prior-unknown','share_receive','old-link','','old-key','/Temp/prior','unknown_remote','[{"id":"003","pickcode":"private"}]','x','x')`)
	old := req("GET", "temp-import/runs/"+run+"/groups/3", "", 200)
	if strings.Contains(old, `"canChoose":true`) {
		t.Fatal(old)
	}
	path := "temp-import/runs/" + run + "/groups/1"
	var v struct {
		Revision  uint64
		CanChoose bool
		Options   []any
	}
	resp := req("GET", path, "", 200)
	if strings.Contains(resp, "pc-secret") || strings.Contains(resp, "account-original") {
		t.Fatal(resp)
	}
	if json.Unmarshal([]byte(resp), &v) != nil || !v.CanChoose || len(v.Options) != 1 {
		t.Fatal(resp)
	}
	before := lists.Load()
	if inbox := req("GET", "reviews/inbox?decisionId=import:"+run+":1", "", 200); !strings.Contains(inbox, `"total":1`) || !strings.Contains(inbox, `"reason":"selection_required"`) {
		t.Fatal(inbox)
	}
	plan := func(tmdb, season, ep int, retry bool, status int) string {
		return req("POST", path+"/plan", fmt.Sprintf(`{"revision":%d,"fileId":"1","subscriptionId":"sub","kind":"tv","tmdbId":%d,"season":%d,"episode":%d,"retry":%t}`, v.Revision, tmdb, season, ep, retry), status)
	}
	plan(17, 2, 9, false, 409)

	raw := plan(17, 2, 8, false, 200)
	var p struct {
		PlanToken       string
		Episode, Season int
		TMDBID          int
	}
	json.Unmarshal([]byte(raw), &p)
	if p.PlanToken == "" || p.Episode != 2 || p.Season != 1 || p.TMDBID != 1 {
		t.Fatal(raw)
	}
	// Mapping modification remains a distinct adversarial fixture.
	if !historical {
		core("UPDATE episode_redirect SET canonical_episode_id='tv:1:S01E03',updated_at='y' WHERE id='redirect'")
		req("POST", path+"/import", fmt.Sprintf(`{"planToken":%q}`, p.PlanToken), 409)
		core("UPDATE episode_redirect SET canonical_episode_id='tv:1:S01E02',updated_at='z' WHERE id='redirect'")
	}
	// Exact target/alias and account frozen again.
	raw = plan(17, 2, 8, false, 200)
	json.Unmarshal([]byte(raw), &p)
	wrong := deps
	wrong.AccountBinding = "other"
	orch.SetDelivery(wrong)
	req("POST", path+"/import", fmt.Sprintf(`{"planToken":%q}`, p.PlanToken), 409)
	orch.SetDelivery(deps)
	if lists.Load() != before || moves.Load() != 0 {
		t.Fatal("preview or rejection touched provider")
	}
	cmd := fmt.Sprintf(`{"planToken":%q}`, p.PlanToken)
	if preflight {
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
		first := parseFixtureJob(t, req("POST", path+"/import", cmd, 202))
		core("UPDATE subscription SET status='paused' WHERE id='sub'")
		close(gate)
		waitFixtureJob(t, s, first, "failed")
		if moves.Load() != 0 || lists.Load() != before {
			t.Fatal("preflight failure made provider I/O")
		}
		core("UPDATE subscription SET status='active' WHERE id='sub'")
		resp := req("GET", path, "", 200)
		json.Unmarshal([]byte(resp), &v)
		if !v.CanChoose {
			t.Fatal(resp)
		}
		plan(1, 1, 1, true, 409)
		raw := plan(17, 2, 8, true, 200)
		json.Unmarshal([]byte(raw), &p)
		retryCmd := fmt.Sprintf(`{"planToken":%q}`, p.PlanToken)
		next := parseFixtureJob(t, req("POST", path+"/retry", retryCmd, 202))
		if next == first {
			t.Fatal("retry must have separate job")
		}
		waitFixtureJob(t, s, next, "succeeded")
		if moves.Load() != 1 || receives.Load() != 0 {
			t.Fatal("safe retry did not execute exactly once")
		}
		return
	}
	id := parseFixtureJob(t, req("POST", path+"/import", cmd, 202))
	if again := parseFixtureJob(t, req("POST", path+"/import", cmd, 202)); id != again {
		t.Fatal("duplicate click")
	}
	if unknownMove {
		waitFixtureJob(t, s, id, "failed")
		if again := parseFixtureJob(t, req("POST", path+"/import", cmd, 202)); again != id {
			t.Fatal("unknown replay changed job")
		}
		raw := req("GET", path, "", 200)
		if strings.Contains(raw, `"canChoose":true`) || strings.Contains(raw, `"canRetry":true`) {
			t.Fatal(raw)
		}
		req("POST", path+"/retry", cmd, 409)
		if moves.Load() != 1 || receives.Load() != 0 {
			t.Fatal("uncertain move replayed")
		}
		var n int
		if err := d.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution WHERE state='unknown_remote' AND id<>'prior-unknown'").Scan(&n); err != nil || n != 1 {
			t.Fatal(n, err)
		}
		return
	}
	waitFixtureJob(t, s, id, "succeeded")
	if again := parseFixtureJob(t, req("POST", path+"/import", cmd, 202)); id != again {
		t.Fatal("duplicate completed click")
	}
	if moves.Load() != 1 || receives.Load() != 0 || !strings.Contains(movedFile.Load().(string), "001") {
		t.Fatalf("moves %d receives %d", moves.Load(), receives.Load())
	}
	tgCount(t, s, "job_run WHERE job_kind='temp_import_group_action'", 1)
	var target string
	if err := d.Core.ReadDB().QueryRow("SELECT episode_id FROM media_asset").Scan(&target); err != nil || target != "tv:1:S01E02" {
		t.Fatal(target, err)
	}
	var receipts int
	if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&receipts); err != nil || receipts != 1 {
		t.Fatal(receipts, err)
	}
	if rawReceipt(run) != originalReceipt {
		t.Fatal("original run changed")
	}
	reply := req("GET", path, "", 200)
	if !strings.Contains(reply, `"status":"imported"`) || !strings.Contains(reply, `"canChoose":false`) {
		t.Fatal(reply)
	}
	req("POST", path+"/retry", cmd, 409)
	req("GET", "jobs/"+id, "", 200)
	if inbox := req("GET", "reviews/inbox?decisionId=import:"+run+":1", "", 200); !strings.Contains(inbox, `"total":0`) {
		t.Fatal(inbox)
	}
	core("INSERT OR IGNORE INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('old','2020-01-01T00:00:00Z','tv:1',1,3,'2020-01-01',1)")
	path = "temp-import/runs/" + run + "/groups/2"
	json.Unmarshal([]byte(req("GET", path, "", 200)), &v)
	req("POST", path+"/plan", fmt.Sprintf(`{"revision":%d,"fileId":"2","subscriptionId":"sub","kind":"tv","tmdbId":1,"season":1,"episode":3,"retry":false}`, v.Revision), 409)
	req("POST", path+"/plan", fmt.Sprintf(`{"revision":%d,"fileId":"2","subscriptionId":"sub","kind":"tv","tmdbId":1,"season":1,"episode":2,"retry":false}`, v.Revision), 409)
	if moves.Load() != 1 {
		t.Fatal("blocked target moved")
	}
	if historical {
		var holds int
		if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM migration_episode_evidence WHERE hold=1 AND work_id='tv:1' AND season_number=1 AND episode_number=3").Scan(&holds); err != nil || holds != 1 {
			t.Fatal("hold changed", holds, err)
		}
	}
	// Legacy evidence lacking provider binding remains readable and non-actionable.
	tgExec(t, s, `INSERT INTO job_run(id,job_kind,lane,status,payload_json,created_at,updated_at) VALUES('legacy-import','temp_import_run','express','succeeded','{"groups":[{"groupId":"same-old","folder":"fiction","status":"selection_required","fileCount":1}]}','x','x')`)
	legacy := req("GET", "temp-import/runs/legacy-import/groups/same-old", "", 200)
	if strings.Contains(legacy, `"canChoose":true`) {
		t.Fatal(legacy)
	}
}
