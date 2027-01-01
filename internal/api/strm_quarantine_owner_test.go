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
	"testing"

	"automedia/internal/adapter/strm"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func qRotate(t *testing.T, q *qFixture, old, new string) {
	t.Helper()
	const pass = "fixture-rotated-password"
	upd := configReq(q.Server, "POST", "/api/v1/auth/account", fmt.Sprintf(`{"username":%q,"currentPassword":%q,"newPassword":%q}`, new, old, pass), q.c, q.csrf)
	if upd.Code != 200 {
		t.Fatal(upd.Code, upd.Body.String())
	}
	login := configReq(q.Server, "POST", "/api/v1/auth/login", fmt.Sprintf(`{"username":%q,"password":%q}`, new, pass), nil, "")
	var auth struct{ CSRFToken string }
	if login.Code != 200 || json.Unmarshal(login.Body.Bytes(), &auth) != nil || len(login.Result().Cookies()) != 1 {
		t.Fatal("rotated login failed", login.Code)
	}
	q.c, q.csrf = login.Result().Cookies()[0], auth.CSRFToken
}
func TestQuarantineOwnerSurvivesCredentialRotation(t *testing.T) {
	q := qFixtureNew(t)
	heldPath := q.path
	x := q.plan()
	assertState(t, q.confirm(x), "held")
	oldTicket := q.ticket(x)
	oldCookie, oldCSRF := q.c, q.csrf
	q.path = filepath.Join(q.root, "unconfirmed.strm")
	if e := os.WriteFile(q.path, []byte(strmPayload), 0600); e != nil {
		t.Fatal(e)
	}
	q.rescan()
	stale := q.plan()

	// Capture an already authenticated pre-rotation context to exercise the
	// core transaction guard, not just the initial HTTP cookie validation.
	request := httptest.NewRequest("GET", "/", nil)
	request.AddCookie(oldCookie)
	session, ok, e := q.v6.authenticate(request)
	if !ok || e != nil {
		t.Fatal(e)
	}
	staleCtx := context.WithValue(t.Context(), consoleContextKey{}, session)
	if !consoleOwnerCurrent(staleCtx, q.d.Core.ReadDB()) {
		t.Fatal("fixture owner unavailable")
	}

	qRotate(t, q, "automedia", "renamed-admin")
	if consoleOwnerCurrent(staleCtx, q.d.Core.ReadDB()) {
		t.Fatal("admission permitted with rotated credential generation")
	}
	if r := configReq(q.Server, "GET", qp, "", oldCookie, oldCSRF); r.Code != 401 {
		t.Fatal("rotated cookie", r.Code)
	}
	if r := configReq(q.Server, "GET", qp, "", nil, ""); r.Code != 401 {
		t.Fatal("unauthenticated listing", r.Code)
	}
	playerBearer := httptest.NewRequest("GET", qp, nil)
	playerBearer.Header.Set("Authorization", "Bearer ma-player-"+strings.Repeat("a", 64))
	w := httptest.NewRecorder()
	q.Handler().ServeHTTP(w, playerBearer)
	if w.Code != 401 {
		t.Fatal("player token unexpectedly accepted", w.Code)
	}
	if r := configReq(q.Server, "GET", qp, "", q.c, q.csrf); r.Code != 200 || !strings.Contains(r.Body.String(), x.ID) || strings.Contains(r.Body.String(), stale.ID) {
		t.Fatal("receipt ownership lost", r.Code, r.Body.String())
	}

	restoreBody := func(ticket string) string {
		b, _ := json.Marshal(map[string]any{"confirm": true, "digest": x.Digest, "ticket": ticket})
		return string(b)
	}
	restoreRoute := qp + "/" + x.ID + "/restore"
	if r := configReq(q.Server, "POST", restoreRoute, restoreBody(oldTicket), q.c, oldCSRF); r.Code != 403 {
		t.Fatal("stale CSRF", r.Code)
	}
	if r := configReq(q.Server, "POST", restoreRoute, restoreBody(oldTicket), q.c, q.csrf); r.Code != 409 {
		t.Fatal("stale ticket replay", r.Code)
	}
	if r := q.confirm(stale); r.Code != 409 {
		t.Fatal("old preview authorized after rotate", r.Code)
	}
	qBytes(t, q.path, strmPayload)
	qBytes(t, filepath.Join(q.root, strm.HeldDirectory, x.ID), strmPayload)
	if _, e = os.Lstat(heldPath); !os.IsNotExist(e) {
		t.Fatal("source unexpectedly restored", e)
	}

	newTicket := q.ticket(x)
	assertState(t, configReq(q.Server, "POST", restoreRoute, restoreBody(newTicket), q.c, q.csrf), "restored")
	qBytes(t, heldPath, strmPayload)
	var creator, owner string
	if e = q.d.Core.ReadDB().QueryRow("SELECT actor,owner_id FROM strm_quarantine WHERE id=?", x.ID).Scan(&creator, &owner); e != nil || creator != "automedia" || owner != consoleOwnerID {
		t.Fatal(creator, owner, e)
	}
	rows, e := q.d.Core.ReadDB().Query(`SELECT a.actor FROM strm_quarantine_event_actor a JOIN strm_quarantine_event v ON v.seq=a.seq WHERE v.op=? ORDER BY v.seq`, x.ID)
	if e != nil {
		t.Fatal(e)
	}
	var actors []string
	for rows.Next() {
		var name string
		if e = rows.Scan(&name); e != nil {
			t.Fatal(e)
		}
		actors = append(actors, name)
	}
	e = rows.Err()
	rows.Close()
	if e != nil || strings.Join(actors, ",") != "automedia,automedia,renamed-admin,renamed-admin" {
		t.Fatal("incorrect state audit actors", actors, e)
	}
	q.v6.authDisabled = true
	if r := configReq(q.Server, "GET", qp, "", nil, ""); r.Code != 409 {
		t.Fatal("dev mode must not inherit console operations", r.Code)
	}
}

