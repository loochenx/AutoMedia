package airing

import (
	"context"
	"testing"
)

func TestRegistrationRequiresActiveOptInAndVerifiedAiring(t *testing.T) {
	o, d, _, now := build(t)
	write(t, d, `DELETE FROM subscription WHERE id='dup'; UPDATE subscription SET quality_policy_json='{"syncEpisodes":true,"start_episode":4}' WHERE id='sub'; INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:74:S02E04','tv:74',2,4,'')`)
	initSeason(t, o, now)
	run := func() {
		if err := Register(context.Background(), d.Core, "sub", *now); err != nil {
			t.Fatal(err)
		}
	}
	run()
	var n int
	if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM media_episode WHERE work_id='tv:74' AND air_date='2026-12-31' AND episode_number>=4").Scan(&n); err != nil || n != 33 {
		t.Fatalf("registered=%d %v", n, err)
	}
	write(t, d, `UPDATE subscription SET status='paused' WHERE id='sub';DELETE FROM media_episode WHERE episode_number=5`)
	run()
	if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM media_episode WHERE episode_number IN (2,3,5)").Scan(&n); err != nil || n != 0 {
		t.Fatalf("unexpected=%d %v", n, err)
	}
}
