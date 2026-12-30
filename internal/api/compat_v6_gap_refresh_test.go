package api

import (
	"context"
	"database/sql"
	"encoding/json"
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
		JobID         string
		JobIDs        []string
		AcceptedCount int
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
}
