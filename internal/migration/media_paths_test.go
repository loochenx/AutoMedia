package migration

import (
	"database/sql"
	"os"
	"path/filepath"
	"testing"

	"automedia/internal/proxy"
)

func TestSignedV6Import(t *testing.T) {
	dir := t.TempDir()
	key := []byte("0123456789abcdef0123456789abcdef")
	cfg := MediaPaths{Mount: filepath.Join(dir, "media"), Local: "/media", Cloud: "/Media", Key: filepath.Join(dir, "key")}
	if err := os.WriteFile(cfg.Key, key, 0600); err != nil {
		t.Fatal(err)
	}
	const rel = "动漫/示例 (2025) {tmdb-17}/Season 1/示例.S01E01.strm"
	file := filepath.Join(cfg.Mount, rel)
	if err := os.MkdirAll(filepath.Dir(file), 0700); err != nil {
		t.Fatal(err)
	}
	remote := "/Media/" + rel[:len(rel)-5] + ".mp4"
	link, err := proxy.BuildSTRMURL("http://example.invalid", remote, "original", "drive", key)
	if err != nil {
		t.Fatal(err)
	}
	v6 := filepath.Join(dir, "old.db")
	src, err := sql.Open("sqlite", v6)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	if _, err := src.Exec(`CREATE TABLE subscription(id,title,tmdb_id,season,kind,enabled,created_at,category);
 INSERT INTO subscription VALUES('sub','示例',17,1,'tv',1,'2025-01-01','动漫');
 CREATE TABLE media_asset(id,path,state);
 INSERT INTO media_asset VALUES('asset',?,'present')`, rel); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(dir, "new")
	if err := os.WriteFile(file, []byte(link+"bad"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportV6(t.Context(), v6, target, false, &cfg); err == nil {
		t.Fatal("invalid signature accepted")
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("wrote before verification")
	}
	if err := os.WriteFile(file, []byte(link+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportV6(t.Context(), v6, target, false, &cfg); err != nil {
		t.Fatal(err)
	}
	core, err := sql.Open("sqlite", filepath.Join(target, "core.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer core.Close()
	var cloud, local, category string
	if err := core.QueryRow(`SELECT a.remote_path,a.strm_path,json_extract(s.quality_policy_json,'$.category') FROM media_asset a JOIN subscription s ON a.work_id=s.work_id`).Scan(&cloud, &local, &category); err != nil {
		t.Fatal(err)
	}
	if cloud != remote || local != "/media/"+rel || category != "动漫" {
		t.Fatal(cloud, local, category)
	}
}
