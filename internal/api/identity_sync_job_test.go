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
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func TestIdentitySyncDurableAndHonest(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	defer jc.Drain(t.Context())
	s.AttachOrchestrator(orchestrator.New(d, jc, nil, nil, orchestrator.Config{}))
	path := "/api/v1/episode-identities/74/sync"
	call := func(method, path string, status int) string {
		t.Helper()
		w := configReq(s, method, path, "", c, csrf)
		if w.Code != status {
			t.Fatalf("%s = %d %s", path, w.Code, w.Body)
		}
		return w.Body.String()
	}
	if resp := call("POST", path, 409); strings.Contains(resp, "jobId") {
		t.Fatal(resp)
	}
	tgCount(t, s, "job_run", 0)
	var mode atomic.Int32
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if mode.Load() == 0 {
			w.WriteHeader(429)
			return
		}
		switch r.URL.Path {
		case "/tv/74":
			fmt.Fprint(w, `{"id":74,"name":"Fixture","seasons":[{"id":17,"season_number":1,"episode_count":2}]}`)
		case "/tv/74/season/1":
			if mode.Load() == 1 {
				fmt.Fprint(w, `{"id":17,"season_number":1,"episodes":[{"id":1001,"show_id":74,"season_number":1,"episode_number":1}]}`)
				return
			}
			fmt.Fprint(w, `{"id":17,"season_number":1,"episodes":[{"id":1001,"show_id":74,"season_number":1,"episode_number":1,"air_date":"2020-01-01"},{"id":1002,"show_id":74,"season_number":1,"episode_number":2,"air_date":"2020-01-02"}]}`)
		default:
			t.Error("unexpected fixture path", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	defer fixture.Close()
	s.AttachClients(tmdb.NewClient(tmdb.Config{BaseURL: fixture.URL, APIKey: "fixture"}), nil)
	for _, m := range []int32{0, 1, 2, 3} {
		mode.Store(m)
		if m == 2 || m == 3 {
			if err := d.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
				q := `CREATE TRIGGER abort_identity_write BEFORE INSERT ON media_episode WHEN NEW.episode_number=2 BEGIN SELECT RAISE(ABORT,'fixture');END`
				if m == 3 {
					q = "DROP TRIGGER abort_identity_write"
				}
				_, err := tx.ExecContext(c, q)
				return err
			}); err != nil {
				t.Fatal(err)
			}
		}

		job := parseFixtureJob(t, call("POST", path, 202))
		healthy := m == 3
		waitFixtureJob(t, s, job, map[bool]string{true: "succeeded", false: "failed"}[healthy])
		track := call("GET", "/api/v1/jobs/track?ids="+job, 200)
		detail := call("GET", "/api/v1/jobs/"+job, 200)
		if !strings.Contains(track, `"missingIds":[]`) || !strings.Contains(detail, `"state":"`+map[bool]string{true: "succeeded", false: "failed"}[healthy]+`"`) {
			t.Fatal(track, detail)
		}
		var n int
		err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM media_episode").Scan(&n)
		if err != nil || (!healthy && n != 0) || (healthy && n != 2) {
			t.Fatal(n, err)
		}
	}
}
