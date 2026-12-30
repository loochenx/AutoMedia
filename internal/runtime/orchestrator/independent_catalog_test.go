package orchestrator

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/catalogrecovery"
	"automedia/internal/pipeline"
	"automedia/internal/storage/pathmap"
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestIndependentMixedShareContainsHeld(t *testing.T) {
	o, f := setupDelivery(t)
	addEpisode(t, o)
	err := o.store.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("UPDATE subscription SET created_at='2024-01-01T00:00:00Z' WHERE id='sub'")
		if err != nil {
			return err
		}
		r, err := catalogrecovery.Project(c, tx, []catalogrecovery.Episode{{Sub: "sub", Work: "tv:1", Season: 1, Number: 2, Air: "2020-01-01", Created: "2024-01-01T00:00:00Z"}}, false)
		if err == nil && r.CatalogOnly != 1 {
			t.Fatal(r)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	err = runReview(t, o, reviewShare)
	t.Logf("mixed 2-file pack E01 ordinary E02 held: fake received whole-share requests=%d; moved=%v; err=%v", len(f.acquiredURLs), f.movedFiles, err)
	if len(f.acquiredURLs) > 0 {
		t.Error("whole share containing held file submitted")
	}
}

// Real adapter's HTTP POST body verifies the end-to-end path, with all remote
// services substituted by local fakes. The held episode shares the exact URL.
func TestProtectedMixedShareCanReceiveExactSafeLeaf(t *testing.T) {
	o, f := setupDelivery(t)
	addEpisode(t, o)
	if err := o.store.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('sub','2024-01-01T00:00:00Z','tv:1',1,2,'2020-01-01',1)`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var received string
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			calls++
			w.Write([]byte(`{"state":true,"data":{"list":[{"fid":"101","n":"测试剧.S01E01.mkv","cid":"0"},{"fid":"202","n":"测试剧.S01E02.mkv","cid":"0"},{"cid":"303","n":"whole season"}]}}`))
		case "/share/receive":
			if err := r.ParseForm(); err != nil {
				t.Errorf("form %v", err)
			}
			received = r.Form.Get("file_id")
			w.Write([]byte(`{"state":true}`))
		default:
			t.Errorf("unexpected provider call %s", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	f.filesToList = []storage.RemoteFile{{RemoteID: "new-remote", Name: "测试剧.S01E01.mkv"}}
	coord := pan115.NewCoordinator(0, nil)
	client := pan115.NewClient(pan115.ClientConfig{WebAPIBase: srv.URL}, coord)
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(f, client, coord, paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play"})
	err = runReview(t, o, reviewShare)
	if err != nil || received != "101" || calls != 1 || len(f.movedFiles) != 1 {
		t.Fatalf("safe leaf not delivered without held episode: %v received=%q snapshots=%d moved=%v", err, received, calls, f.movedFiles)
	}
	var count int
	if err := o.store.Core.ReadDB().QueryRow("SELECT count(*) FROM media_asset WHERE episode_id='tv:1:S01E02'").Scan(&count); err != nil || count != 0 {
		t.Fatalf("held episode modified: %d %v", count, err)
	}
}
