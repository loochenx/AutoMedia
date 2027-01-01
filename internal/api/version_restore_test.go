package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/proxy"
	"automedia/internal/runtime/orchestrator"
)

type versionFakeProvider struct {
	files   map[string]storage.RemoteFile
	queried []string
	fail    error
}

func (v *versionFakeProvider) VerifySingleFile(_ context.Context, id string) (storage.RemoteFile, error) {
	v.queried = append(v.queried, id)
	if v.fail != nil {
		return storage.RemoteFile{}, v.fail
	}
	return v.files[id], nil
}

type versionFixture struct {
	s                                                *Server
	q                                                *qFixture
	root, path, oldPath, curPath, oldBytes, curBytes string
	snapshot                                         *versionFakeProvider
}

func versionFixtureNew(t *testing.T) *versionFixture { return versionFixtureWithHistory(t, true) }
func versionFixtureWithHistory(t *testing.T, withOld bool) *versionFixture {
	t.Helper()
	root, e := filepath.EvalSymlinks(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	if os.Geteuid() == 0 {
		t.Skip("exclusive restore requires dedicated non-root service UID")
	}
	if e = os.Chmod(root, 0700); e != nil {
		t.Fatal(e)
	}
	did, e := dirIdentity(root)
	if e != nil {
		t.Fatal(e)
	}
	t.Setenv(strm.ExclusiveRootEnv, fmt.Sprintf("v1:%d:%s:%s", os.Geteuid(), did, root))
	oldRemote := "/library/TV/Fixture [tmdbid=42]/Season 01/Fixture S01E01.mkv"
	newRemote := "/library/TV/Fixture [tmdbid=42]/Season 01/Fixture S01E01.mp4"
	local := filepath.Join(root, "TV", "Fixture [tmdbid=42]", "Season 01", "Fixture S01E01.strm")
	if e = os.MkdirAll(filepath.Dir(local), 0700); e != nil {
		t.Fatal(e)
	}
	key := []byte(strings.Repeat("k", 32))
	keyPath := filepath.Join(t.TempDir(), "key")
	if e = os.WriteFile(keyPath, key, 0600); e != nil {
		t.Fatal(e)
	}
	redirectBase := "https://nas.invalid"
	oldURL, e := proxy.BuildSTRMURL(redirectBase, oldRemote, "pc-old", "drive", key)
	if e != nil {
		t.Fatal(e)
	}
	curURL, e := proxy.BuildSTRMURL(redirectBase, newRemote, "pc-new", "drive", key)
	if e != nil {
		t.Fatal(e)
	}
	oldBytes, curBytes := oldURL+"\n", curURL+"\n"
	if e = os.WriteFile(local, []byte(curBytes), 0600); e != nil {
		t.Fatal(e)
	}
	s, d, c, csrf := settingsHTTPWithLegacy(t, fmt.Sprintf(`{"localMediaRoot":%s,"targetDir":"/library","redirectBaseURL":%s}`, mustJSONString(root), mustJSONString(redirectBase)))
	s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	p := &versionFakeProvider{files: map[string]storage.RemoteFile{"123": {Provider: "pan115", RemoteID: "123", ParentID: "4", Name: filepath.Base(oldRemote), Path: oldRemote, SizeBytes: 111, ProviderMeta: map[string]string{"pickcode": "pc-old"}},
		"124": {Provider: "pan115", RemoteID: "124", ParentID: "4", Name: filepath.Base(newRemote), Path: newRemote, SizeBytes: 222, ProviderMeta: map[string]string{"pickcode": "pc-new"}}}}
	s.AttachAssetGrantRuntime("bound", "drive", keyPath, p)
	q := &qFixture{s, t, d, c, csrf, root, local, ""}
	f := &versionFixture{s, q, root, local, oldRemote, newRemote, oldBytes, curBytes, p}
	f.write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',42,'Fixture','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number)VALUES('e','w',1,1);
 INSERT INTO subscription(id,work_id,season_number,auto_upgrade,created_at,updated_at)VALUES('s','w',1,1,'x','x');
 INSERT INTO app_config VALUES('upgrade_rules','same','{"id":"same","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":42,"season":1}}','x');
 INSERT INTO app_config VALUES('upgrade_rules','other','{"id":"other","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":43,"season":1}}','x')`)
	for _, x := range []struct {
		id, remote, pc, fid, state, bytes string
		size                              int
	}{{"old", oldRemote, "pc-old", "123", "replaced", oldBytes, 111}, {"cur", newRemote, "pc-new", "124", "active", curBytes, 222}} {
		if x.id == "old" && !withOld {
			continue
		}
		meta, _ := json.Marshal(map[string]string{"pickcode": x.pc, "order_id": "o" + x.id, "transfer_id": "t" + x.id, "delivery_account_binding": "bound"})
		f.write(`INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,provider_meta_json,file_size_bytes,status,created_at,updated_at)VALUES(?,'w','e','pan115',?,?,?,?,?,?,'x','x')`, x.id, x.fid, x.remote, local, string(meta), x.size, x.state)
		f.write(`INSERT INTO asset_delivery_receipt VALUES(?,'w','e',?,?,'pan115','bound',?,?,?,?,'x')`, x.id, "o"+x.id, "t"+x.id, x.fid, x.remote, local, digestString(x.bytes))
	}
	q.rescan()
	return f
}
func (f *versionFixture) write(q string, args ...any) {
	f.q.t.Helper()
	if e := f.q.d.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q, args...); return e }); e != nil {
		f.q.t.Fatal(e)
	}
}
func (f *versionFixture) req(method, path, body string, want int) *httptest.ResponseRecorder {
	f.q.t.Helper()
	r := configReq(f.s, method, "/api/v1/"+path, body, f.q.c, f.q.csrf)
	if r.Code != want {
		f.q.t.Fatalf("%s got %d: %s", path, r.Code, r.Body.String())
	}
	return r
}
func (f *versionFixture) grant(id string, version int) {
	p := f.req("POST", "upgrade-assets/"+id+"/binding-preview", fmt.Sprintf(`{"versionId":%q,"version":%d,"scope":"restore_only"}`, id, version), 200)
	var pv struct{ PreviewID string }
	if json.Unmarshal(p.Body.Bytes(), &pv) != nil || pv.PreviewID == "" {
		f.q.t.Fatal("missing preview")
	}
	f.req("POST", "upgrade-assets/"+id+"/bind", fmt.Sprintf(`{"versionId":%q,"version":%d,"scope":"restore_only","previewId":%q,"operationId":"grant-%s-%d","confirm":true}`, id, version, pv.PreviewID, id, version), 200)
}
func (f *versionFixture) plan(old, current string, rev, grant int) versionOperation {
	f.q.t.Helper()
	res := f.req("POST", "recycle-entries/"+old+"/version-preview", fmt.Sprintf(`{"currentAssetId":%q,"version":%d,"grantVersion":%d}`, current, rev, grant), 200)
	var x struct{ ID, Digest string }
	if json.Unmarshal(res.Body.Bytes(), &x) != nil || x.ID == "" {
		f.q.t.Fatal("missing plan")
	}
	v, e := f.s.versionLoad(context.Background(), f.q.d.Core.ReadDB(), consoleOwnerID, x.ID, old)
	if e != nil || v.Digest != x.Digest {
		f.q.t.Fatal(e)
	}
	return v
}
func confirmBody(v versionOperation) string {
	return fmt.Sprintf(`{"operationId":%q,"digest":%q,"confirm":true}`, v.ID, v.Digest)
}
func (f *versionFixture) checkAsset(id, status string) {
	f.q.t.Helper()
	var s string
	e := f.q.d.Core.ReadDB().QueryRow("SELECT status FROM media_asset WHERE id=?", id).Scan(&s)
	if e != nil || s != status {
		f.q.t.Fatalf("%s want %s got %s, %v", id, status, s, e)
	}
}

func TestVersionRestoreRealHTTPAndReverse(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("grant unexpectedly queried remote")
	}
	list := f.req("GET", "recycle-entries", "", 200)
	if !strings.Contains(list.Body.String(), `"canPreview":true`) {
		t.Fatal(list.Body.String())
	}
	v := f.plan("old", "cur", 1, 2)
	qBytes(t, f.path, f.curBytes)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("preview queried remotely")
	}
	f.req("POST", "recycle-entries/old/version-restore", strings.Replace(confirmBody(v), `"confirm":true`, `"confirm":false`, 1), 409)
	res := f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	if !strings.Contains(res.Body.String(), `"state":"restored"`) || !strings.Contains(res.Body.String(), `"protectedBackup":true`) {
		t.Fatal(res.Body.String())
	}
	qBytes(t, f.path, f.oldBytes)
	qBytes(t, filepath.Join(f.root, strm.HeldDirectory, "restore-"+v.ID), f.curBytes)
	f.checkAsset("old", "active")
	f.checkAsset("cur", "replaced")
	if strings.Join(f.snapshot.queried, ",") != "123,124" {
		t.Fatal(f.snapshot.queried)
	}
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	f.req("GET", "recycle-entries/old/version-operations/"+v.ID, "", 200)
	if len(f.snapshot.queried) != 2 {
		t.Fatal("replay queried remote")
	}
	var same, other, n, auto int
	e := f.q.d.Core.ReadDB().QueryRow(`SELECT (SELECT json_extract(value_json,'$.enabled') FROM app_config WHERE key='same'),
 (SELECT json_extract(value_json,'$.enabled') FROM app_config WHERE key='other'),(SELECT count(*) FROM asset_delivery_receipt),(SELECT auto_upgrade FROM subscription WHERE id='s')`).Scan(&same, &other, &n, &auto)
	if e != nil || same != 0 || other != 1 || n != 2 || auto != 0 {
		t.Fatal(same, other, n, auto, e)
	}
	f.q.rescan()
	f.grant("old", 1)
	reverse := f.plan("cur", "old", 2, 2)
	f.req("POST", "recycle-entries/cur/version-restore", confirmBody(reverse), 200)
	qBytes(t, f.path, f.curBytes)
	qBytes(t, filepath.Join(f.root, strm.HeldDirectory, "restore-"+reverse.ID), f.oldBytes)
	f.checkAsset("cur", "active")
	f.checkAsset("old", "replaced")
	// A -> B -> A -> B: grants belong to the active version at the
	// confirmation boundary and each switch revokes its old grant in audit.
	f.q.rescan()
	f.grant("cur", 3)
	third := f.plan("old", "cur", 2, 4)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(third), 200)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(third), 200)
	qBytes(t, f.path, f.oldBytes)
	qBytes(t, filepath.Join(f.root, strm.HeldDirectory, "restore-"+third.ID), f.curBytes)
	f.checkAsset("old", "active")
	f.checkAsset("cur", "replaced")
	var deliveries, restores, grants, revoked int
	if e := f.q.d.Core.ReadDB().QueryRow(`SELECT (SELECT count(*) FROM asset_delivery_receipt),(SELECT count(*) FROM asset_restore_receipt),
         (SELECT count(*) FROM asset_authority_event WHERE verb='grant'),(SELECT count(*) FROM asset_authority_event WHERE verb='revoke' AND actor LIKE 'version_restore:%')`).Scan(&deliveries, &restores, &grants, &revoked); e != nil || deliveries != 2 || restores != 3 || grants != 3 || revoked != 3 {
		t.Fatal("missing preserved history or grant lifecycle", deliveries, restores, grants, revoked, e)
	}
}

func TestVersionRestoreRiskAndRevokeProtect(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	f.snapshot.fail = pan115.ErrRiskControl
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 409)
	if strings.Join(f.snapshot.queried, ",") != "123" {
		t.Fatal("risk attempted more than one exact file")
	}
	qBytes(t, f.path, f.curBytes)
	f.checkAsset("cur", "active")
	f.snapshot.fail = nil
	// Replay of the failed operation is terminal and cannot make even a read.
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	v = f.plan("old", "cur", 1, 2)
	f.req("POST", "upgrade-assets/cur/revoke", `{"versionId":"cur","version":2,"scope":"restore_only","operationId":"revoke-before","confirm":true}`, 200)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 409)
	if len(f.snapshot.queried) != 1 {
		t.Fatal("revoked grant queried remote")
	}
	qBytes(t, f.path, f.curBytes)
}

func TestVersionRestoreInterruptedAfterExchangeReconcile(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	fs, e := f.s.versionOpen(context.Background(), v.Manifest)
	if e != nil {
		t.Fatal(e)
	}
	obs, e := f.s.versionObserve(context.Background(), v.Manifest)
	if e != nil {
		t.Fatal(e)
	}
	raw, _ := json.Marshal(obs)
	f.write("UPDATE asset_restore_operation SET state='executing',observation_json=? WHERE id=?", string(raw), v.ID)
	stamp, e := fs.StageVersion(v.ID, v.Manifest.CurrentStamp, []byte(f.oldBytes))
	if e != nil {
		t.Fatal(e)
	}
	sr, _ := json.Marshal(stamp)
	f.write("UPDATE asset_restore_operation SET stage_json=? WHERE id=?", string(sr), v.ID)
	if e = fs.ExchangeVersion(v.ID, v.Manifest.CurrentStamp, stamp); e != nil {
		t.Fatal(e)
	}
	fs.Close() // simulated abrupt interruption before catalog commit
	f.checkAsset("cur", "active")
	qBytes(t, f.path, f.oldBytes)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 202) // replay cannot re-exchange
	if len(f.snapshot.queried) != 2 {
		t.Fatal("replay queried remotely")
	}
	r := f.req("POST", "recycle-entries/old/version-operations/"+v.ID+"/reconcile", confirmBody(v), 200)
	if !strings.Contains(r.Body.String(), `"state":"restored"`) {
		t.Fatal(r.Body.String())
	}
	f.checkAsset("old", "active")
	qBytes(t, f.path, f.oldBytes)
	qBytes(t, filepath.Join(f.root, strm.HeldDirectory, "restore-"+v.ID), f.curBytes)
}

func TestVersionRestoreRejectsChangedEntryBeforeNetwork(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	// Replacement with identical bytes but a different inode isn't authorized.
	other := f.path + ".other"
	if e := os.WriteFile(other, []byte(f.curBytes), 0600); e != nil {
		t.Fatal(e)
	}
	if e := os.Rename(f.path, f.path+".prior"); e != nil {
		t.Fatal(e)
	}
	if e := os.Rename(other, f.path); e != nil {
		t.Fatal(e)
	}
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 409)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("changed target reached remote")
	}
	qBytes(t, f.path, f.curBytes)
	qBytes(t, f.path+".prior", f.curBytes)
	f.checkAsset("cur", "active")
}

func TestVersionRestoreRootChangeAndCancelledPreview(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	f.req("POST", "recycle-entries/old/version-operations/"+v.ID+"/cancel", confirmBody(v), 200)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("cancelled plan queried")
	}
	v = f.plan("old", "cur", 1, 2)
	if e := os.Rename(f.root, f.root+".detached"); e != nil {
		t.Fatal(e)
	}
	if e := os.MkdirAll(filepath.Dir(f.path), 0700); e != nil {
		t.Fatal(e)
	}
	if e := os.WriteFile(f.path, []byte("https://fixture.invalid/other\n"), 0600); e != nil {
		t.Fatal(e)
	}
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 409)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("changed root queried")
	}
	qBytes(t, f.path, "https://fixture.invalid/other\n")
	rel, _ := filepath.Rel(f.root, f.path)
	qBytes(t, filepath.Join(f.root+".detached", rel), f.curBytes)
}

func TestVersionRestoreWrongCloudFileAndPendingGuard(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	original := f.snapshot.files["123"]
	changed := original
	changed.RemoteID = "wrong"
	f.snapshot.files["123"] = changed
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 409)
	if strings.Join(f.snapshot.queried, ",") != "123" {
		t.Fatal("mismatched remote continued", f.snapshot.queried)
	}
	qBytes(t, f.path, f.curBytes)
	f.snapshot.files["123"] = original
	v = f.plan("old", "cur", 1, 2)
	f.write("UPDATE asset_restore_operation SET state='executing' WHERE id=?", v.ID)
	f.req("PATCH", "settings", `{"changes":{"tempDir":"/another"},"expectedRevision":1}`, 409)
	f.req("PATCH", "upgrade-rules/same", `{"version":1,"enabled":false}`, 409)
	f.req("DELETE", "upgrade-rules/same", `{"version":1}`, 409)
	var unchanged string
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT json_extract(value_json,'$.enabled') FROM app_config WHERE section='upgrade_rules' AND key='same'").Scan(&unchanged); e != nil || unchanged != "1" {
		t.Fatal("rule modified during pending restore", unchanged, e)
	}
	health := f.req("GET", "assets/roots/root_default", "", 200)
	if !strings.Contains(health.Body.String(), `"isFresh":false`) {
		t.Fatal("pending restore advertised inventory fresh", health.Body.String())
	}
	f.req("POST", "upgrade-assets/cur/revoke", `{"versionId":"cur","version":2,"scope":"restore_only","operationId":"pending-revoke","confirm":true}`, 409)
	list := f.req("GET", "recycle-entries", "", 200)
	if !strings.Contains(list.Body.String(), `"pendingVersionOperation":"`+v.ID+`"`) {
		t.Fatal(list.Body.String())
	}
	f.req("POST", "recycle-entries/old/version-operations/"+v.ID+"/reconcile", confirmBody(v), 200)
	// No file exchange and no new metadata read in reconciliation of an
	// admitted but not started operation.
	if len(f.snapshot.queried) != 1 {
		t.Fatal("unnecessary remote observation")
	}
	qBytes(t, f.path, f.curBytes)
}

func TestVersionRestoreUnjournaledStageDoesNotFreezeRoot(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	f.write("UPDATE asset_restore_operation SET state='executing' WHERE id=?", v.ID)
	held := filepath.Join(f.root, strm.HeldDirectory)
	if e := os.Mkdir(held, 0700); e != nil {
		t.Fatal(e)
	}
	partial := filepath.Join(held, "restore-"+v.ID)
	if e := os.WriteFile(partial, []byte("partial stage"), 0600); e != nil {
		t.Fatal(e)
	}
	res := f.req("POST", "recycle-entries/old/version-operations/"+v.ID+"/reconcile", confirmBody(v), 200)
	if !strings.Contains(res.Body.String(), `"state":"not_executed"`) {
		t.Fatal(res.Body.String())
	}
	qBytes(t, f.path, f.curBytes)
	qBytes(t, partial, "partial stage")
	if len(f.snapshot.queried) != 0 {
		t.Fatal("unchanged local original queried provider")
	}
}

func TestVersionRestoreConcurrentExactReplay(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	var wg sync.WaitGroup
	statuses := make(chan int, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r := configReq(f.s, "POST", "/api/v1/recycle-entries/old/version-restore", confirmBody(v), f.q.c, f.q.csrf)
			statuses <- r.Code
		}()
	}
	wg.Wait()
	close(statuses)
	success := 0
	for code := range statuses {
		if code == 200 {
			success++
		}
		if code != 200 && code != 202 && code != 409 {
			t.Fatal("bad replay status", code)
		}
	}
	if success < 1 {
		t.Fatal("no successful confirmed switch")
	}
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	if strings.Join(f.snapshot.queried, ",") != "123,124" {
		t.Fatal("duplicate remote verification", f.snapshot.queried)
	}
	var n, a int
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM asset_restore_receipt),(SELECT count(*) FROM asset_authority_event WHERE actor LIKE 'version_restore:%')").Scan(&n, &a); e != nil || n != 1 || a != 1 {
		t.Fatal(n, a, e)
	}
	qBytes(t, f.path, f.oldBytes)
}

func TestVersionRestoreAndGrantReceiptsSurviveAdminRotation(t *testing.T) {
	f := versionFixtureNew(t)
	f.grant("cur", 1)
	preview := f.plan("old", "cur", 1, 2)
	pending := f.plan("old", "cur", 1, 2)
	// Admitted but untouched operation. New owner session must not reuse a
	// preview or reconciliation ticket issued before credentials rotated.
	f.write("UPDATE asset_restore_operation SET state='executing' WHERE id=?", pending.ID)
	f.req("POST", "auth/account", `{"username":"renamed-admin","currentPassword":"automedia","newPassword":"synthetic-only-pass-123"}`, 200)
	login := configReq(f.s, "POST", "/api/v1/auth/login", `{"username":"renamed-admin","password":"synthetic-only-pass-123"}`, nil, "")
	var auth struct{ CSRFToken string }
	if login.Code != 200 || json.Unmarshal(login.Body.Bytes(), &auth) != nil || len(login.Result().Cookies()) != 1 {
		t.Fatal("renamed login", login.Code)
	}
	f.q.c, f.q.csrf = login.Result().Cookies()[0], auth.CSRFToken
	f.req("GET", "upgrade-assets/cur/binding-operations/grant-cur-1", "", 200)
	f.req("GET", "recycle-entries/old/version-operations/"+pending.ID, "", 202)
	f.req("POST", "recycle-entries/old/version-operations/"+pending.ID+"/reconcile", confirmBody(pending), 409)
	issue := func(v versionOperation, verb string) string {
		r := f.req("POST", "recycle-entries/old/version-operations/"+v.ID+"/action-preview", fmt.Sprintf(`{"digest":%q,"action":%q}`, v.Digest, verb), 200)
		var tkt struct{ Ticket string }
		if json.Unmarshal(r.Body.Bytes(), &tkt) != nil || tkt.Ticket == "" {
			t.Fatal(r.Body.String())
		}
		return tkt.Ticket
	}
	ticket := issue(pending, "reconcile")
	f.req("POST", "recycle-entries/old/version-operations/"+pending.ID+"/reconcile", fmt.Sprintf(`{"digest":%q,"ticket":%q,"confirm":true}`, pending.Digest, ticket), 200)
	f.req("POST", "recycle-entries/old/version-restore", confirmBody(preview), 409) // old session's preview inadmissible
	f.req("POST", "recycle-entries/old/version-operations/"+preview.ID+"/cancel", confirmBody(preview), 409)
	ticket = issue(preview, "cancel")
	f.req("POST", "recycle-entries/old/version-operations/"+preview.ID+"/cancel", fmt.Sprintf(`{"digest":%q,"ticket":%q,"confirm":false}`, preview.Digest, ticket), 200)
	f.req("POST", "upgrade-assets/cur/revoke", `{"versionId":"cur","version":2,"scope":"restore_only","operationId":"renamed-revoke","confirm":true}`, 200)
	f.req("GET", "upgrade-assets/cur/binding-operations/renamed-revoke", "", 200)
	var count int
	e := f.q.d.Core.ReadDB().QueryRow(`SELECT count(*) FROM asset_authority_event WHERE owner_id='console/singleton/1' AND actor IN('automedia','renamed-admin')`).Scan(&count)
	if e != nil || count != 2 {
		t.Fatal("historical actor not preserved", count, e)
	}
	if len(f.snapshot.queried) != 0 {
		t.Fatal("new admin reissued old metadata query")
	}
}

func TestRestoreRuleExactAliasExclusionsAndWholeShow(t *testing.T) {
	f := versionFixtureNew(t)
	f.write(`INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,mapped_season,state,revision,created_at,updated_at)
 VALUES('alias','w','tmdb_alias','99',1,'active',1,'x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,state,updated_at)
 VALUES('redir','alias','tmdb_alias','99',2,12,'e','active','x');
 INSERT INTO app_config VALUES('upgrade_rules','alias-off','{"id":"alias-off","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":99,"season":2,"excludeEpisodes":["S02E12"]}}','x');
 INSERT INTO app_config VALUES('upgrade_rules','alias-on','{"id":"alias-on","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":99,"season":2,"excludeEpisodes":["S02E13"]}}','x');
 INSERT INTO app_config VALUES('upgrade_rules','alias-outside','{"id":"alias-outside","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":99,"season":1}}','x');
 INSERT INTO app_config VALUES('upgrade_rules','whole','{"id":"whole","version":1,"enabled":1,"policy":{"kind":"tv","tmdbId":42,"season":null}}','x')`)
	f.grant("cur", 1)
	v := f.plan("old", "cur", 1, 2)
	r := f.req("POST", "recycle-entries/old/version-restore", confirmBody(v), 200)
	for k, want := range map[string]int{"alias-off": 1, "alias-on": 0, "alias-outside": 1, "whole": 0, "same": 0, "other": 1} {
		var got int
		if e := f.q.d.Core.ReadDB().QueryRow("SELECT json_extract(value_json,'$.enabled') FROM app_config WHERE section='upgrade_rules' AND key=?", k).Scan(&got); e != nil || got != want {
			t.Fatal(k, got, want, e, r.Body.String())
		}
	}
}
