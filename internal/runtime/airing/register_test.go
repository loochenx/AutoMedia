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

func TestRegisterUpdatesChangedAirDateAndPreservesChallengeStop(t *testing.T) {
	o, d, _, now := build(t)
	write(t, d, `DELETE FROM subscription WHERE id='dup'; UPDATE subscription SET quality_policy_json='{"syncEpisodes":true,"start_episode":4}' WHERE id='sub';
		INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:74:S02E04','tv:74',2,4,'2026-12-01');
		INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:74:S02E05','tv:74',2,5,'2026-12-02');
		INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,status,created_at,updated_at) VALUES('a5','tv:74','tv:74:S02E05','r5','/Media/5.strm','active','x','x');`)
	initSeason(t, o, now)
	if err := Register(context.Background(), d.Core, "sub", *now); err != nil {
		t.Fatal(err)
	}
	var d4, d5 string
	if err := d.Core.ReadDB().QueryRow("SELECT air_date FROM media_episode WHERE id='tv:74:S02E04'").Scan(&d4); err != nil || d4 != "2026-12-31" {
		t.Fatalf("expected S02E04 air_date updated to 2026-12-31, got %q err=%v", d4, err)
	}
	if err := d.Core.ReadDB().QueryRow("SELECT air_date FROM media_episode WHERE id='tv:74:S02E05'").Scan(&d5); err != nil || d5 != "2026-12-02" {
		t.Fatalf("expected active-asset S02E05 air_date preserved as 2026-12-02, got %q err=%v", d5, err)
	}

	write(t, d, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('airing_pacing','challenge_stop','true','x'),('airing_pacing','paused_until','9999999999','x');
		UPDATE airing_observation SET outcome='challenge', due=9999999999 WHERE work_id='tv:74' AND season=2;`)
	reset, err := ResetChallengeStop(context.Background(), d.Core)
	if err == nil || reset != 0 {
		t.Fatalf("ResetChallengeStop reset=%d err=%v", reset, err)
	}
	var cnt int
	_ = d.Core.ReadDB().QueryRow("SELECT count(*) FROM app_config WHERE section='airing_pacing'").Scan(&cnt)
	if cnt != 2 {
		t.Fatalf("expected airing_pacing retained, got %d", cnt)
	}
	var outcome string
	var due int64
	_ = d.Core.ReadDB().QueryRow("SELECT outcome, due FROM airing_observation WHERE work_id='tv:74' AND season=2").Scan(&outcome, &due)
	if outcome != "challenge" || due != 9999999999 {
		t.Fatalf("expected original challenge and delay, got %q/%d", outcome, due)
	}
}
