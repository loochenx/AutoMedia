package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/proxy"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

type fixtureGrantRemote struct {
	count  atomic.Int32
	result storage.RemoteFile
	err    error
}

func (f *fixtureGrantRemote) VerifySingleFile(_ context.Context, id string) (storage.RemoteFile, error) {
	f.count.Add(1)
	return f.result, f.err
}

func TestAssetAuthorityHTTP(t *testing.T) {
	ctx := context.Background()
	tmp := t.TempDir()
	root := filepath.Join(tmp, "media")
	keyPath := filepath.Join(tmp, "key")
	const remoteRoot = "/library"
	remotePath := "/library/tv/Fixture [tmdbid=42]/Season 01/Fixture S01E01.mkv"
	strmPath := filepath.Join(root, "tv", "Fixture [tmdbid=42]", "Season 01", "Fixture S01E01.strm")
	if e := os.MkdirAll(filepath.Dir(strmPath), 0700); e != nil {
		t.Fatal(e)
	}
	key := []byte(strings.Repeat("k", 32))
	if e := os.WriteFile(keyPath, key, 0600); e != nil {
		t.Fatal(e)
	}
	url, e := proxy.BuildSTRMURL("https://nas.test", remotePath, "pc", "drive", key)
	if e != nil {
		t.Fatal(e)
	}
	bytes := []byte(url + "\n")
	if e = os.WriteFile(strmPath, bytes, 0600); e != nil {
		t.Fatal(e)
	}
	data := filepath.Join(tmp, "data")
	if e = os.Mkdir(data, 0700); e != nil {
		t.Fatal(e)
	}
	ds, e := db.OpenDualStore(ctx, data)
	if e != nil {
		t.Fatal(e)
	}
	defer func() {
		if ds != nil {
			ds.Close(ctx)
		}
	}()
	seedLegacyHTTPSettings(t, ds, fmt.Sprintf(`{"localMediaRoot":%s,"targetDir":%s}`, mustJSONString(root), mustJSONString(remoteRoot)))
	provider := &fixtureGrantRemote{result: storage.RemoteFile{Provider: "pan115", RemoteID: "123", ParentID: "34", Name: filepath.Base(remotePath), Path: remotePath, SizeBytes: 100, ProviderMeta: map[string]string{"pickcode": "pc"}}}
	start := func(d *db.DualStore) (*Server, *http.Cookie, string) {
		s := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(0, nil), "", "test")
		attachTestConfig(t, s, d)
		s.AttachStore(d)
		s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
		s.AttachAssetGrantRuntime("bound", "drive", keyPath, provider)
		c, csrf := loginForConfig(t, s)
		return s, c, csrf
	}
	s, c, csrf := start(ds)
	write := func(q string, args ...any) {
		t.Helper()
		if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q, args...); return e }); err != nil {
			t.Fatal(err)
		}
	}
	write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',42,'Fixture','x'); INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','w',1,1)`)
	write(`INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,provider_meta_json,status,file_size_bytes,created_at,updated_at)
    VALUES('a','w','e','pan115','123',?,?, '{"delivery_account_binding":"bound","pickcode":"pc","order_id":"o","transfer_id":"t"}','active',100,'x','x')`, remotePath, strmPath)
	req := func(method, path, body string, expected int, contains ...string) *httptest.ResponseRecorder {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, body, c, csrf)
		if w.Code != expected {
			t.Fatalf("%s got %d: %s", path, w.Code, w.Body.String())
		}
		for _, v := range contains {
			if !strings.Contains(w.Body.String(), v) {
				t.Fatalf("%s missing %s: %s", path, v, w.Body.String())
			}
		}
		return w
	}
	base := "upgrade-assets/a/"
	const p1 = `{"versionId":"a","version":%d,"scope":"restore_only"}`
	const cmd = `{"versionId":"a","version":%d,"scope":"restore_only","operationId":"%s","previewId":"%s","confirm":true}`
	const revoke = `{"versionId":"a","version":%d,"scope":"restore_only","operationId":"%s","confirm":true}`
	preview := func(ver int, source string) string {
		t.Helper()
		w := req("POST", base+"binding-preview", fmt.Sprintf(p1, ver), 200, source)
		var v struct{ PreviewID string }
		if e := json.Unmarshal(w.Body.Bytes(), &v); e != nil || v.PreviewID == "" {
			t.Fatal("preview unavailable")
		}
		return v.PreviewID
	}
	req("POST", base+"binding-preview", fmt.Sprintf(p1, 1), 409) // no observation
	req("POST", "assets/roots/root_default/scan", "", 202)
	write(`INSERT INTO asset_delivery_receipt VALUES('a','w','e','o','t','pan115','bound','123',?,?,?,'x')`, remotePath, strmPath, digestString(string(bytes)))
	first := preview(1, "delivery_receipt")
	if provider.count.Load() != 0 {
		t.Fatal("receipt-backed grant queried provider")
	}
	req("POST", base+"bind", strings.Replace(fmt.Sprintf(cmd, 1, "bad", first), `"confirm":true`, `"confirm":false`, 1), 409)
	if w := configReq(s, "POST", "/api/v1/"+base+"bind", fmt.Sprintf(cmd, 1, "noauth", first), nil, ""); w.Code != 401 {
		t.Fatal(w.Code)
	}
	if w := configReq(s, "POST", "/api/v1/"+base+"bind", fmt.Sprintf(cmd, 1, "nocsrf", first), c, ""); w.Code != 403 {
		t.Fatal(w.Code)
	}
	// A changed file with the same length cannot pass the stored evidence.
	if e = os.WriteFile(strmPath, append([]byte("x"), bytes[1:]...), 0600); e != nil {
		t.Fatal(e)
	}
	req("POST", base+"bind", fmt.Sprintf(cmd, 1, "changed", first), 409)
	if e = os.WriteFile(strmPath, bytes, 0600); e != nil {
		t.Fatal(e)
	}
	req("POST", "assets/roots/root_default/scan", "", 202)
	first = preview(1, "delivery_receipt")
	// Concurrent exact replays plus a conflicting request, all under one
	// authorization preview and CAS version.
	const path = "upgrade-assets/a/bind"
	var wg sync.WaitGroup
	codes := make(chan int, 2)
	for _, op := range []string{"win1", "win2"} {
		wg.Add(1)
		go func(op string) {
			defer wg.Done()
			codes <- configReq(s, "POST", "/api/v1/"+path, fmt.Sprintf(cmd, 1, op, first), c, csrf).Code
		}(op)
	}
	wg.Wait()
	close(codes)
	success, conflict := 0, 0
	for code := range codes {
		if code == 200 {
			success++
		}
		if code == 409 {
			conflict++
		}
	}
	if success != 1 || conflict != 1 {
		t.Fatalf("race %d/%d", success, conflict)
	}
	var winner string
	if e = ds.Core.ReadDB().QueryRow("SELECT operation_id FROM asset_authority_event WHERE version=2").Scan(&winner); e != nil {
		t.Fatal(e)
	}
	r := req("POST", base+"bind", fmt.Sprintf(cmd, 1, winner, first), 200, `"state":"granted"`, `"version":2`)
	if got := req("GET", base+"binding-operations/"+winner, "", 200); got.Body.String() != r.Body.String() {
		t.Fatal("replay receipt differs")
	}
	req("POST", base+"bind", fmt.Sprintf(cmd, 1, winner, "another"), 409)
	req("GET", "upgrade-assets", "", 200, `"grantState":"granted"`, `"canRevoke":true`, `"ownership":"unknown"`, `"hasReceipt":true`)
	if _, e = s.checkAssetAuthorityForRestore(ctx, ds.Core.ReadDB(), "a", 2); e != nil {
		t.Fatal("grant consumer denied valid current asset", e)
	}
	req("POST", base+"revoke", fmt.Sprintf(revoke, 2, "rev1"), 200, `"state":"revoked"`, `"version":3`)
	if _, e = s.checkAssetAuthorityForRestore(ctx, ds.Core.ReadDB(), "a", 2); e == nil {
		t.Fatal("revoked grant still usable")
	}
	req("POST", base+"revoke", fmt.Sprintf(revoke, 2, "rev1"), 200)
	req("POST", base+"revoke", fmt.Sprintf(revoke, 2, "revOther"), 409)
	// New process and DB reopen, not just API re-read.
	ds.Close(ctx)
	ds = nil
	ds, e = db.OpenDualStore(ctx, data)
	if e != nil {
		t.Fatal(e)
	}
	s, c, csrf = start(ds)
	req("GET", "upgrade-assets", "", 200, `"grantState":"revoked"`, `"bindingVersion":3`)
	req("GET", base+"binding-operations/rev1", "", 200, `"state":"revoked"`)
	req("POST", base+"bind", fmt.Sprintf(cmd, 1, winner, first), 200, `"state":"granted"`) // history only
	req("GET", "upgrade-assets", "", 200, `"grantState":"revoked"`)
	var receipts int
	if e = ds.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&receipts); e != nil || receipts != 1 {
		t.Fatal(receipts, e)
	}
	// An account mismatch cannot even request the provider.
	write(`UPDATE media_asset SET provider_meta_json=json_set(provider_meta_json,'$.delivery_account_binding','other') WHERE id='a'`)
	req("POST", base+"binding-preview", fmt.Sprintf(p1, 3), 409)
	if provider.count.Load() != 0 {
		t.Fatal("wrong account queried")
	}
	write(`UPDATE media_asset SET provider_meta_json=json_set(provider_meta_json,'$.delivery_account_binding','bound') WHERE id='a'`)
	expired := preview(3, "delivery_receipt")
	write(`UPDATE asset_authority_preview SET expires_at=1 WHERE id=?`, expired)
	req("POST", base+"bind", fmt.Sprintf(cmd, 3, "expired", expired), 409)
	stale := preview(3, "delivery_receipt")
	if e = os.Rename(root, root+".detached"); e != nil {
		t.Fatal(e)
	}
	if e = os.Mkdir(root, 0700); e != nil {
		t.Fatal(e)
	}
	req("POST", base+"bind", fmt.Sprintf(cmd, 3, "detached", stale), 409)
	if e = os.Rename(root, root+".unused"); e != nil {
		t.Fatal(e)
	}
	if e = os.Rename(root+".detached", root); e != nil {
		t.Fatal(e)
	}
	req("POST", "assets/roots/root_default/scan", "", 202)
	stale = preview(3, "delivery_receipt")
	// Another episode's claimed remote ID conflicts even though the original
	// file and signing key still match. No proof may cross the coordinates.
	write(`INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e2','w',1,2);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)VALUES('x','w','e2','123','/elsewhere','/elsewhere.strm','unverified','x','x')`)
	req("POST", base+"bind", fmt.Sprintf(cmd, 3, "conflicted", stale), 409)
	// Original delivery remains immutable even after revocation.
	if e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("DELETE FROM asset_delivery_receipt WHERE asset_id='a'")
		return e
	}); e == nil {
		t.Fatal("delivery receipt removed")
	}
}

