package api

import (
	"automedia/internal/adapter/strm"
	"context"
	"database/sql"
	"errors"
	"net/http"
	"path/filepath"
	"strings"
	"time"
)

func qCAS(e error, x sql.Result) error {
	if e != nil {
		return e
	}
	n, e := x.RowsAffected()
	if e != nil || n != 1 {
		return errQuarantine
	}
	return nil
}
func (s *Server) qSet(ctx context.Context, id, from, to string) error {
	return s.store.Core.Write(ctx, func(c context.Context, t *sql.Tx) error {
		owner := consoleOwnerContext(c)
		if owner != consoleOwnerID {
			return errQuarantine
		}
		v, e := t.ExecContext(c, "UPDATE strm_quarantine SET state=?,updated=? WHERE id=? AND state=? AND owner_id=?", to, time.Now().Unix(), id, from, owner)
		if e = qCAS(e, v); e != nil {
			return e
		}
		return qRecordActor(c, t, id, to)
	})
}

// Associate the newest event created by the state-transition trigger with the
// exact authenticated actor in the same transaction. Older rows have no explicit
// transition actor and keep their immutable originating name; never rewrite or
// fabricate historical attribution. Old binaries can still append state events
// without accidentally inheriting a newer actor after a downgrade.
func qRecordActor(ctx context.Context, t *sql.Tx, id, state string) error {
	a, _ := ctx.Value(consoleContextKey{}).(v6Session)
	owner := consoleOwnerContext(ctx)
	if owner != consoleOwnerID {
		return errQuarantine
	}
	v, e := t.ExecContext(ctx, `INSERT INTO strm_quarantine_event_actor(seq,owner_id,actor)
 SELECT seq,?,? FROM strm_quarantine_event WHERE op=? AND state=? ORDER BY seq DESC LIMIT 1`, owner, a.Username, id, state)
	return qCAS(e, v)
}

