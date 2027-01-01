package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

func (s *Server) versionActionPreview(w http.ResponseWriter, r *http.Request) {
	if !s.versionReadable(r) {
		grantError(w, errGrantNotReady)
		return
	}
	var req struct {
		Digest string `json:"digest"`
		Action string `json:"action"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	v, e := s.versionLoad(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), r.PathValue("operation_id"), r.PathValue("key"))
	if e != nil || v.Digest != req.Digest || req.Action != "cancel" && req.Action != "reconcile" ||
		req.Action == "cancel" && v.State != "preview" || req.Action == "reconcile" && v.State != "executing" && v.State != "review" {
		grantError(w, errVersionRestore)
		return
	}
	ticket := randomHex(32)
	id := randomHex(16)
	expiry := time.Now().Add(versionTTL).Unix()
	e = s.store.Core.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		var state, owner, digest string
		if e := tx.QueryRowContext(c, "SELECT state,owner_id,digest FROM asset_restore_operation WHERE id=?", v.ID).Scan(&state, &owner, &digest); e != nil || state != v.State || owner != v.Owner || digest != v.Digest {
			return errVersionRestore
		}
		if _, e := tx.ExecContext(c, "DELETE FROM asset_restore_action_ticket WHERE consumed_at=0 AND expiry<?", time.Now().Unix()); e != nil {
			return e
		}
		var n int
		if e := tx.QueryRowContext(c, "SELECT count(*) FROM asset_restore_action_ticket WHERE consumed_at=0").Scan(&n); e != nil || n >= 128 {
			return errVersionBusy
		}
		_, e := tx.ExecContext(c, `INSERT INTO asset_restore_action_ticket(id,op,owner_id,actor,principal,action,expected_state,digest,expiry) VALUES(?,?,?,?,?,?,?,?,?)`, id, v.ID, v.Owner, consolePrincipal(r).Username, configOwner(r), req.Action, state, digestString(ticket), expiry)
		return e
	})
	if e != nil {
		grantError(w, e)
		return
	}
	WriteJSON(w, 200, map[string]any{"ticket": ticket, "expiresAt": time.Unix(expiry, 0).UTC().Format(time.RFC3339), "action": req.Action})
}

// New login after rename/credential rotation requires a fresh, explicit,
// single-use action ticket; the original preview authority is never reused.
// Original same-session requests retain their explicit confirm behavior.
func consumeVersionTicket(ctx context.Context, tx *sql.Tx, v versionOperation, r *http.Request, action string) error {
	if !consoleOwnerCurrent(ctx, tx) || v.Owner != consoleOwner(r) {
		return errVersionRestore
	}
	var state, owner, digest string
	if e := tx.QueryRowContext(ctx, "SELECT state,owner_id,digest FROM asset_restore_operation WHERE id=?", v.ID).Scan(&state, &owner, &digest); e != nil || state != v.State || owner != v.Owner || digest != v.Digest {
		return errVersionRestore
	}
	if v.Ticket == "" {
		if v.Principal != configOwner(r) {
			return errVersionRestore
		}
		return nil
	}
	x, e := tx.ExecContext(ctx, `UPDATE asset_restore_action_ticket SET consumed_at=? WHERE op=? AND owner_id=? AND principal=? AND action=? AND expected_state=? AND digest=? AND expiry>? AND consumed_at=0`,
		time.Now().Unix(), v.ID, v.Owner, configOwner(r), action, v.State, digestString(v.Ticket), time.Now().Unix())
	return qCAS(e, x)
}
