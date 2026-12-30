package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"testing"

	"automedia/internal/storage/db"
)

// Use the real v7 schema; no workers, provider, filesystem scan or network.
func readModelServer(t *testing.T) *Server {
	t.Helper()
	d, err := db.OpenDualStore(context.Background(), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { d.Close(context.Background()) })
	return &Server{store: d}
}

func projectRead(t *testing.T, fn http.HandlerFunc, path, id string, target any) {
	t.Helper()
	r := httptest.NewRequest("GET", path, nil)
	r.SetPathValue("id", id)
	w := httptest.NewRecorder()
	fn(w, r)
	if w.Code != 200 {
		t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
	}
	if err := json.Unmarshal(w.Body.Bytes(), target); err != nil {
		t.Fatal(err)
	}
}

func TestJobsFilterBeforeSeekPagination(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	insert := func(tx *sql.Tx, id, st, dt string) error {
		_, err := tx.Exec("INSERT INTO job_run(id,job_kind,status,created_at,updated_at) VALUES(?, 'library_scan', ?, ?, ?)", id, st, dt, dt)
		return err
	}
	if err := s.store.Runtime.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		for n := 0; n < 103; n++ {
			if err := insert(tx, fmt.Sprintf("s-%03d", n), "succeeded", "2025-01-03"); err != nil {
				return err
			}
		}
		for _, id := range []string{"f-a", "f-c", "f-b", "f-d"} {
			if err := insert(tx, id, "failed", "2025-01-02"); err != nil {
				return err
			}
		}
		return insert(tx, "cancel", "cancelled", "2025-01-01")
	}); err != nil {
		t.Fatal(err)
	}
	type page struct {
		Items      []struct{ ID, State string }
		NextCursor *string
	}
	base := "/api/v1/jobs?states=failed,cancelled&limit=2"
	var all []string
	var p page
	for i, path := 0, base; i < 4; i++ {
		p = page{}
		projectRead(t, s.handleV6JobsList, path, "", &p)
		for _, item := range p.Items {
			all = append(all, item.ID)
		}
		if i == 0 {
			if p.NextCursor == nil || len(p.Items) != 2 {
				t.Fatalf("older failed rows lost behind newer successes: %+v", p)
			}
			// A newer insert between reads must not duplicate or skip an old boundary.
			if err := s.store.Runtime.Write(ctx, func(_ context.Context, tx *sql.Tx) error { return insert(tx, "new", "failed", "2025-01-04") }); err != nil {
				t.Fatal(err)
			}
		}
		if p.NextCursor == nil {
			break
		}
		path = base + "&cursor=" + url.QueryEscape(*p.NextCursor)
	}
	if !slices.Equal(all, []string{"f-d", "f-c", "f-b", "f-a", "cancel"}) || p.NextCursor != nil {
		t.Fatalf("unstable pages: %v cursor %v", all, p.NextCursor)
	}
	w := httptest.NewRecorder()
	s.handleV6JobsList(w, httptest.NewRequest("GET", base+"&cursor=invalid", nil))
	if w.Code != 400 {
		t.Fatalf("invalid cursor status %v", w.Code)
	}
}

func TestLibraryCoverageUsesAiredScopedEpisodes(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	if err := s.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`
  INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES ('tv:1','tv',1,'Sample','2020-01-01'),('tv:2','tv',2,'Other','2020-01-01');
  INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES
  ('e1','tv:1',1,1,'2019-01-01'),('e2','tv:1',1,2,'2019-01-01'),('e3','tv:1',1,3,'2019-01-01'),
  ('future','tv:1',1,4,'2099-01-01'),('nodate','tv:1',1,5,''),('bad','tv:1',1,6,'2020-02-31'),
  ('special','tv:1',0,1,'2019-01-01'),('season2','tv:1',2,1,'2019-01-01'),('other','tv:2',1,2,'2019-01-01');
  INSERT INTO subscription(id,work_id,season_number,status,quality_policy_json,created_at,updated_at) VALUES
  ('s1','tv:1',1,'active','{"start_episode":2}','2020','2020'),('s2','tv:1',NULL,'active','{"startEpisode":3}','2020','2020'),
  ('s3','tv:1',2,'paused','{}','2020','2020'),('s4','tv:1',0,'archived','{}','2020','2020');
  INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES
  ('a1','tv:1','e1','1','/1','/1.strm','active','2020','2020'),('a3','tv:1','e3','3','/3','/3.strm','active','2020','2020'),
  ('a3b','tv:1','e3','33','/33','/33.strm','active','2020','2020'),('a2','tv:1','e2','2','/2','/2.strm','replaced','2020','2020');`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	type item struct {
		ID                                                             string
		PresentEpisodeCount, ExpectedEpisodeCount, MissingEpisodeCount int
		ExpectedEpisodeCountKnown                                      bool
		Status                                                         string
	}
	var detail struct {
		item
		Episodes []struct {
			Season, Episode  int
			AirState, Status string
			Aired            bool
		}
		SubscriptionScopes, GapScopes []struct {
			SubscriptionId string
			StartEpisode   int
		}
	}
	projectRead(t, s.handleV6LibraryDetail, "/api/v1/library/tv:1", "tv:1", &detail)
	if detail.ExpectedEpisodeCount != 2 || detail.PresentEpisodeCount != 2 || detail.MissingEpisodeCount != 1 || detail.ExpectedEpisodeCountKnown || detail.Status != "partial" || len(detail.Episodes) != 8 {
		t.Fatalf("detail inventory = %+v", detail)
	}
	want := map[int]string{1: "due", 2: "due", 3: "due", 4: "scheduled", 5: "unknown", 6: "unknown"}
	for _, e := range detail.Episodes {
		if e.Season == 1 && (e.AirState != want[e.Episode] || e.Aired != (want[e.Episode] == "due") || (e.Status == "completed") != (e.Episode == 1 || e.Episode == 3)) {
			t.Fatalf("incorrect episode %+v", e)
		}
	}
	if len(detail.GapScopes) != 2 || len(detail.SubscriptionScopes) != 3 || detail.GapScopes[0].StartEpisode != 2 {
		t.Fatalf("scopes = %+v / %+v", detail.SubscriptionScopes, detail.GapScopes)
	}
	var wall struct{ Items []item }
	projectRead(t, s.handleV6LibraryList, "/api/v1/library?kind=tv&status=partial", "", &wall)
	if len(wall.Items) != 1 || wall.Items[0] != detail.item {
		t.Fatalf("list/detail diverge: %+v / %+v", wall.Items, detail.item)
	}
	var unknown item
	projectRead(t, s.handleV6LibraryDetail, "/api/v1/library/tv:2", "tv:2", &unknown)
	if unknown.ExpectedEpisodeCountKnown || unknown.MissingEpisodeCount != 0 {
		t.Fatalf("unsubscribed data counted as required: %+v", unknown)
	}
	var gaps struct {
		Items []struct{ Season, Episode int }
	}
	projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps?subscriptionId=s1", "", &gaps)
	if len(gaps.Items) != 1 || gaps.Items[0].Episode != 2 {
		t.Fatalf("actionable gaps must agree with scope and air dates: %+v", gaps)
	}
}