func (s *Server) qOpen(ctx context.Context, x qRecord, scan bool) (*strm.QuarantineFS, error) {
	if e := s.qRoot(ctx, x.m, scan); e != nil {
		return nil, e
	}
	rel, e := filepath.Rel(x.m.Root, x.Path)
	if e != nil {
		return nil, errQuarantine
	}
	fs, e := strm.OpenQuarantine(x.m.Root, rel)
	if e != nil {
		return nil, strm.ErrNotPrivate
	}
	if e = s.qCheck(ctx, x.m, scan, fs); e != nil {
		fs.Close()
		return nil, e
	}
	return fs, nil
}
func (s *Server) qRestorePreview(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Digest string `json:"digest"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	x, e := s.qLoad(r)
	if e != nil || x.State != "held" || x.Digest != req.Digest {
		qError(w, errQuarantine)
		return
	}
	fs, e := s.qOpen(r.Context(), x, false)
	if e != nil {
		qError(w, e)
		return
	}
	defer fs.Close()
	if fs.State(x.ID, x.m.Stamp) != "held" {
		qError(w, errors.New("原路径已占用或隔离文件已变化，未覆盖"))
		return
	}
	ticket := randomHex(16)
	until := time.Now().Add(5 * time.Minute).Unix()
	e = s.store.Core.Write(r.Context(), func(c context.Context, t *sql.Tx) error {
		if !consoleOwnerCurrent(c, t) {
			return errQuarantine
		}
		v, e := t.ExecContext(c, "UPDATE strm_quarantine SET restore_ticket=?,restore_session=?,restore_until=? WHERE id=? AND state='held' AND owner_id=?", digestConfig(ticket), configOwner(r), until, x.ID, consoleOwner(r))
		return qCAS(e, v)
	})
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	WriteJSON(w, 200, map[string]any{"id": x.ID, "ticket": ticket, "path": x.Path, "expiresAt": until})
}
func (s *Server) qRun(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Confirm bool   `json:"confirm"`
		Digest  string `json:"digest"`
		Ticket  string `json:"ticket,omitempty"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	x, e := s.qLoad(r)
	if e != nil || !req.Confirm || req.Digest != x.Digest {
		qError(w, errQuarantine)
		return
	}
	restore := strings.HasSuffix(r.URL.Path, "/restore")
	ctx := r.Context()
	from, pending, done, start, end, action := "preview", "moving", "held", "source", "held", "move"
	if restore {
		from, pending, done, start, end, action = "held", "restoring", "restored", "held", "source", "restore"
	}
	if x.State == done || (!restore && x.State == "restored") {
		WriteJSON(w, 200, x)
		return
	}
	if x.State != from || (!restore && (x.principal != configOwner(r) || x.Expiry <= time.Now().Unix())) {
		qError(w, errQuarantine)
		return
	}
	f, e := s.qOpen(ctx, x, !restore)
	if e != nil {
		qError(w, e)
		return
	}
	defer f.Close()
	if f.State(x.ID, x.m.Stamp) != start {
		qError(w, errors.New("文件或目标位置已变化，未移动、未覆盖"))
		return
	}
	// Reserve the path durably before touching it. Never retry an in-flight intent.
	e = s.store.Core.Write(ctx, func(c context.Context, t *sql.Tx) error {
		if !consoleOwnerCurrent(c, t) {
			return errQuarantine
		}
		now := time.Now().Unix()
		v, e := t.ExecContext(c, `UPDATE strm_quarantine SET state=?,action=?,updated=?,restore_ticket='' WHERE id=? AND state=? AND digest=? AND owner_id=? AND
 NOT EXISTS (SELECT 1 FROM strm_quarantine AS other WHERE other.id<>? AND other.root=strm_quarantine.root AND other.state IN ('moving','restoring','review')) AND
 NOT EXISTS (SELECT 1 FROM asset_restore_operation WHERE root=strm_quarantine.root AND state IN ('executing','review')) AND
 ((?='move' AND principal=? AND expiry>?) OR (?='restore' AND restore_session=? AND restore_ticket=? AND restore_until>?))`, pending, action, now, x.ID, from, x.Digest, consoleOwner(r), x.ID, action, configOwner(r), now, action, configOwner(r), digestConfig(req.Ticket), now)
		if e = qCAS(e, v); e != nil {
			return e
		}
		return qRecordActor(c, t, x.ID, pending)
	})
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	out := "review"
	if e = s.qCheck(ctx, x.m, !restore, f); e != nil {
		if restore {
			out = "held"
		} else {
			out = "rejected"
		}
	} else {
		e = f.Move(x.ID, x.m.Stamp, restore)
		// Never report rename alone as success. A failed fsync requires a later
		// fresh read of the two names and successful directory sync before credit.
		if e == nil && f.State(x.ID, x.m.Stamp) == end && s.qCheck(ctx, x.m, !restore, f) == nil {
			out = done
		}
	}
	if e = s.qSet(context.WithoutCancel(ctx), x.ID, pending, out); e != nil {
		qError(w, errors.New("需要核对本地回执，请勿再次提交"))
		return
	}
	x.State = out
	if out == "review" {
		WriteJSON(w, http.StatusAccepted, x)
		return
	}
	if out == "rejected" || restore && out == "held" {
		WriteJSON(w, 409, map[string]string{"id": x.ID, "state": out, "detail": "核验结果已变化，未执行本次移动"})
		return
	}
	WriteJSON(w, 200, x)
}

// Reconcile a known operation without ever moving or deleting an entry.
// Even when an interrupted pre-rename intent left the source in place,
// a new preview/explicit consent is necessary for another attempt.
func (s *Server) qReconcile(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Digest string `json:"digest"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	x, e := s.qLoad(r)
	if e != nil || x.Digest != req.Digest {
		qError(w, errQuarantine)
		return
	}
	if x.State != "moving" && x.State != "restoring" && x.State != "review" {
		WriteJSON(w, 200, x)
		return
	}
	f, e := s.qOpen(r.Context(), x, false)
	if e != nil {
		qError(w, e)
		return
	}
	defer f.Close()
	state := f.State(x.ID, x.m.Stamp)
	out := "review"
	if e = f.SyncDirs(); e == nil && s.qCheck(r.Context(), x.m, false, f) == nil && state == f.State(x.ID, x.m.Stamp) {
		switch state {
		case "source":
			if x.action == "restore" {
				out = "restored"
			} else {
				out = "rejected"
			}
		case "held":
			out = "held"
		}
	}
	if out != x.State {
		if e = s.qSet(r.Context(), x.ID, x.State, out); e != nil {
			qError(w, errQuarantine)
			return
		}
	}
	x.State = out
	WriteJSON(w, 200, x)
}
