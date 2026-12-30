package orchestrator

import (
	"context"
	"database/sql"
	"testing"

	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

func TestWorkLayoutUsesExistingBindings(t *testing.T) {
	ctx := t.Context()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	o := New(ds, nil, nil, nil, Config{})
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: "/media"})
	if err != nil {
		t.Fatal(err)
	}
	exec := pipeline.NewExecutor(nil, nil, nil, paths, nil, nil, nil, nil)
	w := identity.WorkContext{Title: "示例", WorkID: "tv:17", PrimaryTMDBID: 17}
	layout := func(kind, category string) (workLayout, error) {
		return o.workLayout(ctx, w, kind, category, 2025, "/Media", exec)
	}
	for _, category := range []string{"剧集", "电影", "动漫", "综艺"} {
		got, err := layout("tv", category)
		if err != nil || got.dir != "/Media/"+category+"/示例 (2025) {tmdb-17}" {
			t.Fatal(got, err)
		}
	}
	write := func(q string) {
		t.Helper()
		if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(ctx, q); return err }); err != nil {
			t.Fatal(err)
		}
	}
	write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:17','tv',17,'示例','');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('ep','tv:17',1,1);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)
 VALUES('a','tv:17','ep','f1','/Media/动漫/原名 [tmdbid=17]/Season 01/E1.mp4','/media/动漫/原名 {tmdb-17}/Season 01/E1.strm','active','','')`)
	got, err := layout("tv", "剧集")
	if err != nil || got.dir != "/Media/动漫/原名 [tmdbid=17]" || got.localTMDB != 17 || got.seasons[1] != "Season 01" {
		t.Fatal(got, err)
	}
	write(`INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,status,created_at,updated_at)
 VALUES('b','tv:17','ep','f2','/Media/剧集/原名 {tmdb-17}/Season 1/E1.mp4','active','','')`)
	if _, err := layout("tv", "剧集"); err == nil {
		t.Fatal("conflicting destinations accepted")
	}
	write(`UPDATE media_asset SET status='missing' WHERE id='b'; UPDATE media_asset SET remote_path='动漫/旧目录/E1.strm' WHERE id='a'`)
	if _, err := layout("tv", "剧集"); err == nil {
		t.Fatal("local inventory used as remote path")
	}
}
