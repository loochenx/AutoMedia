package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestV6AssetRootsRegisterScanLibraryAndPoster(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	// Prepare a real temporary local media directory with 1 present STRM, 1 missing STRM, and 1 poster.jpg
	mediaRoot := t.TempDir()
	showDir := filepath.Join(mediaRoot, "凡人修仙传 {tmdb-106557}", "Season 01")
	if err := os.MkdirAll(showDir, 0o755); err != nil {
		t.Fatalf("mkdir showDir: %v", err)
	}
	presentSTRM := filepath.Join(showDir, "S01E01.strm")
	missingSTRM := filepath.Join(showDir, "S01E02.strm")
	if err := os.WriteFile(presentSTRM, []byte("/redirect?fid=1"), 0o644); err != nil {
		t.Fatalf("write strm: %v", err)
	}
	posterBytes := []byte{0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10}
	if err := os.WriteFile(filepath.Join(filepath.Dir(showDir), "poster.jpg"), posterBytes, 0o644); err != nil {
		t.Fatalf("write poster: %v", err)
	}

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('runtime_settings', 'v7', ?, ?)
		`, `{"localMediaRoot":`+mustJSONString(mediaRoot)+`}`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, year, updated_at)
			VALUES ('tv:106557', 'tv', 106557, '凡人修仙传', 'Fanren', 2020, ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:106557:S01E01', 'tv:106557', 1, 1, '2020-07-25', '第 1 集'),
			       ('tv:106557:S01E02', 'tv:106557', 1, 2, '2020-07-25', '第 2 集'),
			       ('tv:106557:S01E03', 'tv:106557', 1, 3, '2020-08-01', '第 3 集')
		`); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, created_at, updated_at)
			VALUES ('sub_fanren', 'tv:106557', 1, 'active', '{}', '{}', ?, ?)
		`, now, now); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, status, created_at, updated_at
			) VALUES
				('ast_e1', 'tv:106557', 'tv:106557:S01E01', 'fid_e1', '/Media/凡人/S01E01.mkv', ?, 2147483648, '2160p', 'DV', 10, 'active', ?, ?),
				('ast_e2', 'tv:106557', 'tv:106557:S01E02', 'fid_e2', '/Media/凡人/S01E02.mkv', ?, 1073741824, '1080p', '', 8, 'active', ?, ?)
		`, presentSTRM, now, now, missingSTRM, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Register validation: wrong path -> 409, mountConfirmed=false -> 400, valid -> 202
	if rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": "/wrong/path",
		"mountConfirmed": true,
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on mismatched configuredPath, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": mediaRoot,
		"mountConfirmed": false,
	}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on mountConfirmed=false, got %d", rec.Code)
	}

	rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": mediaRoot,
		"mountConfirmed": true,
	})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("register = %d, body = %s", rec.Code, rec.Body.String())
	}
	var regResp struct {
		JobID  string `json:"jobId"`
		RootID string `json:"rootId"`
		ScanID string `json:"scanId"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &regResp)
	if regResp.RootID == "" || regResp.ScanID == "" {
		t.Fatalf("unexpected register response: %+v", regResp)
	}

	// Presence in the catalog alone is not proof that a local STRM exists.
	subView := doReq(http.MethodGet, "/api/v1/subscriptions/sub_fanren", nil)
	if subView.Code != 200 || !strings.Contains(subView.Body.String(), `"presentCount":1`) || !strings.Contains(subView.Body.String(), `"inventoryState":"current"`) {
		t.Fatal(subView.Body.String())
	}
	guard := doReq(http.MethodPost, "/api/v1/system/strm/orphans/delete", map[string]any{"paths": []string{presentSTRM}})
	if guard.Code != 409 || !strings.Contains(guard.Body.String(), "仅支持只读预演") {
		t.Fatal(guard.Code, guard.Body.String())
	}
	if _, e := os.Stat(presentSTRM); e != nil {
		t.Fatal(e)
	}
	// 2. GET /api/v1/assets/roots & /roots/{root_id} & /scans & /scans/{scan_id}/issues
	rec = doReq(http.MethodGet, "/api/v1/assets/roots", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), regResp.RootID) {
		t.Fatalf("roots list = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"issueCount":1`) {
		t.Fatalf("root detail should detect 1 missing STRM: %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/scans/"+regResp.ScanID+"/issues", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "missing_on_disk") || !strings.Contains(rec.Body.String(), "S01E02.strm") {
		t.Fatalf("scan issues = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 3. POST /api/v1/assets/roots/{id}/scan triggers a fresh scan
	rec = doReq(http.MethodPost, "/api/v1/assets/roots/"+regResp.RootID+"/scan", nil)
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"scanId":"scan_`) {
		t.Fatalf("root scan = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. Library endpoints: /library, /library/stats, /library/preview, /library/tv/{tmdb}/episodes, /library/{kind}/{tmdb}/files
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library?kind=tv", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "凡人修仙传") {
		t.Fatalf("root library = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/stats", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"tv":1`) || !strings.Contains(rec.Body.String(), `"assets":2`) {
		t.Fatalf("library stats = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/preview?query=凡人", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "凡人修仙传") {
		t.Fatalf("library preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/tv/106557/episodes?season=1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total":3`) || !strings.Contains(rec.Body.String(), `"state":"missing"`) {
		t.Fatalf("library tv episodes = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/tv/106557/files", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total":2`) || !strings.Contains(rec.Body.String(), `"resolution":"2160p"`) {
		t.Fatalf("library work files = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Reconciliation preview distinguishes registered-but-absent S01E02 and unregistered S01E03
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/reconciliation-preview?subscriptionId=sub_fanren", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"missingCount":2`) || !strings.Contains(rec.Body.String(), "tv:106557:S01E03") {
		t.Fatalf("reconciliation-preview = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 6. Video sizes collection + report retrieval
	rec = doReq(http.MethodPost, "/api/v1/assets/roots/"+regResp.RootID+"/video-sizes", map[string]any{})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("video-sizes start = %d, body = %s", rec.Code, rec.Body.String())
	}
	var vszResp struct {
		JobID      string `json:"jobId"`
		Total      int    `json:"total"`
		TotalBytes int64  `json:"totalBytes"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &vszResp)
	if vszResp.JobID == "" || vszResp.Total != 2 || vszResp.TotalBytes != 3221225472 {
		t.Fatalf("unexpected video-sizes response: %+v", vszResp)
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/video-sizes/"+vszResp.JobID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"totalBytes":3221225472`) {
		t.Fatalf("video-sizes report = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 7. Local poster endpoint serves poster.jpg with Cache-Control
	rec = doReq(http.MethodGet, "/api/v1/assets/ast_e1/poster", nil)
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "image/jpeg" || !bytes.Equal(rec.Body.Bytes(), posterBytes) {
		t.Fatalf("asset poster = %d ct=%s len=%d", rec.Code, rec.Header().Get("Content-Type"), rec.Body.Len())
	}
	if rec := doReq(http.MethodGet, "/api/v1/assets/nonexistent/poster", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for missing poster, got %d", rec.Code)
	}
}

func mustJSONString(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}

func TestInventoryEvidenceFailureAndScope(t *testing.T) {
	root := filepath.Join(t.TempDir(), "library")
	s, d, cookie, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(root)+`}`)
	get := func(path string) string { return configReq(s, "GET", path, "", cookie, csrf).Body.String() }
	scan := func() *httptest.ResponseRecorder {
		return configReq(s, "POST", "/api/v1/assets/roots/root_default/scan", "", cookie, csrf)
	}
	if b := get("/api/v1/assets/roots/root_default"); strings.Contains(b, "scan_v7_default") || strings.Contains(b, `"isFresh":true`) {
		t.Fatalf("invented inventory %s", b)
	}
	if b := scan(); b.Code < 400 || strings.Contains(b.Body.String(), `"status":"succeeded"`) {
		t.Fatalf("nonexistent root claimed success: %d %s", b.Code, b.Body.String())
	}
	if e := os.Mkdir(root, 0700); e != nil {
		t.Fatal(e)
	}
	write := func(name string) {
		t.Helper()
		if e := os.WriteFile(name, []byte("fixture"), 0600); e != nil {
			t.Fatal(e)
		}
	}
	a, b, other := filepath.Join(root, "one.strm"), filepath.Join(root, "absent.strm"), root+"-other/other.strm"
	write(a)
	write(filepath.Join(root, "unregistered.strm"))
	write(filepath.Join(root, "retired.strm"))
	if e := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		if _, e := tx.Exec("INSERT INTO media_work(id,media_type,primary_tmdb_id,title,original_title,updated_at)VALUES('w','tv',8,'w','w','1'); INSERT INTO media_episode(id,work_id,season_number,episode_number)VALUES('e','w',1,1)"); e != nil {
			return e
		}
		for i, p := range []string{a, b, other, filepath.Join(root, "retired.strm")} {
			status := "active"
			if i == 3 {
				status = "replaced"
			}
			if _, e := tx.Exec("INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)VALUES(?,'w','e',?,'x',?,?,'1','1')", p, p, p, status); e != nil {
				return e
			}
		}
		return nil
	}); e != nil {
		t.Fatal(e)
	}
	if resp := scan(); resp.Code != 202 {
		t.Fatalf("scan %d %s", resp.Code, resp.Body.String())
	}
	if v := get("/api/v1/assets/roots/root_default"); !strings.Contains(v, `"present":1`) || !strings.Contains(v, `"missingCandidate":1`) {
		t.Fatal(v)
	}
	if v := get("/api/v1/assets/roots/root_default/assets?state=present"); strings.Contains(v, b) || strings.Contains(v, other) || !strings.Contains(v, a) {
		t.Fatal(v)
	}
	if v := get("/api/v1/system/strm/orphans"); !strings.Contains(v, "unregistered.strm") || strings.Contains(v, "retired.strm") {
		t.Fatal(v)
	}
	if e := os.Rename(root, root+".detached"); e != nil {
		t.Fatal(e)
	}
	if v := scan(); v.Code < 400 {
		t.Fatal(v.Body.String())
	}
	if v := get("/api/v1/assets/roots/root_default"); strings.Contains(v, `"isFresh":true`) || !strings.Contains(v, "scan_") {
		t.Fatal(v)
	}
	if v := get("/api/v1/system/strm/orphans"); strings.Contains(v, "unregistered.strm") {
		t.Fatal(v)
	}
}

func TestInventoryLargeScopeInterruptionAndChangedFilePreview(t *testing.T) {
	ctx := context.Background()
	root := t.TempDir()
	s, d, cookie, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(root)+`}`)
	binding := persistedAssetRoot{ID: "root_default", Path: root, BindingVersion: 1}
	if e := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,original_title,updated_at) VALUES('w','tv',9,'w','w','1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','w',1,1);
 WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<5010) INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)
 SELECT 'outside'||i,'w','e',i,'/library','/elsewhere/'||i||'.strm','active','1','1' FROM n;
 `)
		if err != nil {
			return err
		}
		for _, local := range []string{"last.strm", "empty.strm", "alias.strm"} {
			p := filepath.Join(root, local)
			if _, err = tx.ExecContext(c, "INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES(?,'w','e',?,'/library',?,'active','1','1')", local, local, p); err != nil {
				return err
			}
		}
		return nil
	}); e != nil {
		t.Fatal(e)
	}
	orphan := filepath.Join(root, "orphan.strm")
	for _, n := range []string{orphan, filepath.Join(root, "last.strm")} {
		if err := os.WriteFile(n, []byte("example"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "empty.strm"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(root, "last.strm"), filepath.Join(root, "alias.strm")); err != nil {
		t.Fatal(err)
	}
	sc, _, err := s.runAssetRootScan(ctx, binding)
	if err != nil || sc.PresentCount != 1 || sc.IssueCount != 2 {
		t.Fatal(sc, err)
	}
	if p := configReq(s, "GET", "/api/v1/assets/roots/root_default/assets?quarantined=true", "", cookie, csrf); !strings.Contains(p.Body.String(), "empty.strm") || !strings.Contains(p.Body.String(), "alias.strm") {
		t.Fatal(p.Body.String())
	}
	if err = os.WriteFile(orphan, []byte("different fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	p, err := s.orphanPreview(ctx)
	if err != nil || p.Total != 0 || p.State != "unverified" {
		t.Fatal(p, err)
	}
	cancelCtx, cancel := context.WithCancel(ctx)
	cancel()
	if _, _, err = s.runAssetRootScan(cancelCtx, binding); err == nil {
		t.Fatal("canceled scan not reported")
	}
	ev := s.inventoryState(ctx, binding)
	if ev.Fresh || ev.Complete.ID != sc.ID {
		t.Fatal(ev)
	}
	var files int
	if err = d.Core.ReadDB().QueryRow("SELECT COUNT(*) FROM inventory_file WHERE scan_id=?", sc.ID).Scan(&files); err != nil || files != 3 {
		t.Fatal(files, err)
	}
}
func TestInventoryScheduleHTTPWriteFailureAndEmptyRoot(t *testing.T) {
	root := t.TempDir()
	s, d, cookie, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(root)+`}`)
	if r := configReq(s, "PUT", "/api/v1/assets/roots/missing/schedule", `{"enabled":true}`, cookie, csrf); r.Code != 404 {
		t.Fatal(r.Code, r.Body.String())
	}
	set := func() *httptest.ResponseRecorder {
		return configReq(s, "PUT", "/api/v1/assets/roots/root_default/schedule", `{"enabled":true}`, cookie, csrf)
	}
	before := time.Now()
	r := set()
	after := time.Now()
	var sched struct {
		Enabled         bool   `json:"enabled"`
		IntervalSeconds int    `json:"intervalSeconds"`
		Next            string `json:"nextScanAt"`
	}
	if json.Unmarshal(r.Body.Bytes(), &sched) != nil || r.Code != 200 || sched.Next == "" {
		t.Fatal(r.Body.String())
	}
	due, err := time.Parse(time.RFC3339Nano, sched.Next)
	// The first scheduled slot is the next quarter-hour, not a scan triggered by enabling.
	if err != nil || !sched.Enabled || sched.IntervalSeconds != 900 || !due.After(before) ||
		due.After(after.Add(15*time.Minute)) || due.Unix()%900 != 0 || due.Nanosecond() != 0 {
		t.Fatalf("invalid first scheduled slot: %s (request window %v to %v)", r.Body.String(), before, after)
	}
	var runs int
	if err := d.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM job_run WHERE job_kind='asset_inventory_scan'").Scan(&runs); err != nil || runs != 0 {
		t.Fatalf("enabling the schedule must not run a scan: %d %v", runs, err)
	}
	if r := configReq(s, "GET", "/api/v1/assets/roots/root_default", "", cookie, csrf); !strings.Contains(r.Body.String(), sched.Next) {
		t.Fatal(r.Body.String())
	}
	if err := d.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("CREATE TRIGGER block_schedule BEFORE UPDATE ON app_config WHEN NEW.section='inventory_schedule' BEGIN SELECT RAISE(ABORT,'fixture');END")
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if r := set(); r.Code != 500 {
		t.Fatal(r.Body.String())
	}
	if r := configReq(s, "POST", "/api/v1/assets/roots/root_default/scan", "", cookie, csrf); r.Code != 202 {
		t.Fatal(r.Body.String())
	}
	if r := configReq(s, "GET", "/api/v1/system/strm/orphans", "", cookie, csrf); !strings.Contains(r.Body.String(), `"state":"complete"`) {
		t.Fatal(r.Body.String())
	}
}

func TestInventoryPermissionAndMountMismatchKeepLastSnapshot(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permission denial requires an unprivileged account")
	}
	r := filepath.Join(t.TempDir(), "mount")
	if e := os.MkdirAll(filepath.Join(r, "sub"), 0700); e != nil {
		t.Fatal(e)
	}
	s, _, cookie, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(r)+`}`)
	root := persistedAssetRoot{ID: "root_default", Path: r, BindingVersion: 1}
	ctx := context.Background()
	good, _, err := s.runAssetRootScan(ctx, root)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(filepath.Join(r, "sub"), 0000); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(filepath.Join(r, "sub"), 0700)
	if _, _, err = s.runAssetRootScan(ctx, root); err == nil {
		t.Fatal("unreadable subtree published")
	}
	if ev := s.inventoryState(ctx, root); ev.Fresh || ev.Complete.ID != good.ID {
		t.Fatal(ev)
	}
	if e := os.Chmod(filepath.Join(r, "sub"), 0700); e != nil {
		t.Fatal(e)
	}
	if e := os.Rename(r, r+"-detached"); e != nil {
		t.Fatal(e)
	}
	if e := os.Mkdir(r, 0700); e != nil {
		t.Fatal(e)
	}
	if _, _, err = s.runAssetRootScan(ctx, root); err == nil {
		t.Fatal("replacement mount accepted without rebinding")
	}
	resp := configReq(s, "POST", "/api/v1/system/strm/orphans/delete", `{"paths":["/synthetic/not-a-file.strm"]}`, cookie, csrf)
	if resp.Code != 409 {
		t.Fatal(resp.Code, resp.Body.String())
	}
}
