package api

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/pathmap"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/runtime/orchestrator"
)

func TestPackCommitUsesEffectivePathAndNeverReportsUnwrittenTransfer(t *testing.T) {
	s, ds, cookie, csrf := settingsHTTP(t)
	ctx := context.Background()
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	s.orch = orchestrator.New(ds, jc, nil, nil, orchestrator.Config{})
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x'); INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','x','x'); INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:1:S01E01','tv:1',1,1,'2020-01-01'),('tv:1:S01E02','tv:1',1,2,'2020-01-01')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	set := func(root string) {
		t.Helper()
		now, err := s.configStore.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		w := configReq(s, "PATCH", "/api/v1/settings", fmt.Sprintf(`{"expectedRevision":%d,"changes":{"tempDir":%q}}`, now.Revision, root), cookie, csrf)
		if w.Code != 200 {
			t.Fatalf("patch %d %s", w.Code, w.Body.String())
		}
	}
	recreate := func() {
		v, err := s.configStore.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		s.AttachSettings(s.configStore, v)
	}
	set("/user-staging")
	recreate()
	set("/different-on-next-restart")
	var posts, lists, moves, deletes atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			fmt.Fprint(w, `{"state":true,"data":{"list":[{"fid":"9","n":"fixture.S01E01.mkv","cid":"0","s":1000}]}}`)
		case "/share/receive":
			posts.Add(1)
			if r.FormValue("file_id") != "9" {
				t.Error("wrong selection")
			}
			fmt.Fprint(w, `{"state":true}`)
		case "/files/getid":
			if strings.HasSuffix(r.URL.Query().Get("path"), "人工入库") {
				fmt.Fprint(w, `{"state":true,"id":"71"}`)
			} else {
				fmt.Fprint(w, `{"state":true,"id":"70"}`)
			}
		case "/files":
			if r.URL.Query().Get("cid") == "71" {
				fmt.Fprint(w, `{"state":true,"data":[{"fid":"777","cid":"71","pc":"pc2","n":"fixture.S01E02.mkv","s":1000}]}`)
				return
			}
			if lists.Add(1) == 1 {
				fmt.Fprint(w, `{"state":true,"data":[]}`)
				return
			}
			fmt.Fprint(w, `{"state":true,"data":[{"fid":"99","cid":"70","pc":"pc1","n":"fixture.S01E01.mkv","s":1000}]}`)
		case "/files/move":
			moves.Add(1)
			fmt.Fprint(w, `{"state":true}`)
		case "/files/edit":
			fmt.Fprint(w, `{"state":true}`)
		case "/rb/delete":
			deletes.Add(1)
			fmt.Fprint(w, `{"state":false}`)
		default:
			t.Errorf("unexpected %s", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	defer jc.Drain(ctx)
	coord := pan115.NewCoordinator(0, nil)
	client := pan115.NewClient(pan115.ClientConfig{WebAPIBase: srv.URL}, coord)
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: s.effectiveConfig.String("tempDir"), LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	s.orch.SetDelivery(orchestrator.DeliveryDeps{Executor: pipeline.NewExecutor(client, client, coord, paths, orchestrator.NewSQLiteIntentStore(ds), nil, nil, nil), AccountBinding: "sandbox", PlayBaseURL: "https://player.invalid/proxy/play"})
	call := func(method, path, body string, status int) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, body, cookie, csrf)
		if w.Code != status {
			t.Fatalf("%s %d %s", path, w.Code, w.Body.String())
		}
		return w.Body.String()
	}
	wait := func(id string) {
		t.Helper()
		for i := 0; i < 300; i++ {
			var state, msg string
			if err := ds.Runtime.ReadDB().QueryRow("SELECT status,last_error FROM job_run WHERE id=?", id).Scan(&state, &msg); err != nil {
				t.Fatal(err)
			}
			if state == "failed" {
				t.Fatal(msg)
			}
			if state == "succeeded" {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		t.Fatal("job timeout")
	}
	base := "subscriptions/sub/pack/"
	call("POST", base+"commit", `{"url":"https://115.com/s/fixture","operationId":"x","selections":[{"fileId":"9"}]}`, 422)
	preview := call("POST", "message/preview", `{"text":"fixture https://115.com/s/fixture"}`, 200)
	if !strings.Contains(preview, `"fills":[{`) || !strings.Contains(preview, `"transferType":"share"`) {
		t.Fatal(preview)
	}
	receipt := call("POST", "message/commit", `{"text":"fixture https://115.com/s/fixture","operationId":"op","selections":[{"url":"https://115.com/s/fixture","subscriptionId":"sub","action":"scan_share"}]}`, 202)
	if receipt != call("GET", "message/operations/op", "", 200) {
		t.Fatal("receipt changed")
	}
	var out struct{ ScanJobs []struct{ JobID string } }
	if json.Unmarshal([]byte(receipt), &out) != nil || len(out.ScanJobs) != 1 {
		t.Fatal(receipt)
	}
	scan := out.ScanJobs[0].JobID
	wait(scan)
	if p := call("GET", base+"scan/"+scan, "", 200); !strings.Contains(p, `"matchedCount":1`) {
		t.Fatal(p)
	}
	if !strings.Contains(call("GET", base+"scan", "", 200), scan) {
		t.Fatal("not resumable")
	}
	body := fmt.Sprintf(`{"url":"https://115.com/s/fixture","scanId":%q,"operationId":"operation","selections":[{"taskId":"tv:1:S01E01","fileId":"9","fileName":"fixture.S01E01.mkv"}]}`, scan)
	call("POST", base+"commit", strings.Replace(body, "S01E01.mkv", "S01E02.mkv", 1), 422)
	accepted := call("POST", base+"commit", body, 200)
	wait(opKey("packop", "operation"))
	call("POST", base+"commit", body, 422)
	var tr struct {
		TransferID   string
		EpisodeCount int
	}
	if json.Unmarshal([]byte(accepted), &tr) != nil || tr.EpisodeCount != 1 || !strings.Contains(call("GET", base+"operations/operation", "", 200), tr.TransferID) {
		t.Fatal(accepted)
	}
	var dir, state, strm string
	if err := ds.Runtime.ReadDB().QueryRow("SELECT isolated_dir_path,state FROM transfer_execution WHERE id=?", tr.TransferID).Scan(&dir, &state); err != nil || dir != "/user-staging/_am_job_"+tr.TransferID || state != "ready" {
		t.Fatal(dir, state, err)
	}
	if err := ds.Core.ReadDB().QueryRow("SELECT strm_path FROM media_asset WHERE episode_id='tv:1:S01E01' AND status='active'").Scan(&strm); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(strm); err != nil || strings.TrimSpace(string(data)) != "https://player.invalid/proxy/play/pc1" {
		t.Fatal(string(data), err)
	}
	var scope struct{ ScopeToken string }
	if err := json.Unmarshal([]byte(call("GET", "temp-import/sources", "", 200)), &scope); err != nil {
		t.Fatal(err)
	}
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES('ti_prior','express','temp_import_run',?,'null','failed',10,'1','1')`, scope.ScopeToken)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if s.resumableImport(ctx, "scope_changed") != "" || !strings.Contains(call("GET", "temp-import/sources", "", 200), `"resumeExisting":true`) {
		t.Fatal("恢复范围不符")
	}
	var task struct{ JobID string }
	if err := json.Unmarshal([]byte(call("POST", "temp-import/runs", fmt.Sprintf(`{"scopeToken":%q}`, scope.ScopeToken), 202)), &task); err != nil {
		t.Fatal(err)
	}
	if task.JobID != "ti_prior" {
		t.Fatal(task.JobID)
	}
	wait(task.JobID)
	if groups := call("GET", "temp-import/runs/"+task.JobID+"/groups", "", 200); !strings.Contains(groups, `"status":"imported"`) {
		t.Fatal(groups)
	}
	if posts.Load() != 1 || lists.Load() != 2 || moves.Load() != 2 || deletes.Load() != 1 {
		t.Fatal(posts.Load(), lists.Load(), moves.Load(), deletes.Load())
	}

}
