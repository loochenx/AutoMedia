package api

import (
	"context"
	"database/sql"
	"net/http"
	"path/filepath"
	"strings"
	"testing"

	"automedia/internal/migration"
)

func TestReadOnlyHistoricalPreviewFromColdFixture(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	old, err := sql.Open("sqlite", filepath.Join(t.TempDir(), "old.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer old.Close()
	_, err = old.Exec(`CREATE TABLE job_run(id TEXT PRIMARY KEY,kind TEXT,state TEXT,metadata_json TEXT);
 INSERT INTO job_run VALUES
 ('old','temp_import_preview','completed','{"applyJobId":"apply","files":[{"fileId":"raw-pc-secret","source":{"path":"/inbox/ep.mkv","pickcode":"SECRET","parentId":"hidden"},"status":"ready","plan":{"cloudPath":"/Media/ep.mkv"},"recycle":["https://bad.invalid?cookie=secret"]},{"fileId":"b","source":{"path":"https://bad.invalid?q=COOKIE"},"status":"skipped"}]}'),
 ('apply','temp_import_apply','completed','{"files":[{"fileId":"raw-pc-secret","status":"imported","actualPath":"/Media/ep.mkv","pickcode":"secret"}]}'),
 ('lost','temp_import_preview','failed','{"noFiles":true}'),
 ('unrelated','pack_scan','completed','{"files":[]}');`)
	if err != nil {
		t.Fatal(err)
	}
	rows, err := migration.CollectManualHistory(t.Context(), old)
	if err != nil || len(rows) != 2 {
		t.Fatal(len(rows), err)
	}
	for i := 0; i < 2; i++ {
		if err = d.Runtime.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { return migration.ApplyManualHistory(c, tx, rows) }); err != nil {
			t.Fatal(err)
		}
	}
	req := func(method, p string, status int) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+p, "{}", c, csrf)
		if w.Code != status {
			t.Fatalf("%s %d: %s", p, w.Code, w.Body)
		}
		return w.Body.String()
	}
	first := req(http.MethodGet, "temp-import/previews/old?offset=0&limit=1", 200)
	if !strings.Contains(first, `"total":2`) || !strings.Contains(first, `"actualPath":"/Media/ep.mkv"`) || !strings.Contains(first, `"readOnly":true`) || strings.Contains(strings.ToLower(first), "secret") || strings.Contains(first, "bad.invalid") {
		t.Fatal(first)
	}
	second := req("GET", "temp-import/previews/old?offset=1&limit=1", 200)
	if strings.Contains(second, "bad.invalid") || !strings.Contains(second, "historical-2") {
		t.Fatal(second)
	}
	req("GET", "temp-import/previews/lost", 410)
	req("GET", "temp-import/previews/unrelated", 404)
	req("GET", "temp-import/previews/old?offset=-1", 400)
	req("POST", "temp-import/previews", 410)
	req("POST", "temp-import/previews/old/apply", 410)
	changed := append([]migration.ManualHistoryRow{}, rows...)
	changed[0].Digest = "changed"
	if err = d.Runtime.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { return migration.ApplyManualHistory(c, tx, changed) }); err == nil {
		t.Fatal("overwrote history")
	}
	var jobs int
	if err = d.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run").Scan(&jobs); err != nil || jobs != 0 {
		t.Fatalf("old history queued jobs %d %v", jobs, err)
	}
	if got := req("GET", "temp-import/previews/old", 200); !strings.Contains(got, "ep.mkv") {
		t.Fatal(got)
	}
}
