package api

import (
	"context"
	"database/sql"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/tmdb"
)

func TestWave6RejectWrongShowEnvelope(t *testing.T) {
	s, d, _, _ := settingsHTTP(t)
	m := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/tv/74" {
			fmt.Fprint(w, `{"id":74,"name":"Correct","seasons":[{"id":17,"season_number":1,"episode_count":1}]}`)
		} else {
			fmt.Fprint(w, `{"id":901,"season_number":2,"episodes":[{"show_id":999,"id":23,"season_number":1,"episode_number":1,"name":"Other program","air_date":"2020-01-01"}]}`)
		}
	}))
	defer m.Close()
	out, err := s.refreshIdentityMetadata(t.Context(), tmdb.NewClient(tmdb.Config{BaseURL: m.URL, APIKey: "fixture"}), 74)
	var n int
	if e := d.Core.ReadDB().QueryRow("select count(*) from media_episode where work_id='tv:74' and title='Other program'").Scan(&n); e != nil {
		t.Fatal(e)
	}
	if err == nil || n != 0 {
		t.Fatalf("wrong-show response result=%v error=%v written-to-tv74=%d", out, err, n)
	}
}

func TestIdentitySyncStrictEnvelopeRejectsAtomic(t *testing.T) {
	const manifest = `{"id":74,"name":"Fixture","seasons":[{"id":17,"season_number":1,"episode_count":1}]}`
	const episode = `{"id":24,"show_id":74,"season_number":1,"episode_number":1,"air_date":"2020-01-01"}`
	const env = `{"id":17,"season_number":1,"episodes":[%s]}`
	valid := fmt.Sprintf(env, episode)
	for _, tc := range []struct{ name, show, season1, season2 string }{
		{"wrong show manifest", strings.Replace(manifest, `"id":74`, `"id":75`, 1), valid, ""},
		{"missing manifest season ID", strings.Replace(manifest, `"id":17,`, "", 1), valid, ""},
		{"missing manifest count", strings.Replace(manifest, `,"episode_count":1`, "", 1), valid, ""},
		{"missing manifest season number", strings.Replace(manifest, `"season_number":1,`, "", 1), valid, ""},
		{"wrong season envelope ID", manifest, strings.Replace(valid, `"id":17`, `"id":18`, 1), ""},
		{"wrong season envelope number", manifest, strings.Replace(valid, `"season_number":1`, `"season_number":2`, 1), ""},
		{"missing season envelope number", manifest, strings.Replace(valid, `"season_number":1,`, "", 1), ""},
		{"bad optional season envelope show", manifest, strings.Replace(valid, `"id":17,`, `"id":17,"show_id":75,`, 1), ""},
		{"missing episode identity", manifest, fmt.Sprintf(env, strings.Replace(episode, `"id":24,`, "", 1)), ""},
		{"wrong episode show", manifest, fmt.Sprintf(env, strings.Replace(episode, `"show_id":74`, `"show_id":75`, 1)), ""},
		{"missing episode show", manifest, fmt.Sprintf(env, strings.Replace(episode, `"show_id":74,`, "", 1)), ""},
		{"missing episode season", manifest, fmt.Sprintf(env, strings.Replace(episode, `"season_number":1,`, "", 1)), ""},
		{"missing episode number", manifest, fmt.Sprintf(env, strings.Replace(episode, `"episode_number":1,`, "", 1)), ""},
		{"invalid air date", manifest, fmt.Sprintf(env, strings.Replace(episode, "2020-01-01", "0000-01-01", 1)), ""},
		{"duplicate manifest season identity", strings.Replace(manifest, `}]}`, `},{"id":17,"season_number":2,"episode_count":1}]}`, 1), valid, `{"id":17,"season_number":2,"episodes":[{"id":25,"show_id":74,"season_number":2,"episode_number":1}]}`},
		{"cross-season duplicate episode identity", strings.Replace(manifest, `}]}`, `},{"id":18,"season_number":2,"episode_count":1}]}`, 1), valid, `{"id":18,"season_number":2,"episodes":[{"id":24,"show_id":74,"season_number":2,"episode_number":1}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, d, _, _ := settingsHTTP(t)
			m := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/tv/74":
					fmt.Fprint(w, tc.show)
				case "/tv/74/season/1":
					fmt.Fprint(w, tc.season1)
				case "/tv/74/season/2":
					fmt.Fprint(w, tc.season2)
				default:
					w.WriteHeader(404)
				}
			}))
			defer m.Close()
			if out, err := s.refreshIdentityMetadata(t.Context(), tmdb.NewClient(tmdb.Config{BaseURL: m.URL, APIKey: "fixture"}), 74); err == nil {
				t.Fatal("accepted", out)
			}
			for _, table := range []string{"media_work", "media_episode"} {
				var n int
				if e := d.Core.ReadDB().QueryRow("SELECT count(*) FROM " + table).Scan(&n); e != nil || n != 0 {
					t.Fatal(table, n, e)
				}
			}
		})
	}
}

func TestIdentitySyncAliasProtectedDatesAndBindingFence(t *testing.T) {
	s, d, _, _ := settingsHTTP(t)
	core := func(sqlText string) {
		t.Helper()
		if err := d.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, sqlText); return e }); err != nil {
			t.Fatal(err)
		}
	}
	core(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:9','tv',9,'Primary','1'),('tv:74','tv',74,'Member','1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date,title) VALUES('primary','tv:9',1,1,'2015-01-01','Primary Title'),('held','tv:74',1,1,'','Held'),('future','tv:74',1,2,'2090-01-01','Future'),('past','tv:74',1,3,'2019-01-01','Past');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,created_at,updated_at) VALUES('a','tv:9','tmdb_alias','74','1','1');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,updated_at) VALUES('r','a','tmdb_alias','74',1,1,'primary','1');
 INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('tv:74',1,1,'episode','held','fixture');`)
	// Existing observation proves actual TMDB episode ID for e2, separately
	// from the canonical local media_episode primary key.
	core(`INSERT INTO airing_observation(work_id,season,tmdb_id,payload,outcome) VALUES('tv:74',1,74,'[{"id":102,"show_id":74,"season_number":1,"episode_number":2,"air_date":"2090-01-01"},{"id":103,"show_id":74,"season_number":1,"episode_number":3,"air_date":"2019-01-01"}]','complete')`)
	var mode atomic.Int32
	var hits atomic.Int32
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		switch r.URL.Path {
		case "/tv/74":
			fmt.Fprint(w, `{"id":74,"name":"Member Updated","seasons":[{"id":17,"season_number":1,"episode_count":3}]}`)
		case "/tv/74/season/1":
			futureDate, pastDate, id := "2091-01-01", "2019-01-01", 102
			if mode.Load() == 1 {
				pastDate = "2020-01-01"
			}
			if mode.Load() == 2 {
				id = 777
			}
			if mode.Load() == 3 { // Another user withdraws the alias while the remote read is in flight.
				core("UPDATE work_external_anchor SET state='withdrawn',revision=2,updated_at='2' WHERE id='a'")
			}
			fmt.Fprintf(w, `{"id":17,"season_number":1,"episodes":[{"id":101,"show_id":74,"season_number":1,"episode_number":1,"air_date":"2018-01-01","name":"Should remain held"},{"id":%d,"show_id":74,"season_number":1,"episode_number":2,"air_date":%q,"name":"Rescheduled"},{"id":103,"show_id":74,"season_number":1,"episode_number":3,"air_date":%q,"name":"Past"}]}`, id, futureDate, pastDate)
		default:
			w.WriteHeader(404)
		}
	}))
	defer fake.Close()
	client := tmdb.NewClient(tmdb.Config{BaseURL: fake.URL, APIKey: "fixture"})
	check := func(query, want string) {
		t.Helper()
		var got string
		if err := d.Core.ReadDB().QueryRow(query).Scan(&got); err != nil || got != want {
			t.Fatalf("%s => %q (%v) want %q", query, got, err, want)
		}
	}
	out, err := s.refreshIdentityMetadata(t.Context(), client, 74)
	if err != nil || out.(map[string]any)["syncedCount"] != 2 || out.(map[string]any)["protectedCount"] != 1 {
		t.Fatal(out, err)
	}
	check("select title||':'||air_date from media_episode where id='primary'", "Primary Title:2015-01-01")
	check("select title||':'||air_date from media_episode where id='held'", "Held:")
	check("select title||':'||air_date from media_episode where id='future'", "Rescheduled:2091-01-01")
	check("select title from media_work where id='tv:9'", "Primary")
	check("select state||':'||revision from work_external_anchor where id='a'", "active:1")
	for _, m := range []int32{1, 2, 3} {
		core("UPDATE media_work SET title='Existing Member' WHERE id='tv:74'")
		mode.Store(m)
		if out, err := s.refreshIdentityMetadata(t.Context(), client, 74); err == nil {
			t.Fatal("conflict applied", m, out)
		}
		check("select title from media_work where id='tv:74'", "Existing Member")
		check("select air_date from media_episode where id='past'", "2019-01-01")
	}
	// A malformed numeric alias is never a guessed binding.
	core("UPDATE work_external_anchor SET state='active',external_id='074',revision=3,updated_at='3' WHERE id='a'")
	n := hits.Load()
	if _, err := s.refreshIdentityMetadata(t.Context(), client, 74); err == nil || hits.Load() != n {
		t.Fatal("invalid local alias contacted provider")
	}
}

