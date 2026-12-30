package api

import (
	"context"
	"database/sql"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestReviewAssociationInPlaceOwnerRewriteNeverDropsPreviouslyKnownHold(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`
 INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES
 ('tv:1','tv',1,'Fixture','x'),('tv:2','tv',2,'Fixture B','x'),('tv:3','tv',3,'Fixture C','x'),('tv:4','tv',4,'Unrelated D','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES ('tv:2:S01E01','tv:2',1,1,'2020-01-01'),('tv:3:S01E01','tv:3',1,1,'2020-01-01'),('tv:4:S01E01','tv:4',1,1,'2020-01-01');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES ('old','tv:1','active','2024-01-01T00:00:00Z','x'),('B','tv:2','active','2025-01-01T00:00:00Z','x'),('C','tv:3','active','2025-01-01T00:00:00Z','x'),('D','tv:4','active','2025-01-01T00:00:00Z','x');
 INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('old','2024-01-01T00:00:00Z','tv:1',1,1,'2020-01-01',1);`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	associate := func(primary int) {
		// Same ID is accepted by the API on edit (its actual upsert rewrites the old owner and pair).
		q := fmt.Sprintf(`{"primaryTmdbId":%d,"secondaryTmdbId":1,"confirmedPrimaryTmdbId":%d,"pairs":[{"source":{"tmdbId":1,"season":1,"episode":1},"target":{"tmdbId":%d,"season":1,"episode":1}}]}`, primary, primary, primary)
		r := httptest.NewRequest("POST", "/api/v1/identity/associations/fixture", strings.NewReader(q))
		r.SetPathValue("associationId", "fixture")
		w := httptest.NewRecorder()
		s.handleV6EpisodeIdentityAssociate(w, r)
		if w.Code != 200 {
			t.Fatalf("associate primary=%d status=%d body=%s", primary, w.Code, w.Body)
		}
	}
	protected := func(work string) bool {
		t.Helper()
		var b bool
		if err := s.store.Core.ReadDB().QueryRow("SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id=? AND (season_number=0 OR (season_number=1 AND episode_number=1)))", work).Scan(&b); err != nil {
			t.Fatal(err)
		}
		return b
	}
	associate(2)
	if !protected("tv:2") {
		t.Fatal("first confirmed mapping failed")
	}
	associate(3)
	if protected("tv:4") {
		t.Fatal("protected unrelated D")
	}
	if !protected("tv:3") {
		t.Fatal("new primary not held")
	}
	if !protected("tv:2") {
		t.Error("old verified primary lost protection after in-place owner edit")
	}
	if _, err := s.resolveGapTarget(ctx, gapTargetID("B", "tv:2:S01E01")); err == nil {
		t.Error("previously held coordinate now authorized for gap refresh")
	}

	var archived, original int
	if err := s.store.Core.ReadDB().QueryRow("SELECT count(*) FROM historical_episode_hold_snapshot WHERE work_id='tv:2' AND entity_kind='anchor' AND entity_id='fixture' AND season_number=1 AND episode_number=1").Scan(&archived); err != nil || archived == 0 {
		t.Fatalf("old target coordinate not archived %d %v", archived, err)
	}
	if err := s.store.Core.ReadDB().QueryRow("SELECT count(*) FROM migration_episode_evidence WHERE work_id='tv:1' AND season_number=1 AND episode_number=1 AND hold=1").Scan(&original); err != nil || original != 1 {
		t.Fatalf("original hold rewritten %d %v", original, err)
	}
	if err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("DELETE FROM historical_episode_hold_snapshot WHERE work_id='tv:2'")
		return err
	}); err == nil {
		t.Fatal("snapshot could be erased")
	}
	// A new unrelated association remains normally editable without creating
	// protected snapshots for any of its work identities.
	for _, primary := range []int{5, 6} {
		q := fmt.Sprintf(`{"primaryTmdbId":%d,"secondaryTmdbId":4,"confirmedPrimaryTmdbId":%d,"pairs":[{"source":{"tmdbId":4,"season":1,"episode":1},"target":{"tmdbId":%d,"season":1,"episode":1}}]}`, primary, primary, primary)
		r := httptest.NewRequest("POST", "/api/v1/identity/associations/free", strings.NewReader(q))
		r.SetPathValue("associationId", "free")
		w := httptest.NewRecorder()
		s.handleV6EpisodeIdentityAssociate(w, r)
		if w.Code != 200 {
			t.Fatalf("unrelated mapping denied: %d %s", w.Code, w.Body)
		}
	}
	if protected("tv:4") || protected("tv:5") || protected("tv:6") {
		t.Fatal("unrelated work association became protected")
	}
	if _, err := s.resolveGapTarget(ctx, gapTargetID("D", "tv:4:S01E01")); err != nil {
		t.Fatalf("unrelated target denied: %v", err)
	}
	if err := s.store.Core.ReadDB().QueryRow("SELECT count(*) FROM historical_episode_hold_snapshot WHERE entity_id='free' OR work_id IN ('tv:4','tv:5','tv:6')").Scan(&archived); err != nil || archived != 0 {
		t.Fatalf("unrelated edits recorded holds %d %v", archived, err)
	}
}

func TestHistoricalRedirectEditsSnapshotAtomically(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	write := func(q string) error {
		return s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, err := tx.Exec(q); return err })
	}
	if err := write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture A','x'),('tv:2','tv',2,'fixture B','x'),('tv:3','tv',3,'fixture C','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('B1','tv:2',2,1,'2020-01-01'),('B2','tv:2',2,2,'2020-01-01');
 INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('old','2024-01-01T00:00:00Z','tv:1',1,1,'2020-01-01',1);
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,state,created_at,updated_at) VALUES('pair','tv:2','tmdb_alias','1','active','x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at) VALUES('pair1','pair','tmdb_alias','1',1,1,'B1','active','x');`); err != nil {
		t.Fatal(err)
	}
	// Abort the edit in the same writer transaction. A protection snapshot
	// must never outlive the identity edit that was rolled back.
	if err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.Exec("UPDATE episode_redirect SET canonical_episode_id='B2' WHERE id='pair1'"); err != nil {
			return err
		}
		return fmt.Errorf("fixture rollback")
	}); err == nil {
		t.Fatal("expected synthetic rollback")
	}
	var count int
	if err := s.store.Core.ReadDB().QueryRow("SELECT count(*) FROM historical_episode_hold_snapshot").Scan(&count); err != nil || count != 0 {
		t.Fatalf("rolled-back snapshots persisted %d %v", count, err)
	}
	if err := write("UPDATE episode_redirect SET canonical_episode_id='B2' WHERE id='pair1'"); err != nil {
		t.Fatal(err)
	}
	for _, ep := range []int{1, 2} {
		var held bool
		if err := s.store.Core.ReadDB().QueryRow("SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id='tv:2' AND (season_number=0 OR (season_number=2 AND episode_number=?)))", ep).Scan(&held); err != nil || !held {
			t.Fatalf("redirect remap lost hold E%d: %v", ep, err)
		}
	}
	// After a later deletion the formerly resolved coordinate is still held.
	if err := write("DELETE FROM work_external_anchor WHERE id='pair'"); err != nil {
		t.Fatal(err)
	}
	for _, ep := range []int{1, 2} {
		var held bool
		if err := s.store.Core.ReadDB().QueryRow("SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id='tv:2' AND (season_number=0 OR (season_number=2 AND episode_number=?)))", ep).Scan(&held); err != nil || !held {
			t.Fatalf("association deletion lost hold E%d: %v", ep, err)
		}
	}
}
