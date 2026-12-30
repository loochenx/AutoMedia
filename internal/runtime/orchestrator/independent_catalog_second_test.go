package orchestrator

import (
	"context"
	"database/sql"
	"testing"

	"automedia/internal/adapter/storage"
)

func TestReviewHistoricalHoldAfterConfirmedPrimaryAlias(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	// Previously independent tv:1 S1E1 is held. User determines the primary is
	// tv:2. A persisted finite pair explicitly relates this held original to
	// tv:2 S2E3; this is supported by the existing association endpoint.
	err := o.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`
 UPDATE subscription SET id='old-sub',created_at='2024-01-01T00:00:00Z' WHERE id='sub';
 INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('old-sub','2024-01-01T00:00:00Z','tv:1',1,1,'2020-01-01',1);
 INSERT INTO media_work(id,media_type,primary_tmdb_id,title,year,updated_at) VALUES('tv:2','tv',2,'测试剧',2022,'1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:2:S02E03','tv:2',2,3,'2020-01-01');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:2',2,'active','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,state,title,created_at,updated_at) VALUES('alias','tv:2','tmdb_alias','1','active','测试剧','1','1');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at) VALUES('pair','alias','tmdb_alias','1',1,1,'tv:2:S02E03','active','1');`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	f.filesToList = []storage.RemoteFile{{RemoteID: "same-old-file", Name: "测试剧.S02E03.mkv"}}
	if err = runReview(t, o, reviewShare); err == nil {
		t.Log("no error")
	}
	if len(f.acquiredURLs) != 0 {
		t.Errorf("after explicit alias/canonical redirect, old protected coordinate was transferred: received %v moved %v", f.acquiredURLs, f.movedFiles)
	}
}

func TestHistoricalHoldClosureFollowsExactPairsAndFailsClosedOnAmbiguity(t *testing.T) {
	o, _ := setupDelivery(t)
	ctx := context.Background()
	write := func(q string) {
		t.Helper()
		if err := o.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, err := tx.Exec(q); return err }); err != nil {
			t.Fatal(err)
		}
	}
	write(`INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('sub','2024-01-01T00:00:00Z','tv:1',1,1,'2020-01-01',1);
 INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:2','tv',2,'fixture B','x'),('tv:3','tv',3,'fixture C','x'),('tv:4','tv',4,'unrelated','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES
 ('renamed-B','tv:2',2,3,'2020-01-01'),('other-B','tv:2',2,4,'2020-01-01'),('renamed-C','tv:3',3,7,'2020-01-01'),('other-C','tv:3',3,8,'2020-01-01'),('ordinary-D','tv:4',1,1,'2020-01-01');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('B','tv:2','active','x','x'),('C','tv:3','active','x','x'),('D','tv:4','active','x','x');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,state,created_at,updated_at) VALUES('A-B','tv:2','tmdb_alias','1','active','x','x'),('B-C','tv:3','tmdb_alias','2','active','x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at) VALUES('AB','A-B','tmdb_alias','1',1,1,'renamed-B','active','x'),('BC','B-C','tmdb_alias','2',2,3,'renamed-C','active','x');`)
	check := func(sub, work, ep string, want bool) {
		t.Helper()
		if got := o.eligibleMissingEpisode(ctx, sub, work, ep); got != want {
			t.Fatalf("%s %s eligible=%v want %v", work, ep, got, want)
		}
	}
	check("B", "tv:2", "renamed-B", false)
	check("C", "tv:3", "renamed-C", false)
	check("B", "tv:2", "other-B", true)
	check("C", "tv:3", "other-C", true)
	check("D", "tv:4", "ordinary-D", true)
	write(`UPDATE episode_redirect SET state='withdrawn' WHERE id='AB'`)
	check("B", "tv:2", "renamed-B", false)
	check("B", "tv:2", "other-B", false)
	check("C", "tv:3", "other-C", false)
	check("D", "tv:4", "ordinary-D", true)
	write(`UPDATE episode_redirect SET state='active' WHERE id='AB'; UPDATE work_external_anchor SET revision=2 WHERE id='A-B'; UPDATE episode_redirect SET canonical_episode_id='other-B' WHERE id='AB'`)
	check("B", "tv:2", "renamed-B", false)
	check("B", "tv:2", "other-B", false)
	check("C", "tv:3", "renamed-C", false)
	check("D", "tv:4", "ordinary-D", true)
	var n int
	if err := o.store.Core.ReadDB().QueryRow("SELECT count(*) FROM migration_episode_evidence WHERE work_id='tv:1' AND season_number=1 AND episode_number=1 AND hold=1").Scan(&n); err != nil || n != 1 {
		t.Fatalf("prior evidence changed %d %v", n, err)
	}
}
