package api

import (
	"automedia/internal/adapter/strm"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const strmPayload = "https://example.invalid/media/fixture\n"

type qFixture struct {
	*Server
	t                      *testing.T
	d                      *db.DualStore
	c                      *http.Cookie
	csrf, root, path, scan string
}

func qFixtureNew(t *testing.T) *qFixture {
	t.Helper()
	r, e := filepath.EvalSymlinks(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	if os.Geteuid() == 0 {
		t.Skip("exclusive quarantine deliberately rejects uid 0; test as the dedicated non-root service user")
	}
	if e = os.Chmod(r, 0700); e != nil {
		t.Fatal(e)
	}
	id, e := dirIdentity(r)
	if e != nil {
		t.Fatal(e)
	}
	t.Setenv(strm.ExclusiveRootEnv, fmt.Sprintf("v1:%d:%s:%s", os.Geteuid(), id, r))
	s, d, c, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(r)+`}`)
	s.orch = orchestrator.New(d, nil, nil, nil, orchestrator.Config{})
	q := &qFixture{s, t, d, c, csrf, r, filepath.Join(r, "unregistered.strm"), ""}
	if e = os.WriteFile(q.path, []byte(strmPayload), 0600); e != nil {
		t.Fatal(e)
	}
	q.rescan()
	return q
}
func (q *qFixture) rescan() {
	x, _, e := q.runAssetRootScan(q.t.Context(), persistedAssetRoot{ID: "root_default", Path: q.root, BindingVersion: 1})
	if e != nil {
		q.t.Fatal(e)
	}
	q.scan = x.ID
}
func (q *qFixture) call(path string, v any) *httptest.ResponseRecorder {
	b, _ := json.Marshal(v)
	return configReq(q.Server, "POST", qp+path, string(b), q.c, q.csrf)
}
func (q *qFixture) preview() *httptest.ResponseRecorder {
	return q.call("/preview", map[string]any{"rootId": "root_default", "scanId": q.scan, "itemId": digestConfig(q.scan + "\x00" + q.path)})
}
func (q *qFixture) plan() qRecord {
	q.t.Helper()
	r := q.preview()
	var x qRecord
	if r.Code != 200 || json.Unmarshal(r.Body.Bytes(), &x) != nil || x.State != "preview" {
		q.t.Fatal(r.Code, r.Body.String())
	}
	return x
}
func (q *qFixture) confirm(x qRecord) *httptest.ResponseRecorder {
	return q.call("/"+x.ID+"/confirm", map[string]any{"digest": x.Digest, "confirm": true})
}
func (q *qFixture) ticket(x qRecord) string {
	q.t.Helper()
	r := q.call("/"+x.ID+"/restore-preview", map[string]string{"digest": x.Digest})
	var t struct{ Ticket string }
	if r.Code != 200 || json.Unmarshal(r.Body.Bytes(), &t) != nil || t.Ticket == "" {
		q.t.Fatal(r.Code, r.Body.String())
	}
	return t.Ticket
}
func assertState(t *testing.T, r *httptest.ResponseRecorder, want string) {
	t.Helper()
	var x qRecord
	if r.Code != 200 || json.Unmarshal(r.Body.Bytes(), &x) != nil || x.State != want {
		t.Fatalf("want %s, got %d: %s", want, r.Code, r.Body.String())
	}
}
func qBytes(t *testing.T, p, want string) {
	t.Helper()
	b, e := os.ReadFile(p)
	if e != nil || string(b) != want {
		t.Fatalf("bytes changed: %s %v", p, e)
	}
}
func TestOrphanQuarantineHTTP(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	if r := configReq(q.Server, "POST", qp+"/"+x.ID+"/confirm", `{"confirm":true}`, q.c, "wrong"); r.Code != 403 {
		t.Fatal(r.Code)
	}
	if r := q.call("/"+x.ID+"/confirm", map[string]any{"confirm": false, "digest": x.Digest}); r.Code != 409 {
		t.Fatal(r.Code)
	}
	p, e := strm.OpenPinnedRoot(q.root)
	if e != nil {
		t.Fatal(e)
	}
	if r := q.confirm(x); r.Code != 409 {
		t.Fatal("delivery lock ignored", r.Code)
	}
	p.Close()
	qBytes(t, q.path, strmPayload)
	assertState(t, q.confirm(x), "held")
	assertState(t, q.confirm(x), "held")
	if _, e = os.Lstat(q.path); !os.IsNotExist(e) {
		t.Fatal("source still present", e)
	}
	dst := filepath.Join(q.root, strm.HeldDirectory, x.ID)
	qBytes(t, dst, strmPayload)
	// A new scan must never pick up the quarantine store as inventory.
	q.rescan()
	var files int
	if e = q.d.Core.ReadDB().QueryRow("SELECT count(*) FROM inventory_file").Scan(&files); e != nil || files != 0 {
		t.Fatal(e, files)
	}
	token := q.ticket(x)
	if e = os.WriteFile(q.path, []byte("different"), 0600); e != nil {
		t.Fatal(e)
	}
	restore := func() *httptest.ResponseRecorder {
		return q.call("/"+x.ID+"/restore", map[string]any{"confirm": true, "digest": x.Digest, "ticket": token})
	}
	if r := restore(); r.Code != 409 {
		t.Fatal(r.Code, r.Body.String())
	}
	qBytes(t, q.path, "different")
	qBytes(t, dst, strmPayload)
	if e = os.Rename(q.path, filepath.Join(q.root, "preserved")); e != nil {
		t.Fatal(e)
	}
	token = q.ticket(x)
	assertState(t, restore(), "restored")
	assertState(t, restore(), "restored")
	assertState(t, q.confirm(x), "restored")
	qBytes(t, q.path, strmPayload)
	if _, e = os.Lstat(dst); !os.IsNotExist(e) {
		t.Fatal(e)
	}
	var events int
	if e = q.d.Core.ReadDB().QueryRow("SELECT count(*) FROM strm_quarantine_event WHERE op=?", x.ID).Scan(&events); e != nil || events != 4 {
		t.Fatal(e, events)
	}
}
func TestOrphanQuarantineRejectsChangedIdentity(t *testing.T) {
	for _, kind := range []string{"replaced", "hardlink", "symlink", "nonfile", "relocated_root", "shared", "expired", "future_scan", "noattestation", "active", "historic", "historical_receipt", "modified", "lostconfiguredroot", "shared_owner_permissions"} {
		t.Run(kind, func(t *testing.T) {
			q := qFixtureNew(t)
			x := q.plan()
			held := filepath.Join(q.root, strm.HeldDirectory, x.ID)
			switch kind {
			case "replaced", "symlink", "nonfile":
				if e := os.Rename(q.path, q.path+".keep"); e != nil {
					t.Fatal(e)
				}
				if kind == "replaced" {
					st, _ := os.Stat(q.path + ".keep")
					os.WriteFile(q.path, []byte(strmPayload), 0600)
					os.Chtimes(q.path, st.ModTime(), st.ModTime())
				} else if kind == "symlink" {
					os.Symlink(q.path+".keep", q.path)
				} else {
					os.Mkdir(q.path, 0700)
				}
			case "hardlink":
				if e := os.Link(q.path, q.path+".link"); e != nil {
					t.Fatal(e)
				}
			case "modified":
				if e := os.WriteFile(q.path, []byte(strings.Replace(strmPayload, "fixture", "changed", 1)), 0600); e != nil {
					t.Fatal(e)
				}
			case "relocated_root":
				if e := os.Rename(q.root, q.root+".keep"); e != nil {
					t.Fatal(e)
				}
				os.Mkdir(q.root, 0700)
				os.WriteFile(q.path, []byte(strmPayload), 0600)
				t.Cleanup(func() { os.RemoveAll(q.root + ".keep") })
			case "shared":
				os.Chmod(q.root, 0755)
			case "shared_owner_permissions":
				os.Chmod(q.path, 0666)
			case "noattestation":
				t.Setenv(strm.ExclusiveRootEnv, "")
			case "future_scan":
				checkLocalSQL(t, q.d.Core, `UPDATE inventory_scan SET completed_at='9999-01-01T00:00:00Z'`)
			case "expired":
				checkLocalSQL(t, q.d.Core, "UPDATE strm_quarantine SET expiry=1")
			case "historic":
				checkLocalSQL(t, q.d.Core, `INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('original',1,36,'alias','x','test')`)
			case "active":
				checkLocalSQL(t, q.d.Runtime, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,lane,stage,status,created_at,updated_at) VALUES('active','w','e','manual_import','express','deliver','running','now','now')`)
			case "historical_receipt":
				checkLocalSQL(t, q.d.Core, fmt.Sprintf(`insert into asset_delivery_receipt values('deleted','w','e','o','tr','pan115','orig','f','remote','%s','%s','now')`, q.path, strings.Repeat("a", 64)))
			case "lostconfiguredroot":
				if e := q.saveAssetRoot(t.Context(), persistedAssetRoot{ID: "different", Path: q.root, BindingVersion: 2}); e != nil {
					t.Fatal(e)
				}
			}
			if r := q.confirm(x); r.Code == 200 {
				t.Fatal("should reject", r.Body.String())
			}
			if _, e := os.Lstat(held); !os.IsNotExist(e) {
				t.Fatal("changed quarantine", e)
			}
			if _, e := os.Lstat(q.path); e != nil {
				t.Fatal("lost source", e)
			}
		})
	}
}
func TestOrphanQuarantineRecoveryAndConcurrency(t *testing.T) {
	for _, after := range []bool{false, true} {
		t.Run(fmt.Sprint(after), func(t *testing.T) {
			q := qFixtureNew(t)
			x := q.plan()
			checkLocalSQL(t, q.d.Core, "UPDATE strm_quarantine SET state='moving' WHERE id='"+x.ID+"'")
			if after {
				f, e := strm.OpenQuarantine(q.root, filepath.Base(q.path))
				if e != nil {
					t.Fatal(e)
				}
				st, e := f.Source()
				if e != nil {
					t.Fatal(e)
				}
				if e = f.Move(x.ID, st, false); e != nil {
					t.Fatal(e)
				}
				f.Close()
			}
			// A different server instance reopens the same on-disk core and runtime
			// databases; no process-memory authority survives a restart.
			var dbpath, name string
			var seq int
			if e := q.d.Core.ReadDB().QueryRow("PRAGMA database_list").Scan(&seq, &name, &dbpath); e != nil {
				t.Fatal(e)
			}
			d2, e := db.OpenDualStore(t.Context(), filepath.Dir(dbpath))
			if e != nil {
				t.Fatal(e)
			}
			defer d2.Close(context.Background())
			s := NewServer(q.lifecycle, NewSSEHub(), q.panCoord, "", "restart")
			attachTestConfig(t, s, d2)
			s.AttachStore(d2)
			s.orch = orchestrator.New(d2, nil, nil, nil, orchestrator.Config{})
			q.Server = s
			q.c, q.csrf = loginForConfig(t, s)
			want := "rejected"
			if after {
				want = "held"
			}
			assertState(t, q.call("/"+x.ID+"/reconcile", map[string]string{"digest": x.Digest}), want)
		})
	}
	q := qFixtureNew(t)
	a, b := q.plan(), q.plan()
	ch := make(chan *httptest.ResponseRecorder, 2)
	go func() { ch <- q.confirm(a) }()
	go func() { ch <- q.confirm(b) }()
	successes := 0
	for range 2 {
		r := <-ch
		if r.Code == 200 {
			assertState(t, r, "held")
			successes++
		}
	}
	if successes != 1 {
		t.Fatal(successes)
	}
}
func TestQuarantinePreviewsWithoutFileWrites(t *testing.T) {
	q := qFixtureNew(t)
	// Preserve timestamp and bytes but replace the scanned inode BEFORE preview.
	st, _ := os.Stat(q.path)
	os.Rename(q.path, q.path+".keep")
	os.WriteFile(q.path, []byte(strmPayload), 0600)
	os.Chtimes(q.path, time.Now(), st.ModTime())
	if r := q.preview(); r.Code != 409 {
		t.Fatal(r.Code, r.Body.String())
	}
	if _, e := os.Stat(filepath.Join(q.root, strm.HeldDirectory)); !os.IsNotExist(e) {
		t.Fatal("preview wrote filesystem")
	}
}

func TestQuarantineUnrelatedHistoryOnlyWithCanonicalTwin(t *testing.T) {
	q := qFixtureNew(t)
	canonical := filepath.Join(q.root, "canonical.strm")
	if err := os.WriteFile(canonical, []byte(strmPayload), 0600); err != nil {
		t.Fatal(err)
	}
	checkLocalSQL(t, q.d.Core, fmt.Sprintf(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:72','tv',72,'fixture','now');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','tv:72',1,3);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at,provider_meta_json) VALUES('a','tv:72','e','f','/v','%s','active','now','now','{"delivery_account_binding":"u","transfer_id":"t","order_id":"o"}');
 INSERT INTO asset_delivery_receipt VALUES('a','tv:72','e','o','t','pan115','u','f','/v','%s','%s','now');
 INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('different',1,36,'alias','x','test');`, canonical, canonical, digestConfig(strmPayload)))
	q.rescan()
	x := q.plan()
	assertState(t, q.confirm(x), "held")
	qBytes(t, canonical, strmPayload)
	checkLocalSQL(t, q.d.Core, `INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('tv:72',1,3,'alias','y','test')`)
	if r := q.call("/"+x.ID+"/restore-preview", map[string]string{"digest": x.Digest}); r.Code != 409 {
		t.Fatal(r.Code, r.Body.String())
	}
}
func TestQuarantineWorkerProcessLock(t *testing.T) {
	if os.Getenv("AM_QUARANTINE_HELPER") == "1" {
		rp := os.Getenv("AM_QUARANTINE_ROOT_FIXTURE")
		p, e := strm.OpenPinnedRoot(rp)
		if e != nil {
			t.Fatal(e)
		}
		defer p.Close()
		fmt.Println("LOCKED")
		fmt.Scanln()
		return
	}
	q := qFixtureNew(t)
	x := q.plan()
	cmd := exec.Command(os.Args[0], "-test.run=^TestQuarantineWorkerProcessLock$")
	cmd.Env = append(os.Environ(), "AM_QUARANTINE_HELPER=1", "AM_QUARANTINE_ROOT_FIXTURE="+q.root)
	in, _ := cmd.StdinPipe()
	out, _ := cmd.StdoutPipe()
	if e := cmd.Start(); e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { in.Close(); _ = cmd.Wait() })
	line, e := bufio.NewReader(out).ReadString('\n')
	if e != nil || strings.TrimSpace(line) != "LOCKED" {
		t.Fatal(line, e)
	}
	if r := q.confirm(x); r.Code != 409 {
		t.Fatal("concurrent delivery process", r.Code)
	}
	qBytes(t, q.path, strmPayload)
	in.Close()
	if e = cmd.Wait(); e != nil {
		t.Fatal(e)
	}
	assertState(t, q.confirm(x), "held")
}
func TestQuarantineProcessRestoreIntentAfterRestart(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	assertState(t, q.confirm(x), "held")
	checkLocalSQL(t, q.d.Core, `UPDATE strm_quarantine SET action='restore',state='restoring'`)
	f, e := strm.OpenQuarantine(q.root, filepath.Base(q.path))
	if e != nil {
		t.Fatal(e)
	}
	var raw string
	if e = q.d.Core.ReadDB().QueryRow("SELECT manifest FROM strm_quarantine WHERE id=?", x.ID).Scan(&raw); e != nil {
		t.Fatal(e)
	}
	var m qManifest
	json.Unmarshal([]byte(raw), &m)
	if e = f.Move(x.ID, m.Stamp, true); e != nil {
		t.Fatal(e)
	}
	f.Close()
	assertState(t, q.call("/"+x.ID+"/reconcile", map[string]string{"digest": x.Digest}), "restored")
	qBytes(t, q.path, strmPayload)
}

func TestQuarantineRejectsNestedParentSubstitution(t *testing.T) {
	q := qFixtureNew(t)
	a := filepath.Join(q.root, "a")
	b := filepath.Join(a, "b")
	if e := os.MkdirAll(b, 0700); e != nil {
		t.Fatal(e)
	}
	newer := filepath.Join(b, "entry.strm")
	if e := os.Rename(q.path, newer); e != nil {
		t.Fatal(e)
	}
	q.path = newer
	q.rescan()
	x := q.plan()
	// Only an intermediate directory inode is replaced; same immediate parent,
	// same file and same bytes are placed back under the original names.
	old := filepath.Join(q.root, "old")
	if e := os.Rename(a, old); e != nil {
		t.Fatal(e)
	}
	if e := os.Mkdir(a, 0700); e != nil {
		t.Fatal(e)
	}
	if e := os.Rename(filepath.Join(old, "b"), b); e != nil {
		t.Fatal(e)
	}
	if r := q.confirm(x); r.Code != 409 {
		t.Fatal(r.Code, r.Body.String())
	}
	qBytes(t, q.path, strmPayload)
}

func TestQuarantineRejectsExternallyWritableAncestor(t *testing.T) {
	q := qFixtureNew(t)
	e := os.Mkdir(filepath.Join(q.root, "parent"), 0700)
	if e != nil {
		t.Fatal(e)
	}
	inner := filepath.Join(q.root, "parent", "media")
	if e = os.Mkdir(inner, 0700); e != nil {
		t.Fatal(e)
	}
	id, e := dirIdentity(inner)
	if e != nil {
		t.Fatal(e)
	}
	t.Setenv(strm.ExclusiveRootEnv, fmt.Sprintf("v1:%d:%s:%s", os.Geteuid(), id, inner))
	if f, e := strm.RootLease(inner, true); e != nil {
		t.Fatal(e)
	} else {
		f.Close()
	}
	if e = os.Chmod(filepath.Dir(inner), 0777); e != nil {
		t.Fatal(e)
	}
	if f, e := strm.RootLease(inner, true); e == nil {
		f.Close()
		t.Fatal("granted through externally mutable parent")
	}
}

func TestQuarantineHoldBetweenReservationAndRestore(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	assertState(t, q.confirm(x), "held")
	ticket := q.ticket(x)
	// A newly preserved identity fact appears exactly after the restore intent.
	checkLocalSQL(t, q.d.Core, `CREATE TRIGGER synthetic_hold_on_restore AFTER UPDATE OF state ON strm_quarantine WHEN NEW.state='restoring' BEGIN
 INSERT INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind) VALUES('new',1,36,'alias','x','test');END;`)
	r := q.call("/"+x.ID+"/restore", map[string]any{"confirm": true, "digest": x.Digest, "ticket": ticket})
	if r.Code != 409 {
		t.Fatal("declined restore acknowledged", r.Code, r.Body.String())
	}
	if _, e := os.Stat(q.path); !os.IsNotExist(e) {
		t.Fatal(e)
	}
	qBytes(t, filepath.Join(q.root, strm.HeldDirectory, x.ID), strmPayload)
}

func TestOrphanQuarantineBlockedByInterruptedDifferentFileOrActiveRestore(t *testing.T) {
	for _, state := range []string{"moving", "restoring", "review", "job"} {
		t.Run(state, func(t *testing.T) {
			q := qFixtureNew(t)
			x := q.plan()
			if state == "job" {
				checkLocalSQL(t, q.d.Runtime, `INSERT INTO job_run(id,job_kind,status,created_at,updated_at) VALUES('r','asset_restore','running','x','x')`)
			} else {
				checkLocalSQL(t, q.d.Core, fmt.Sprintf(`INSERT INTO strm_quarantine(id,actor,principal,root,path,manifest,digest,state,expiry,updated) SELECT 'other',actor,principal,root,path||'.other',manifest,digest,'%s',expiry,updated FROM strm_quarantine WHERE id='%s'`, state, x.ID))
			}
			if resp := q.confirm(x); resp.Code != 409 {
				t.Fatalf("moved another file while %s: %d %s", state, resp.Code, resp.Body.String())
			}
			qBytes(t, q.path, strmPayload)
			if _, e := os.Lstat(filepath.Join(q.root, strm.HeldDirectory, x.ID)); !os.IsNotExist(e) {
				t.Fatalf("unexpected held file or error %v", e)
			}
		})
	}
}
