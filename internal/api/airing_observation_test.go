package api

import (
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestSubscriptionHTTPShowsFreshAiringWithoutMakingHistoricalTargetsActionable(t *testing.T) {
	ctx := context.Background()
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "true")
	d, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer d.Close(ctx)
	srv := NewServer(nil, nil, nil, "", "test")
	srv.AttachStore(d)
	st := settings.New(d.Core)
	snapshot, err := st.Bootstrap(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	srv.AttachSettings(st, snapshot)
	now := time.Now().Unix()
	err = d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:74','tv',74,'fixture','x');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:74','active','x','x');
 INSERT INTO migration_episode_evidence VALUES('sub','x','tv:74',2,37,'2026-01-01','fixture',1);
 INSERT INTO airing_observation(work_id,tmdb_id,season,observed,outcome,payload) VALUES('tv:74',74,-1,?,'complete','[{"id":88,"n":2,"count":1}]'),('tv:74',74,2,?,'complete','[{"id":42,"season_number":2,"episode_number":36,"show_id":74,"air_date":"2026-01-01"}]');`, now, now)
		return e
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	check := func(want bool) {
		t.Helper()
		r, e := http.Get(ts.URL + "/api/v1/subscriptions/sub")
		if e != nil {
			t.Fatal(e)
		}
		defer r.Body.Close()
		var data struct {
			ExpectedCount     int
			Episodes          []any
			AiringObservation *struct {
				State                                 string
				Held, UnmatchedHeld, UnverifiedAiring int
				Unregistered                          []struct{ Season, Episode int }
			}
		}
		if e = json.NewDecoder(r.Body).Decode(&data); e != nil || r.StatusCode != 200 {
			t.Fatal(e, r.StatusCode)
		}
		v := data.AiringObservation
		if want && (v == nil || v.State != "partial" || v.Held != 0 || v.UnmatchedHeld != 1 || v.UnverifiedAiring != 1 || len(v.Unregistered) != 1 || v.Unregistered[0].Season != 2 || v.Unregistered[0].Episode != 36) || !want && v != nil || len(data.Episodes) != 0 || data.ExpectedCount != 0 {
			t.Fatalf("%+v", data)
		}
	}
	check(false)
	next, e := st.Apply(ctx, snapshot.Revision, []settings.Change{{Key: "observeSubscriptionAiring", Value: json.RawMessage("true")}})
	if e != nil {
		t.Fatal(e)
	}
	srv.AttachSettings(st, next)
	check(true)
}