func TestQuarantineReviewSurvivesRenameAndDatabaseReopen(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	// Recreate the exact previous binary's INSERT (no stable owner column), then
	// its admitted intent. The bytes are really moved before the journal settles.
	legacyID := randomHex(16)
	if e := q.d.Core.Write(t.Context(), func(c context.Context, t *sql.Tx) error {
		_, e := t.ExecContext(c, `INSERT INTO strm_quarantine(id,actor,principal,root,path,manifest,digest,state,expiry,updated)
        SELECT ?,actor,principal,root,path,manifest,digest,'preview',expiry,updated FROM strm_quarantine WHERE id=?`, legacyID, x.ID)
		if e != nil {
			return e
		}
		_, e = t.ExecContext(c, "UPDATE strm_quarantine SET state='moving' WHERE id=?", legacyID)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	x.ID = legacyID
	var before string
	if e := q.d.Core.ReadDB().QueryRow("SELECT owner_id FROM strm_quarantine WHERE id=?", x.ID).Scan(&before); e != nil || before != "" {
		t.Fatal("legacy fixture did not preserve original schema ownership", before, e)
	}
	// Synthetic crash after rename, before final journal state.
	f, e := strm.OpenQuarantine(q.root, filepath.Base(q.path))
	if e != nil {
		t.Fatal(e)
	}
	stamp, e := f.Source()
	if e != nil {
		f.Close()
		t.Fatal(e)
	}
	if e = f.Move(x.ID, stamp, false); e != nil {
		f.Close()
		t.Fatal(e)
	}
	f.Close()
	qRotate(t, q, "automedia", "recovery-admin")
	var seq int
	var name, path string
	if e = q.d.Core.ReadDB().QueryRow("PRAGMA database_list").Scan(&seq, &name, &path); e != nil {
		t.Fatal(e)
	}
	d2, e := db.OpenDualStore(t.Context(), filepath.Dir(path))
	if e != nil {
		t.Fatal(e)
	}
	defer d2.Close(context.Background())
	s := NewServer(q.lifecycle, NewSSEHub(), q.panCoord, "", "restart")
	attachTestConfig(t, s, d2)
	s.AttachStore(d2)
	s.orch = orchestrator.New(d2, nil, nil, nil, orchestrator.Config{})
	q.Server, q.d = s, d2
	var owner, actor string
	if e = d2.Core.ReadDB().QueryRow("SELECT owner_id,actor FROM strm_quarantine WHERE id=?", x.ID).Scan(&owner, &actor); e != nil || owner != consoleOwnerID || actor != "automedia" {
		t.Fatal("legacy receipt migration lost origin", owner, actor, e)
	}
	assertState(t, q.call("/"+x.ID+"/reconcile", map[string]string{"digest": x.Digest}), "held")
	ticket := q.ticket(x)
	assertState(t, q.call("/"+x.ID+"/restore", map[string]any{"digest": x.Digest, "confirm": true, "ticket": ticket}), "restored")
	qBytes(t, q.path, strmPayload)
}
func TestQuarantineProtectsRegisteredCandidateHistory(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	// This optional table is introduced by version-candidate registration. Only
	// the proven pathname is consumed here; a historical candidate remains a
	// hold even after its asset row is gone.
	if e := q.d.Core.Write(t.Context(), func(c context.Context, t *sql.Tx) error {
		var n int
		if e := t.QueryRowContext(c, "SELECT count(*) FROM sqlite_schema WHERE name='version_candidate' AND type='table'").Scan(&n); e != nil {
			return e
		}
		if n == 0 {
			_, e := t.ExecContext(c, "CREATE TABLE version_candidate(strm_path TEXT NOT NULL)")
			if e != nil {
				return e
			}
			_, e = t.ExecContext(c, "INSERT INTO version_candidate VALUES(?)", q.path)
			return e
		}
		_, e := t.ExecContext(c, "INSERT INTO version_candidate(asset_id,op_id,owner_id,actor,work_id,episode_id,current_asset,grant_version,provider,account_binding,remote_id,remote_path,parent_id,file_size,pickcode_digest,strm_path,strm_digest,evidence_digest,observed_at,created_at) VALUES('candidate','operation','console/singleton/1','fixture-admin','fixture-work','fixture-ep','fixture-current',2,'pan115','fixture-binding','1','/fixture','fixture-parent',1,?,?,?,?,1,'x')", strings.Repeat("a", 64), q.path, strings.Repeat("b", 64), strings.Repeat("c", 64))
		return e
	}); e != nil {
		t.Fatal(e)
	}
	if r := q.confirm(x); r.Code != 409 {
		t.Fatal("candidate history moved", r.Code, r.Body.String())
	}
	qBytes(t, q.path, strmPayload)
	if r := q.preview(); r.Code != 409 {
		t.Fatal("candidate history preview allowed", r.Code, r.Body.String())
	}
}
