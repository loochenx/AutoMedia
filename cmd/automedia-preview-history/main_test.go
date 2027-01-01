package main

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"

	"automedia/internal/storage/schema"
)

func TestOfflinePreviewHistoryDigestAndApply(t *testing.T) {
	root := t.TempDir()
	src, dst := filepath.Join(root, "old.db"), filepath.Join(root, "runtime.db")
	makeDB := func(path, ddl string) {
		t.Helper()
		db, err := sql.Open("sqlite", path)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = db.Exec(ddl); err != nil {
			db.Close()
			t.Fatal(err)
		}
		if err = db.Close(); err != nil {
			t.Fatal(err)
		}
	}
	makeDB(src, `CREATE TABLE job_run(id TEXT PRIMARY KEY,kind TEXT,state TEXT,metadata_json TEXT);
 INSERT INTO job_run VALUES('v6-p','temp_import_preview','completed','{"files":[{"fileId":"private","source":{"path":"/inbox/file.mkv"}}]}')`)
	makeDB(dst, schema.RuntimeV1)
	ss, err := inspect(src)
	if err != nil {
		t.Fatal(err)
	}
	ds, err := inspect(dst)
	if err != nil {
		t.Fatal(err)
	}
	if err = run(context.Background(), src, ss, "", ""); err != nil {
		t.Fatal(err)
	}
	if err = run(context.Background(), src, ss, dst, "wrong"); err == nil {
		t.Fatal("accepted unchecked target")
	}
	if got, _ := inspect(dst); got != ds {
		t.Fatal("rejected run modified target")
	}
	if err = run(context.Background(), src, ss, dst, ds); err != nil {
		t.Fatal(err)
	}
	if got, _ := inspect(src); got != ss {
		t.Fatal("source changed")
	}
	db, err := sql.Open("sqlite", dbURL(dst, "mode=ro"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var n int
	if err = db.QueryRow("SELECT count(*) FROM manual_import_history WHERE id='v6-p'").Scan(&n); err != nil || n != 1 {
		t.Fatal(n, err)
	}
	if err = db.QueryRow("SELECT count(*) FROM job_run").Scan(&n); err != nil || n != 0 {
		t.Fatal(n, err)
	}
}
