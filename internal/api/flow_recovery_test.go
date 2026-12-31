package api

import (
	"automedia/internal/adapter/tmdb"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestResourcePagesBindingsAndResolvedDecisions(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	ctx := context.Background()
	if err := d.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('movie:42','movie',42,'电影','x'),('tv:1','tv',1,'剧集','x');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('s','tv:1','active','x','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('ep','tv:1',1,1,'2020-01-01');
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,status,created_at,updated_at) VALUES('asset','tv:1','ep','99','/x','active','x','x')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := d.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,created_at,updated_at) VALUES('old','tv:1','ep','subscription','s','select','failed','1','1'),('stale','tv:1','ep','subscription','s','select','waiting_user','2','2')`)
		if err != nil {
			return err
		}
		for i := 0; i < 51; i++ {
			kind := "pan115_share"
			if i == 50 {
				kind = "magnet"
			}
			if _, err := tx.Exec(`INSERT INTO discovered_resource(id,work_id,title,share_url,link_type,link_state,created_at,updated_at) VALUES(?,'tv:1','hit','fixture',?,'available','x','x')`, fmt.Sprintf("r%02d", i), kind); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	get := func(path string) string {
		t.Helper()
		r := configReq(s, "GET", "/api/v1/"+path, "", c, csrf)
		if r.Code != 200 {
			t.Fatal(r.Code, r.Body.String())
		}
		return r.Body.String()
	}
	for _, path := range []string{"reviews/inbox", "reviews/inbox?decisionId=media:old"} {
		if strings.Contains(get(path), "media:old") {
			t.Fatal("stale decision")
		}
	}
	if len(s.loadResourceReviews(ctx, false)) != 0 || strings.Contains(get("reviews/inbox"), "media:stale") || !strings.Contains(get("subscriptions/s"), `"activeTaskCount":0`) {
		t.Fatal("已入库的任务仍然可操作")
	}
	seen := map[string]bool{}
	for i, cursor := range []string{"", "50"} {
		var page struct {
			Total      int
			NextCursor *string
			Items      []struct{ ID, TransferType, LinkState string }
		}
		if err := json.Unmarshal([]byte(get("resources?linkState=ok&cursor="+cursor)), &page); err != nil || page.Total != 51 || len(page.Items) != []int{50, 1}[i] || (page.NextCursor == nil) != (i == 1) {
			t.Fatal(err, page)
		}
		for _, item := range page.Items {
			if seen[item.ID] || item.LinkState != "ok" {
				t.Fatal(item)
			}
			seen[item.ID] = true
		}
	}
	if !strings.Contains(get("resources?transferType=share"), `"total":50`) {
		t.Fatal("filter ignored")
	}
	if !strings.Contains(get("resources/r01"), `"mediaKind":"tv"`) {
		t.Fatal("TV binding")
	}
	res := configReq(s, "POST", "/api/v1/resources/r01/bind-media", `{"tmdbId":42,"mediaKind":"movie"}`, c, csrf)
	if res.Code != 200 || !strings.Contains(get("resources/r01"), `"mediaKind":"movie"`) {
		t.Fatal(res.Body.String())
	}
}

func TestSeasonRefreshAndRangeNeverInferHistoricalAuthority(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/tv/74":
			fmt.Fprint(w, `{"id":74,"seasons":[{"season_number":1,"id":81,"episode_count":3}]}`)
		case "/tv/74/season/1":
			fmt.Fprint(w, `{"id":81,"season_number":1,"episodes":[{"id":1,"episode_number":1,"season_number":1,"show_id":74,"air_date":"2024-01-01"},{"id":2,"episode_number":2,"season_number":1,"show_id":74,"air_date":"2024-01-02","name":"第二集","runtime":42},{"id":3,"episode_number":3,"season_number":1,"show_id":74,"air_date":"2099-01-01"}]}`)
		default:
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	s.AttachClients(tmdb.NewClient(tmdb.Config{BaseURL: srv.URL, APIKey: "fixture"}), nil)
	ctx := context.Background()
	p := s.rangePreview(ctx, 74, 1, 2)
	if p["followFromEpisode"] != 3 || p["missingCount"] != 1 || p["airedCount"] != 1 {
		t.Fatal(p)
	}
	for i, status := range []int{200, 409} {
		r := configReq(s, "POST", "/api/v1/subscriptions/create-only", `{"title":"追更","tmdbId":74,"kind":"tv","season":1,"syncEpisodes":true}`, c, csrf)
		if r.Code != status {
			t.Fatal(i, r.Code, r.Body.String())
		}
	}
	var sub string
	if err := d.Core.ReadDB().QueryRow("SELECT id FROM subscription").Scan(&sub); err != nil {
		t.Fatal(err)
	}
	if err := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("DELETE FROM media_episode WHERE episode_number=2; UPDATE media_episode SET air_date='' WHERE episode_number=1")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	s.ensureSubscriptionEpisodes(ctx, sub)
	var name string
	if err := d.Core.ReadDB().QueryRow("SELECT title FROM media_episode WHERE episode_number=2 AND runtime_minutes=42").Scan(&name); err != nil || name != "第二集" {
		t.Fatal(name, err)
	}
	var n int
	if err := d.Core.ReadDB().QueryRow("SELECT count(*) FROM media_episode WHERE air_date LIKE '2024%'").Scan(&n); err != nil || n != 2 {
		t.Fatal(n, err)
	}
}
