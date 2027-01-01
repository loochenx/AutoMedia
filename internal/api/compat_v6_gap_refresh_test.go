package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func TestGapRefreshExactSelectionAndDurableReplay(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	jc := jobcenter.New(jobcenter.DefaultConfig())
	// No provider, no real executor. Drain runs only these synthetic local jobs.
	jc.Start(1, 1)
	t.Cleanup(func() { jc.Drain(ctx) })
	s.orch = orchestrator.New(s.store, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'A','1'),('tv:2','tv',2,'B','1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES ('a1','tv:1',1,1,'2020-01-01'),('a2','tv:1',1,2,'2020-01-01'),('future','tv:1',1,3,'2099-01-01'),('unknown','tv:1',1,4,''),('invalid','tv:1',1,5,'2020-02-31'),('special','tv:1',0,1,'2020-01-01'),('b1','tv:2',1,1,'2020-01-01'),('b2','tv:2',1,2,'2020-01-01');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sa','tv:1',NULL,'active','1','1'),('sb','tv:2',1,'active','1','1');
 `)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	post := func(body string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		s.handleV6SubscriptionGapsRefresh(w, httptest.NewRequest("POST", "/api/v1/subscriptions/gaps/refresh", strings.NewReader(body)))
		return w
	}
	count := func() int {
		var n int
		if err := s.store.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM job_run").Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	for _, body := range []string{`{}`, `{`, `{"subscriptionId":"sa"}`, `{"taskIds":[]}`, `{"taskIds":["unknown"]}`, `{"taskIds":["future"]}`, `{"taskIds":["a1","invalid"]}`, `{"taskIds":["special"]}`, `{"taskIds":["nonexistent"]}`} {
		w := post(body)
		if w.Code != 400 && w.Code != 409 {
			t.Errorf("unexpected accepted %s -> %d %s", body, w.Code, w.Body.String())
		}
	}
	if count() != 0 {
		t.Fatal("rejected selection enqueued unrelated work")
	}
	const valid = `{"taskIds":["a2","b1","a2"],"requestId":"original"}`
	w := post(valid)
	var rec struct {
		JobID          string
		JobIDs         []string
		ArchivedJobIDs []string
		AcceptedCount  int
	}
	if w.Code != 202 || json.Unmarshal(w.Body.Bytes(), &rec) != nil || rec.AcceptedCount != 2 || len(rec.JobIDs) != 2 {
		t.Fatalf("selection receipt: %d %s", w.Code, w.Body.String())
	}
	if count() != 2 {
		t.Fatalf("expected 2 jobs, got %d", count())
	}
	// Complete both jobs and preserve the receipt's exact episode metadata.
	if err := jc.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	rows, err := s.store.Runtime.ReadDB().Query("SELECT json_extract(payload_json,'$.gap_episode_ids'),json_extract(payload_json,'$.planned_orders') FROM job_run ORDER BY json_extract(payload_json,'$.subscription_id')")
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for rows.Next() {
		var ids string
		var planned int
		if err := rows.Scan(&ids, &planned); err != nil {
			t.Fatal(err)
		}
		if planned != 1 {
			t.Fatalf("expanded plan count: %d", planned)
		}
		got = append(got, ids)
	}
	rows.Close()
	if strings.Join(got, ",") != `["a2"],["b1"]` {
		t.Fatalf("unexpected selected scope: %v", got)
	}
	// Reuse same requestId, including after scope changes, cannot enqueue again.
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("UPDATE subscription SET status='paused' WHERE id='sa'")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	replay := post(valid)
	if replay.Code != 202 || replay.Body.String() != w.Body.String() || count() != 2 {
		t.Fatalf("replay differs: %d %s", replay.Code, replay.Body.String())
	}
	lookup := httptest.NewRequest("GET", "/api/v1/subscriptions/gaps/refresh/original", nil)
	lookup.SetPathValue("request_id", "original")
	receipt := httptest.NewRecorder()
	s.handleV6GapRefreshReceipt(receipt, lookup)
	if receipt.Code != 200 || receipt.Body.String() != w.Body.String() {
		t.Fatalf("receipt after completion: %d %s", receipt.Code, receipt.Body.String())
	}

	wrong := post(`{"taskIds":["b2"],"requestId":"original"}`)
	if wrong.Code != 409 || count() != 2 {
		t.Fatal("changed request reused id")
	}
	// Restore and create an overlapping scope; old naked canonical IDs must not
	// be assigned to whichever subscription happened to update most recently.
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("UPDATE subscription SET status='active' WHERE id='sa'; INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sa2','tv:1',1,'active','1','1')")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if got := post(`{"taskIds":["a1"],"requestId":"ambiguous"}`); got.Code != 409 || count() != 2 {
		t.Fatalf("ambiguous scope accepted: %d %s", got.Code, got.Body.String())
	}
	// Partially deleting batch history must not alter the accepted count.
	if err := s.store.Runtime.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("DELETE FROM job_run WHERE id=?", rec.JobIDs[0])
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var partial struct {
		JobID                  string
		JobIDs, ArchivedJobIDs []string
		AcceptedCount          int
	}
	w = post(valid)
	if w.Code != 202 || json.Unmarshal(w.Body.Bytes(), &partial) != nil || partial.AcceptedCount != 2 || len(partial.JobIDs) != 1 || len(partial.ArchivedJobIDs) != 1 || partial.JobID != rec.JobIDs[1] || count() != 1 {
		t.Fatalf("partial cleanup lost receipt: %d %s", w.Code, w.Body.String())
	}
	cleared := httptest.NewRecorder()
	s.handleV6JobsClearFailed(cleared, httptest.NewRequest("POST", "/api/v1/jobs/clear-failed", nil))
	if count() != 1 {
		t.Fatalf("expected to retain the domain run after UI cleanup: %s", cleared.Body.String())
	}
	receipt = httptest.NewRecorder()
	s.handleV6GapRefreshReceipt(receipt, lookup)
	var archived struct {
		JobID                  string
		JobIDs, ArchivedJobIDs []string
		AcceptedCount          int
	}
	if receipt.Code != 200 || json.Unmarshal(receipt.Body.Bytes(), &archived) != nil || archived.AcceptedCount != 2 || len(archived.JobIDs) != 1 || len(archived.ArchivedJobIDs) != 1 || archived.JobID != rec.JobIDs[1] {
		t.Fatalf("archive receipt lost: %d %s", receipt.Code, receipt.Body.String())
	}
	w = post(valid)
	if w.Code != 202 || w.Body.String() != receipt.Body.String() || count() != 1 {
		t.Fatalf("archived replay enqueued: %d %s", w.Code, w.Body.String())
	}
	if w := post(`{"taskIds":["b2"],"requestId":"original"}`); w.Code != 409 || count() != 1 {
		t.Fatal("archive changed request reused id")
	}

}

func TestGapProjectionBoundTargetsAndPaginationBeyond500(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	t.Cleanup(func() { jc.Drain(ctx) })
	s.orch = orchestrator.New(s.store, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		if _, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'A','1');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('s1','tv:1',1,'active','1','1')`); err != nil {
			return err
		}
		for n := 1; n <= 533; n++ {
			if _, err := tx.Exec("INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES(?,'tv:1',1,?,'2020-01-01')", fmt.Sprintf("ep%d", n), n); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.store.Runtime.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		for n := 1; n <= 500; n++ {
			if _, err := tx.Exec(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,created_at,updated_at) VALUES(?,'tv:1',?,'subscription','s1','search','failed','1','1')`, fmt.Sprintf("ord%d", n), fmt.Sprintf("ep%d", n)); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	type gap struct {
		Episode        int
		TaskID         *string
		SearchTargetID *string
		CanSearch      bool
		Group, Reason  string
	}
	type page struct {
		Items             []gap
		Total, Searchable int
		Counts            map[string]int
	}
	list := func(path string) page { var p page; projectRead(t, s.handleV6SubscriptionGaps, path, "", &p); return p }
	a, b := list("/x?limit=30&offset=0&filter=waiting"), list("/x?limit=30&offset=30&filter=waiting")
	if a.Total != 33 || b.Total != 33 || len(a.Items) != 30 || len(b.Items) != 3 || a.Items[0].Episode != 501 || b.Items[0].Episode != 531 || a.Counts["all"] != 533 || a.Counts["unavailable"] != 500 {
		t.Fatalf("paging with filter: %d %d / %d %d; counts=%v", a.Total, b.Total, len(a.Items), len(b.Items), a.Counts)
	}
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sWhole','tv:1',NULL,'active','1','1');
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,status,created_at,updated_at) VALUES('un','tv:1','ep502','2','/2','unverified','1','1')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	good := list("/x?subscriptionId=s1&season=1&episode=501")
	un := list("/x?subscriptionId=s1&season=1&episode=502")
	if len(good.Items) != 1 || !good.Items[0].CanSearch || good.Items[0].SearchTargetID == nil {
		t.Fatalf("bound row=%+v", good)
	}
	if len(un.Items) != 1 || un.Items[0].CanSearch || un.Items[0].SearchTargetID != nil || un.Items[0].Group != "review" || !strings.Contains(un.Items[0].Reason, "库存待核实") {
		t.Fatalf("unverified row=%+v", un)
	}
	post := func(id, key string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		s.handleV6SubscriptionGapsRefresh(w, httptest.NewRequest("POST", "/x", strings.NewReader(fmt.Sprintf(`{"taskIds":[%q],"requestId":%q}`, id, key))))
		return w
	}
	if w := post(*good.Items[0].SearchTargetID, "bound"); w.Code != 202 {
		t.Fatalf("bound target rejected: %d %s", w.Code, w.Body.String())
	}
	if w := post("ep501", "ambiguous"); w.Code != 409 {
		t.Fatalf("legacy ambiguous target accepted: %d", w.Code)
	}
	if w := post(gapTargetID("s1", "ep502"), "unverified"); w.Code != 409 {
		t.Fatalf("unverified target accepted: %d", w.Code)
	}
	if w := post(gapTargetID("s1", "ep1"), "stale"); w.Code != 409 {
		t.Fatalf("locator bypassed task state: %d", w.Code)
	}
	if err := jc.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	var sub, targets string
	var n int
	if err := s.store.Runtime.ReadDB().QueryRow(`SELECT json_extract(payload_json,'$.subscription_id'),json_extract(payload_json,'$.gap_episode_ids'),(SELECT COUNT(*) FROM job_run) FROM job_run`).Scan(&sub, &targets, &n); err != nil {
		t.Fatal(err)
	}
	if sub != "s1" || targets != `["ep501"]` || n != 1 {
		t.Fatalf("bound search escaped: %s %s %d", sub, targets, n)
	}
}