func TestIdentitySyncSpecialsUnknownDateAndAllHeld(t *testing.T) {
	s, d, _, _ := settingsHTTP(t)
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/tv/74":
			fmt.Fprint(w, `{"id":74,"name":"Fixture","seasons":[{"id":81,"season_number":0,"episode_count":1}]}`)
		case "/tv/74/season/0":
			fmt.Fprint(w, `{"id":81,"season_number":0,"episodes":[{"id":105,"show_id":74,"season_number":0,"episode_number":1,"name":"Special"}]}`)
		default:
			w.WriteHeader(404)
		}
	}))
	defer fake.Close()
	client := tmdb.NewClient(tmdb.Config{BaseURL: fake.URL, APIKey: "fixture"})
	out, err := s.refreshIdentityMetadata(t.Context(), client, 74)
	if err != nil || out.(map[string]any)["syncedCount"] != 1 {
		t.Fatal(out, err)
	}
	var date, title string
	if err := d.Core.ReadDB().QueryRow("SELECT air_date,title FROM media_episode WHERE work_id='tv:74' AND season_number=0 AND episode_number=1").Scan(&date, &title); err != nil || date != "" || title != "Special" {
		t.Fatal(date, title, err)
	}
	if err := d.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('tv:74',0,0,'work','tv:74','fixture');
  UPDATE media_work SET updated_at='unchanged' WHERE id='tv:74'`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	out, err = s.refreshIdentityMetadata(t.Context(), client, 74)
	if err == nil || out.(map[string]any)["syncedCount"] != 0 || out.(map[string]any)["protectedCount"] != 1 {
		t.Fatal(out, err)
	}
	var stamp string
	if err := d.Core.ReadDB().QueryRow("SELECT updated_at FROM media_work WHERE id='tv:74'").Scan(&stamp); err != nil || stamp != "unchanged" {
		t.Fatal(stamp, err)
	}
}
