package api

import (
	"automedia/internal/catalogrecovery"
	"context"
	"database/sql"
	"testing"
)

func TestIndependentNativeUnknownDateCrossesSubscription(t *testing.T) {
	s := readModelServer(t)
	c := context.Background()
	err := s.store.Core.Write(c, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:74','tv',74,'local test','x');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('source','tv:74',1,'active','2020-01-01T00:00:00Z','x'),('fresh','tv:74',1,'active','2026-01-01T00:00:00Z','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('known-id-no-air','tv:74',1,5,'');`)
		if e != nil {
			return e
		}
		_, e = catalogrecovery.Project(c, tx, []catalogrecovery.Episode{{Sub: "source", Work: "tv:74", Season: 1, Number: 5, Air: "2022-01-01", Created: "2020-01-01T00:00:00Z"}}, false)
		return e
	})
	if err != nil {
		t.Fatal(err)
	}
	var p struct {
		MissingCount int
		Episodes     []struct{ AirState string }
	}
	projectRead(t, s.handleV6SubscriptionDetail, "/api/v1/subscriptions/fresh", "fresh", &p)
	t.Logf("new subscription with only undated native episode and no scoped historical evidence: missing=%d episodes=%+v", p.MissingCount, p.Episodes)
	if p.MissingCount != 0 {
		t.Error("historical date from different subscription counted for new subscription")
	}
}
func TestIndependentRoundtripEquivalentInstant(t *testing.T) {
	s := readModelServer(t)
	c := context.Background()
	src := []catalogrecovery.Episode{{Sub: "A", Work: "tv:8", Season: 1, Number: 4, Air: "2023-01-01", Created: "2022-09-01T04:00:00.10Z"}}
	e := s.store.Core.Write(c, func(c context.Context, tx *sql.Tx) error {
		_, x := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:8','tv',8,'fixture','x');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('A','tv:8',1,'active','2022-09-01T04:00:00.1Z','x');`)
		if x != nil {
			return x
		}
		_, x = catalogrecovery.Project(c, tx, src, false)
		return x
	})
	if e != nil {
		t.Fatal(e)
	}
	e = s.store.Core.Write(c, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("UPDATE subscription SET created_at='2022-09-01T12:00:00.100+08:00' WHERE id='A'")
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	var resp struct{ Total int }
	projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps", "", &resp)
	if resp.Total != 1 {
		t.Errorf("same creation instant reserialized -> visible gaps %d, expected 1", resp.Total)
	}
	e = s.store.Core.Write(c, func(c context.Context, tx *sql.Tx) error {
		r, e := catalogrecovery.Project(c, tx, src, false)
		if e == nil && r.CatalogOnly != 0 {
			t.Errorf("same creation instant reserialized -> reapply new evidence %d, expected 0", r.CatalogOnly)
		}
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
}
