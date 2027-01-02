package orchestrator

import (
	"context"
	"database/sql"
	"sync"
	"testing"
	"time"

	"automedia/internal/identity"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

type spyPublisher struct {
	mu     sync.Mutex
	events []string
}

func (s *spyPublisher) Publish(eventType string, _ any) {
	s.mu.Lock()
	s.events = append(s.events, eventType)
	s.mu.Unlock()
}

func (s *spyPublisher) count() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.events)
}

func TestOrchestratorExpressReconcileAndPersistence(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO media_work (id, media_type, primary_tmdb_id, title, updated_at) VALUES ('tv:107371', 'tv', 107371, '一念永恒', ?)`, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO subscription (id, work_id, status, created_at, updated_at) VALUES ('sub_1', 'tv:107371', 'active', ?, ?)`, now, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO media_episode (id, work_id, season_number, episode_number, title) VALUES ('tv:107371:S01E01', 'tv:107371', 1, 1, '第 1 集')`)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO media_asset (id, work_id, episode_id, remote_id, remote_path, status, created_at, updated_at) VALUES ('a1', 'tv:107371', 'tv:107371:S01E01', 'r1', '/Media/1.strm', 'active', ?, ?)`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)
	defer jc.Drain(context.Background())

	pub := &spyPublisher{}
	orch := New(ds, jc, nil, pub, Config{Interval: time.Hour, ShadowMode: true})

	jobID, err := orch.EnqueueReconcile(ctx, "sub_1", jobcenter.LaneExpress, "manual")
	if err != nil {
		t.Fatalf("enqueue reconcile: %v", err)
	}

	// Poll runtime.db until succeeded (max 3s)
	deadline := time.Now().Add(3 * time.Second)
	var status string
	for time.Now().Before(deadline) {
		_ = ds.Runtime.ReadDB().QueryRow(`SELECT status FROM job_run WHERE id = ?`, jobID).Scan(&status)
		if status == "succeeded" {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if status != "succeeded" {
		t.Fatalf("job status = %q, want succeeded", status)
	}
	if err := jc.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	pub.mu.Lock()
	defer pub.mu.Unlock()
	completed := false
	for _, event := range pub.events {
		if event == "express.ready" {
			t.Fatal("read-only job reported a new delivery")
		}
		if event == "express.completed" {
			completed = true
		}
	}
	if !completed {
		t.Fatal("missing job completion event")
	}
}

func TestHistoricalAiredEvidenceFencesLateNativeSyncAtSubmission(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	o := Orchestrator{store: ds}
	if err = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:3','tv',3,'fixture','x');
  INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('s','tv:3','active','2025-01-01T00:00:00Z','x'),('second','tv:3','active','later','later');
  INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('fresh-native-id','tv:3',1,42,'2025-01-01'),('ordinary','tv:3',1,43,'2025-01-01');
  INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('s','2025-01-01T00:00:00Z','tv:3',1,42,'2025-01-01',1);`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	for _, sub := range []string{"s", "second"} {
		if o.eligibleMissingEpisode(ctx, sub, "tv:3", "fresh-native-id") {
			t.Fatal("later native metadata authorized a second submission")
		}
		if !o.eligibleMissingEpisode(ctx, sub, "tv:3", "ordinary") {
			t.Fatal("ordinary due native episode must remain eligible")
		}
	}
}

func TestLoadWorkIdentityContextPopulatesAnchorsSegmentsAndRedirects(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `
			INSERT INTO media_work(id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES('tv:259231', 'tv', 259231, '斩神之凡尘神域', 'Slay the Gods', ?);
			INSERT INTO media_episode(id, work_id, season_number, episode_number, title)
			VALUES('tv:259231:S02E01', 'tv:259231', 2, 1, '第1集');
			INSERT INTO work_external_anchor(id, primary_work_id, provider, external_id, title, aliases_json, mapped_season, state, created_at, updated_at)
			VALUES('anc_1', 'tv:259231', 'tmdb_alias', '326935', '斩神 第2季', '["斩神S2"]', 2, 'active', ?, ?),
			      ('anc_old', 'tv:259231', 'douban', '999', '已撤回', '[]', NULL, 'withdrawn', ?, ?);
			INSERT INTO numbering_segment_rule(id, work_id, source_origin, source_season, source_ep_start, source_ep_end, target_season, target_ep_start, state, created_at, updated_at)
			VALUES('seg_1', 'tv:259231', 'tg:guoman', NULL, 10, 20, 2, 1, 'active', ?, ?);
			INSERT INTO episode_redirect(id, anchor_id, alias_provider, alias_external_id, alias_season, alias_episode, canonical_episode_id, state, updated_at)
			VALUES('red_1', 'anc_1', 'tmdb_alias', '326935', 1, 1, 'tv:259231:S02E01', 'active', ?);
			INSERT INTO tmdb_sibling(id, owner_work_id, sibling_tmdb_id, title, marker, role, created_at, updated_at)
			VALUES('sib_1', 'tv:259231', 888, '斩神合集篇', '合集篇', 'blocked', ?, ?);
		`, now, now, now, now, now, now, now, now, now, now)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	o := &Orchestrator{store: ds}
	w := identity.WorkContext{WorkID: "tv:259231", PrimaryTMDBID: 259231, Title: "斩神之凡尘神域", OriginalTitle: "Slay the Gods", MediaType: "tv"}
	if err := o.loadWorkIdentityContext(ctx, &w); err != nil {
		t.Fatal(err)
	}

	if len(w.Siblings) != 1 || w.Siblings[0].Marker != "合集篇" {
		t.Fatalf("unexpected siblings: %+v", w.Siblings)
	}
	if len(w.Anchors) != 1 || w.Anchors[0].ID != "anc_1" || w.Anchors[0].MappedSeason == nil || *w.Anchors[0].MappedSeason != 2 {
		t.Fatalf("unexpected anchors: %+v", w.Anchors)
	}
	if len(w.Segments) != 1 || w.Segments[0].ID != "seg_1" || w.Segments[0].SourceEpStart != 10 || w.Segments[0].SourceEpEnd != 20 {
		t.Fatalf("unexpected segments: %+v", w.Segments)
	}
	if w.Redirects["tv:326935:S01E01"] != "tv:259231:S02E01" {
		t.Fatalf("unexpected redirects: %+v", w.Redirects)
	}

	res := identity.ResolveDeterministically(w, identity.ResolveInput{SourceOrigin: "pansou", RawText: "斩神 第2季 S01E01 2160p.mkv"})
	if !res.Matched || res.CanonicalEpisodeID != "tv:259231:S02E01" {
		t.Fatalf("expected alias redirect match, got %+v", res)
	}
}

func TestMovieEmptyAirDatePlannedAndLinkClassifiers(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO media_work(id, media_type, primary_tmdb_id, title, updated_at) VALUES ('movie:10', 'movie', 10, '无日期电影', ?), ('movie:11', 'movie', 11, '未来电影', ?)`, now, now); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO subscription(id, work_id, status, created_at, updated_at) VALUES ('sub_m10', 'movie:10', 'active', ?, ?), ('sub_m11', 'movie:11', 'active', ?, ?)`, now, now, now, now); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO media_episode(id, work_id, season_number, episode_number, air_date, title) VALUES ('movie:10:S00E00', 'movie:10', 0, 0, '', '无日期电影'), ('movie:11:S00E00', 'movie:11', 0, 0, '2099-12-31', '未来电影')`)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	o := &Orchestrator{store: ds}
	if !o.eligibleMissingEpisode(ctx, "sub_m10", "movie:10", "movie:10:S00E00") {
		t.Fatal("movie with empty air_date must be eligible")
	}
	if o.eligibleMissingEpisode(ctx, "sub_m11", "movie:11", "movie:11:S00E00") {
		t.Fatal("movie with future air_date must not be eligible")
	}
	if !isPan115ShareLink("https://anxia.com/s/sw123", "") {
		t.Fatal("anxia.com/s/ must be recognized as 115 share")
	}
	if !isOfflineDownloadLink("magnet:?xt=urn:btih:abc123", "") {
		t.Fatal("magnet link must be recognized as offline download")
	}
	if !isOfflineDownloadLink("ed2k://|file|a.mkv|123|abc|/", "") {
		t.Fatal("ed2k link must be recognized as offline download")
	}
	if isOfflineDownloadLink("https://115.com/s/sw123", "pan115_share") {
		t.Fatal("115 share must not be classified as offline download")
	}
}

func TestIdentitySnapshotFailureNeverDiscardsGuardsOrStartsLookup(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,title,aliases_json,state,created_at,updated_at) VALUES('bad','tv:1','douban','1','bad','{}','active','x','x')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	w := identity.WorkContext{WorkID: "tv:1", Title: "测试剧", Siblings: []identity.SiblingEntry{{Marker: "guard", Role: identity.SiblingBlocked}}}
	if err := o.loadWorkIdentityContext(ctx, &w); err == nil || len(w.Siblings) != 1 || w.Siblings[0].Marker != "guard" {
		t.Fatalf("failed snapshot escaped: %+v %v", w, err)
	}
	if err := runReview(t, o, reviewShare); err == nil {
		t.Fatal("incomplete work evidence admitted selected share")
	}
	if len(f.acquiredURLs)+len(f.ensuredDirs) != 0 {
		t.Fatalf("provider called despite incomplete identity snapshot: %+v", f)
	}
	if _, _, err := o.ManualWork(ctx, "sub"); err == nil {
		t.Fatal("manual path ignored snapshot failure")
	}
}
