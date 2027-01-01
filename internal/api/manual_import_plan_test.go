package api

import (
	"automedia/internal/adapter/strm"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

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
func TestManualDestinationPreflightPendingAndPolicy(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false, "pending")
}
func TestManualDestinationQueuedRootChange(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false, "queued_swap")
}
func TestManualDestinationAcceptedMoveRootChange(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false, "move_swap")
}
func TestManualDestinationConcurrentQuarantine(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false, "lease")
}
func TestManualDestinationReconcilesPendingQuarantine(t *testing.T) {
	runManualAssignmentFixture(t, false, false, false, false, "reconcile")
}
func TestLegacyExactManualReviewRootChange(t *testing.T) {
	runManualAssignmentFixture(t, false, true, false, false, "legacy_swap")
}

func runManualAssignmentFixture(t *testing.T, unknownMove, reviewKnown, preflight, historical bool, scenarios ...string) {
	scenario := ""
	if len(scenarios) > 0 {
		scenario = scenarios[0]
	}
	local, e := filepath.EvalSymlinks(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	if scenario == "lease" || scenario == "reconcile" {
		if os.Geteuid() == 0 {
			t.Skip("exclusive service root requires non-root UID")
		}
		if e = os.Chmod(local, 0700); e != nil {
			t.Fatal(e)
		}
		id, e := dirIdentity(local)
		if e != nil {
			t.Fatal(e)
		}
		t.Setenv(strm.ExclusiveRootEnv, fmt.Sprintf("v1:%d:%s:%s", os.Geteuid(), id, local))
	}
	s, d, c, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(local)+`}`)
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
	moveStarted, moveRelease := make(chan struct{}), make(chan struct{})
	swapRoot := func() error {
		if err := os.Rename(local, local+"-old"); err != nil {
			return err
		}
		return os.Mkdir(local, 0700)
	}
	t.Cleanup(func() { _ = os.RemoveAll(local + "-old") })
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
			if scenario == "lease" {
				close(moveStarted)
				<-moveRelease
			}
			if scenario == "move_swap" {
				if e := swapRoot(); e != nil {
					t.Error(e)
					w.WriteHeader(500)
					return
				}
			}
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
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: local})
	if err != nil {
		t.Fatal(err)
	}
	deps := orchestrator.DeliveryDeps{Executor: pipeline.NewExecutor(provider, provider, coord, paths, orchestrator.NewSQLiteIntentStore(d), nil, nil, nil), AccountBinding: "account-original", PlayBaseURL: "http://fixture.invalid/play"}
	orch.SetDelivery(deps)
	var q *qFixture
	var qPlan qRecord
	if scenario == "lease" || scenario == "reconcile" {
		q = &qFixture{s, t, d, c, csrf, local, filepath.Join(local, "unregistered.strm"), ""}
		if e := os.WriteFile(q.path, []byte(strmPayload), 0600); e != nil {
			t.Fatal(e)
		}
		q.rescan()
		qPlan = q.plan()
	}
	web := httptest.NewServer(s.Handler())
	defer web.Close()
	req := func(method, path, body string, status int) string {
		t.Helper()
		r, e := http.NewRequest(method, web.URL+"/api/v1/"+path, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		r.AddCookie(c)
		r.Header.Set("X-CSRF-Token", csrf)
		r.Header.Set("Content-Type", "application/json")
		w, e := web.Client().Do(r)
		if e != nil {
			t.Fatal(e)
		}
		defer w.Body.Close()
		b, e := io.ReadAll(w.Body)
		if e != nil || w.StatusCode != status {
			t.Fatalf("%s got %d want %d %s (%v)", path, w.StatusCode, status, b, e)
		}
		return string(b)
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
	if scenario != "lease" && scenario != "reconcile" {
		tgExec(t, s, `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,received_files_json,created_at,updated_at) VALUES('prior-unknown','share_receive','old-link','','old-key','/Temp/prior','unknown_remote','[{"id":"003","pickcode":"private"}]','x','x')`)
		old := req("GET", "temp-import/runs/"+run+"/groups/3", "", 200)
		if strings.Contains(old, `"canChoose":true`) {
			t.Fatal(old)
		}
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
	if scenario == "legacy_swap" {
		if !strings.Contains(resp, `"canImport":true`) {
			t.Fatal(resp)
		}
		cmd := fmt.Sprintf(`{"revision":%d,"tmdbId":1,"kind":"tv","season":1,"episode":1,"fileId":"1"}`, v.Revision)
		if err := swapRoot(); err != nil {
			t.Fatal(err)
		}
		req("POST", path+"/import", cmd, 409)
		if lists.Load() != before || moves.Load() != 0 {
			t.Fatal("stale compatibility review contacted provider")
		}
		return
	}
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
	if scenario == "pending" {
		// All unfinished local operations must block before provider I/O, not
		// merely fail when a receipt transaction eventually touches the path.
		core(fmt.Sprintf("INSERT INTO strm_quarantine(id,actor,principal,root,path,manifest,digest,state,expiry,updated) VALUES('q','user','owner',%s,%s,'{}','x','moving',9999999999,1)", manualSQLLiteral(local), manualSQLLiteral(filepath.Join(local, "not-present.strm"))))
		for _, state := range []string{"moving", "restoring", "review"} {
			core("UPDATE strm_quarantine SET state='" + state + "' WHERE id='q'")
			req("POST", path+"/import", cmd, 409)
			plan(17, 2, 8, false, 409)
		}
		core("UPDATE strm_quarantine SET state='rejected' WHERE id='q'")
		core(fmt.Sprintf("INSERT INTO asset_restore_operation(id,actor,principal,root,path,old_asset,current_asset,manifest,digest,state,expiry,updated) VALUES('restore','user','owner',%s,%s,'old','new','{}','%s','executing',9999999999,1)", manualSQLLiteral(local), manualSQLLiteral(filepath.Join(local, "not-present.strm")), strings.Repeat("a", 64)))
		for _, state := range []string{"executing", "review"} {
			core("UPDATE asset_restore_operation SET state='" + state + "' WHERE id='restore'")
			req("POST", path+"/import", cmd, 409)
			plan(17, 2, 8, false, 409)
		}
		core("UPDATE asset_restore_operation SET state='not_executed' WHERE id='restore'")
		changed := deps
		changed.PlayBaseURL = "http://fixture.invalid/other-policy"
		orch.SetDelivery(changed)
		req("POST", path+"/import", cmd, 409)
		orch.SetDelivery(deps)
		// A newly observed canonical layout from a different episode cannot
		// silently retarget this still-unconsumed plan.
		remote := "/Media/剧集/fixture-alt {tmdb-1}/Season 1/other.mkv"
		mapped, e := paths.DeliverySTRM(remote, 0)
		if e != nil {
			t.Fatal(e)
		}
		core(fmt.Sprintf("INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES('layout-proof','tv:1','tv:1:S01E01','pan115','other-file',%s,%s,'active','x','x')", manualSQLLiteral(remote), manualSQLLiteral(mapped)))
		req("POST", path+"/import", cmd, 409)
		core("UPDATE media_asset SET status='missing' WHERE id='layout-proof'")
		if lists.Load() != before || moves.Load() != 0 {
			t.Fatal("local guard contacted provider")
		}
		// The original plan can be consumed only while the same policy and
		// root are current; reconciled terminal records no longer block it.
	}
	if scenario == "reconcile" {
		// Simulate a crash after moving under its own held exclusive lease.
		f, e := strm.OpenQuarantine(q.root, filepath.Base(q.path))
		if e != nil {
			t.Fatal(e)
		}
		// Capture the real authenticated admission actor before simulating the crash.
		request := httptest.NewRequest("GET", "/", nil)
		request.AddCookie(q.c)
		session, ok, e := q.v6.authenticate(request)
		if !ok || e != nil {
			f.Close()
			t.Fatal("fixture authentication failed", e)
		}
		admittedCtx := context.WithValue(t.Context(), consoleContextKey{}, session)
		if e = q.qSet(admittedCtx, qPlan.ID, "preview", "moving"); e != nil {
			f.Close()
			t.Fatal(e)
		}
		st, e := f.Source()
		if e != nil {
			f.Close()
			t.Fatal(e)
		}
		if e = f.Move(qPlan.ID, st, false); e != nil {
			f.Close()
			t.Fatal(e)
		}
		f.Close()
		req("POST", path+"/import", cmd, 409)
		if moves.Load() != 0 || lists.Load() != before {
			t.Fatal("pending quarantine contacted provider")
		}
		assertState(t, q.call("/"+qPlan.ID+"/reconcile", map[string]string{"digest": qPlan.Digest}), "held")
		// The same still-valid plan can now be consumed.
	}
	if scenario == "queued_swap" {
		gate, started := make(chan struct{}), make(chan struct{})
		if e := jc.Submit(jobcenter.Job{ID: "root-change-gate", Lane: jobcenter.LaneExpress, Run: func(c context.Context) error {
			close(started)
			select {
			case <-gate:
			case <-c.Done():
			}
			return nil
		}}); e != nil {
			t.Fatal(e)
		}
		<-started
		first := parseFixtureJob(t, req("POST", path+"/import", cmd, 202))
		if e := swapRoot(); e != nil {
			close(gate)
			t.Fatal(e)
		}
		close(gate)
		waitFixtureJob(t, s, first, "failed")
		if lists.Load() != before || moves.Load() != 0 || !strings.Contains(rawReceipt(first), "blocked_destination") {
			t.Fatal("queued stale root executed")
		}
		if parseFixtureJob(t, req("POST", path+"/import", cmd, 202)) != first {
			t.Fatal("stale plan replay changed job")
		}
		req("POST", path+"/retry", cmd, 409)
		return
	}
	if scenario == "lease" {
		// Even an unreserved exclusive lock prevents confirmation, and the
		// worker's shared lease in turn prevents actual quarantine reservation.
		hold, e := strm.RootLease(local, true)
		if e != nil {
			t.Fatal(e)
		}
		req("POST", path+"/import", cmd, 409)
		hold.Close()
	}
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
	if scenario == "lease" {
		select {
		case <-moveStarted:
		case <-time.After(5 * time.Second):
			close(moveRelease)
			t.Fatal("delivery did not start")
		}
		held, err := strm.RootLease(local, true)
		if err == nil {
			held.Close()
			close(moveRelease)
			t.Fatal("delivery did not hold the shared inode lease")
		}
		result := q.confirm(qPlan)
		close(moveRelease)
		if result.Code != 409 {
			t.Fatal("quarantine reserved while delivery leased", result.Code, result.Body.String())
		}
		qBytes(t, q.path, strmPayload)
	}
	if again := parseFixtureJob(t, req("POST", path+"/import", cmd, 202)); id != again {
		t.Fatal("duplicate click")
	}
	if unknownMove || scenario == "move_swap" {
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
		if scenario == "move_swap" {
			if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&n); err != nil || n != 0 {
				t.Fatal("root change credited receipt", n, err)
			}
			entries, err := os.ReadDir(local)
			if err != nil || len(entries) != 0 {
				t.Fatal("wrote replacement root", entries, err)
			}
		}
		return
	}
	waitFixtureJob(t, s, id, "succeeded")
	if scenario == "lease" {
		// The exact committed local-adopt now has no staging cleanup to do.
		// The original blocked quarantine confirmation can really execute.
		assertState(t, q.confirm(qPlan), "held")
	}
	if again := parseFixtureJob(t, req("POST", path+"/import", cmd, 202)); id != again {
		t.Fatal("duplicate completed click")
	}
	if moves.Load() != 1 || receives.Load() != 0 || !strings.Contains(movedFile.Load().(string), "001") {
		t.Fatalf("moves %d receives %d", moves.Load(), receives.Load())
	}
	tgCount(t, s, "job_run WHERE job_kind='temp_import_group_action'", 1)
	tgCount(t, s, "transfer_execution WHERE transfer_mode='local_adopt' AND state='cleaned'", 1)
	var target string
	if err := d.Core.ReadDB().QueryRow("SELECT episode_id FROM media_asset WHERE status='active'").Scan(&target); err != nil || target != "tv:1:S01E02" {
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

func manualSQLLiteral(s string) string { return "'" + strings.ReplaceAll(s, "'", "''") + "'" }
