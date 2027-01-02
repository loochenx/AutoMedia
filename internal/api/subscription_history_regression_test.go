package api

import (
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"automedia/internal/storage/db"
)

func TestSubscriptionHistoryDiscriminatesMissingEmptyAndFailedEvidence(t *testing.T) {
	ds, err := db.OpenDualStore(context.Background(), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(context.Background())
	if err := ds.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at)VALUES('tv:1','tv',1,'history','x');INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('known','tv:1','active','x','x');`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	srv := &Server{store: ds}
	get := func(id string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(http.MethodGet, "/api/v1/subscriptions/"+id+"/history", nil)
		r.SetPathValue("id", id)
		out := httptest.NewRecorder()
		srv.handleV6SubscriptionHistory(out, r)
		return out
	}
	if rr := get("missing"); rr.Code != http.StatusNotFound {
		t.Fatalf("unknown subscription returned %d", rr.Code)
	}
	if rr := get("known"); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"items":[]`) {
		t.Fatalf("known empty history: %d %s", rr.Code, rr.Body.String())
	}
	if err := ds.Runtime.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `ALTER TABLE acquisition_order RENAME TO unavailable_order`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if rr := get("known"); rr.Code != http.StatusServiceUnavailable || strings.Contains(rr.Body.String(), `"items"`) {
		t.Fatalf("unavailable history reported empty: %d %s", rr.Code, rr.Body.String())
	}
}