func TestAssetAuthorityUnreceiptedSingleFile(t *testing.T) {
	tmp := t.TempDir()
	root := filepath.Join(tmp, "media")
	keyPath := filepath.Join(tmp, "key")
	remotePath := "/library/TV/Fixture [tmdbid=42]/Season 01/Fixture S01E01.mkv"
	local := filepath.Join(root, "TV", "Fixture [tmdbid=42]", "Season 01", "Fixture S01E01.strm")
	if e := os.MkdirAll(filepath.Dir(local), 0700); e != nil {
		t.Fatal(e)
	}
	key := []byte(strings.Repeat("k", 32))
	if e := os.WriteFile(keyPath, key, 0600); e != nil {
		t.Fatal(e)
	}
	url, e := proxy.BuildSTRMURL("https://nas.test", remotePath, "pc", "drive", key)
	if e != nil {
		t.Fatal(e)
	}
	if e = os.WriteFile(local, []byte(url), 0600); e != nil {
		t.Fatal(e)
	}
	s, ds, c, csrf := settingsHTTPWithLegacy(t, fmt.Sprintf(`{"localMediaRoot":%s,"targetDir":"/library"}`, mustJSONString(root)))
	s.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	provider := &fixtureGrantRemote{result: storage.RemoteFile{Provider: "pan115", RemoteID: "123", ParentID: "34", Path: remotePath, SizeBytes: 99, ProviderMeta: map[string]string{"pickcode": "pc"}}}
	s.AttachAssetGrantRuntime("bound", "drive", keyPath, provider)
	write := func(q string, args ...any) {
		t.Helper()
		if err := ds.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q, args...); return e }); err != nil {
			t.Fatal(err)
		}
	}
	write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',42,'Fixture','x'); INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','w',1,1)`)
	write(`INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,file_size_bytes,provider_meta_json,status,created_at,updated_at)
      VALUES('a','w','e','123',?,?,100,'{"pickcode":"pc","delivery_account_binding":"other"}','active','x','x')`, remotePath, local)
	req := func(path, body string, code int) *httptest.ResponseRecorder {
		t.Helper()
		w := configReq(s, "POST", "/api/v1/"+path, body, c, csrf)
		if w.Code != code {
			t.Fatalf("%s got %d: %s", path, w.Code, w.Body.String())
		}
		return w
	}
	req("assets/roots/root_default/scan", "", 202)
	const preview = `{"versionId":"a","version":1,"scope":"restore_only"}`
	req("upgrade-assets/a/binding-preview", preview, 409)
	if provider.count.Load() != 0 {
		t.Fatal("wrong account queried")
	}
	write(`UPDATE media_asset SET provider_meta_json=json_set(provider_meta_json,'$.delivery_account_binding','bound')`)
	req("upgrade-assets/a/binding-preview", preview, 409) // size mismatch
	if provider.count.Load() != 1 {
		t.Fatal(provider.count.Load())
	}
	provider.result.SizeBytes = 100
	r := req("upgrade-assets/a/binding-preview", preview, 200)
	var p struct{ PreviewID string }
	if json.Unmarshal(r.Body.Bytes(), &p) != nil || !strings.Contains(r.Body.String(), "user_verified_file") {
		t.Fatal(r.Body.String())
	}
	req("upgrade-assets/a/bind", fmt.Sprintf(`{"versionId":"a","version":1,"scope":"restore_only","operationId":"adopt","confirm":true,"previewId":"%s"}`, p.PreviewID), 200)
	if provider.count.Load() != 2 {
		t.Fatal("confirmation queried remote again")
	}
	var receipts int
	if er := ds.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&receipts); er != nil || receipts != 0 {
		t.Fatal("fabricated delivery", receipts, er)
	}
}
