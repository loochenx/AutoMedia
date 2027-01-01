package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"

	"net/http"
	"strconv"
	"strings"
	"time"
)

type numberQ interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
	QueryRowContext(context.Context, string, ...any) *sql.Row
}
type episodeProof struct{ id, title, date string }
type coordKey struct{ s, e int }
type numberWork struct {
	id, title, original string
	episodes            map[coordKey]episodeProof
	held                map[coordKey]bool
}

func readNumberWork(ctx context.Context, q numberQ, work string) (numberWork, error) {
	w := numberWork{id: work, episodes: map[coordKey]episodeProof{}, held: map[coordKey]bool{}}
	if e := q.QueryRowContext(ctx, "SELECT title,original_title FROM media_work WHERE media_type='tv' AND id=?", work).Scan(&w.title, &w.original); e != nil {
		return w, e
	}
	rows, e := q.QueryContext(ctx, "SELECT season_number,episode_number,id,title,air_date FROM media_episode WHERE work_id=?", work)
	if e != nil {
		return w, e
	}
	for rows.Next() {
		var k coordKey
		var ep episodeProof
		if e = rows.Scan(&k.s, &k.e, &ep.id, &ep.title, &ep.date); e != nil {
			rows.Close()
			return w, e
		}
		w.episodes[k] = ep
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return w, e
	}
	rows, e = q.QueryContext(ctx, "SELECT season_number,episode_number FROM historical_episode_protection WHERE work_id=?", work)
	if e != nil {
		return w, e
	}
	defer rows.Close()
	for rows.Next() {
		var k coordKey
		if e = rows.Scan(&k.s, &k.e); e != nil {
			return w, e
		}
		w.held[k] = true
	}
	return w, rows.Err()
}

type resourceProof struct{ ID, Work, Title, Binding, Updated string }

const manualResourceEvidence = `SELECT id,work_id,title,coverage_label,updated_at FROM discovered_resource WHERE resolve_reason='manual_binding' AND matched=1 AND blocked=0`

type sourceProof struct {
	res            resourceProof
	source, target coordKey
	ep             episodeProof
	token          string
}

func proofFor(w numberWork, r resourceProof) (sourceProof, bool) {
	p := sourceProof{res: r}
	s, e, ok := explicitSource(r.Title, w.title, w.original)
	m := exactBinding.FindStringSubmatch(r.Binding)
	if !ok || len(m) != 3 || w.id != r.Work {
		return p, false
	}
	ts, _ := strconv.Atoi(m[1])
	te, _ := strconv.Atoi(m[2])
	p.source = coordKey{s, e}
	p.target = coordKey{ts, te}
	if ts <= 0 || te <= 0 || p.target == p.source || w.held[coordKey{}] || w.held[p.source] || w.held[p.target] {
		return p, false
	}
	ep, ok := w.episodes[p.target]
	if !ok {
		return p, false
	}
	p.ep = ep
	// Only the exact, already operator-classified item may be approved; this
	// receipt is NOT a new subscriber-wide or channel-wide translation rule.
	b, _ := json.Marshal([]string{"single-resource-v1", r.ID, r.Work, r.Title, r.Binding, r.Updated, w.title, w.original, ep.id, ep.title, ep.date})
	sum := sha256.Sum256(b)
	p.token = "resource-v1:" + hex.EncodeToString(sum[:])
	return p, true
}
func (p sourceProof) wire(confirmed bool) map[string]any {
	pair := map[string]any{"sourceEpisode": p.source.e, "targetSeason": p.target.s, "targetEpisode": p.target.e, "episodeId": p.ep.id, "title": p.ep.title, "airDate": p.ep.date, "releaseDate": "", "statementIds": []string{p.res.ID}, "alreadyConfirmed": confirmed}
	return map[string]any{"resourceId": p.res.ID, "statementId": p.res.ID, "token": p.token, "sourceSeason": p.source.s, "releaseLabel": p.res.Title, "evidenceKind": "manual_resource_binding", "pairs": []any{pair}}
}
func (s *Server) handleV6SourceNumberingPreview(w http.ResponseWriter, r *http.Request) {
	id, e := strconv.Atoi(r.PathValue("tmdbId"))
	if e != nil || id < 1 {
		problem(w, 400, "无效的 TMDB ID")
		return
	}
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		numberReadError(w)
		return
	}
	ctx := r.Context()
	core, e := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if e != nil {
		numberReadError(w)
		return
	}
	defer core.Rollback()
	var workID string
	e = core.QueryRowContext(ctx, "SELECT id FROM media_work WHERE media_type='tv' AND primary_tmdb_id=?", id).Scan(&workID)
	if errors.Is(e, sql.ErrNoRows) {
		problem(w, 404, "本地没有这部作品")
		return
	}
	if e != nil {
		numberReadError(w)
		return
	}
	work, e := readNumberWork(ctx, core, workID)
	if errors.Is(e, sql.ErrNoRows) {
		problem(w, 404, "本地没有这部作品")
		return
	}
	if e != nil {
		numberReadError(w)
		return
	}
	reviews, proposals := []map[string]any{}, []map[string]any{}
	rows, e := core.QueryContext(ctx, `SELECT id,source_origin,source_season,source_ep_start,source_ep_end FROM numbering_segment_rule WHERE work_id=? AND state='active' ORDER BY source_season,source_ep_start,id`, work.id)
	if e != nil {
		numberReadError(w)
		return
	}
	for rows.Next() {
		var rid, origin string
		var ss sql.NullInt64
		var first, last int
		if e = rows.Scan(&rid, &origin, &ss, &first, &last); e != nil {
			rows.Close()
			numberReadError(w)
			return
		}
		reviews = append(reviews, map[string]any{"reviewId": rid, "releaseLabel": origin, "sourceSeason": ss.Int64, "absolute": !ss.Valid, "firstEpisode": first, "lastEpisode": last, "episodeCount": last - first + 1})
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		numberReadError(w)
		return
	}
	tx, e := s.store.Runtime.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if e != nil {
		numberReadError(w)
		return
	}
	defer tx.Rollback()
	states := map[string]string{}
	rows, e = tx.QueryContext(ctx, "SELECT token,state FROM resource_numbering_receipt WHERE work_id=?", work.id)
	if e != nil {
		numberReadError(w)
		return
	}
	for rows.Next() {
		var token, state string
		if e = rows.Scan(&token, &state); e != nil {
			rows.Close()
			numberReadError(w)
			return
		}
		states[token] = state
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		numberReadError(w)
		return
	}
	rows, e = tx.QueryContext(ctx, manualResourceEvidence+" AND work_id=? ORDER BY updated_at DESC,id", work.id)
	if e != nil {
		numberReadError(w)
		return
	}
	for rows.Next() {
		var a resourceProof
		if e = rows.Scan(&a.ID, &a.Work, &a.Title, &a.Binding, &a.Updated); e != nil {
			rows.Close()
			numberReadError(w)
			return
		}
		p, ok := proofFor(work, a)
		if !ok || states[p.token] == "withdrawn" {
			continue
		}
		confirmed := states[p.token] == "active"
		proposals = append(proposals, p.wire(confirmed))
		if confirmed {
			reviews = append(reviews, map[string]any{"reviewId": p.token, "releaseLabel": a.Title, "sourceSeason": p.source.s, "firstEpisode": p.source.e, "lastEpisode": p.source.e, "episodeCount": 1})
		}
	}
	e = rows.Err()
	rows.Close()
	if e != nil || tx.Commit() != nil || core.Commit() != nil {
		numberReadError(w)
		return
	}
	WriteJSON(w, 200, map[string]any{"releaseLabel": "", "proposals": proposals, "reviews": reviews})
}

var errNumberingChanged = errors.New("numbering evidence changed")

func (s *Server) confirmSourceNumbering(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		numberReadError(w)
		return
	}
	if s.isShadowMode() {
		problem(w, 409, "只读模式无法确认编号")
		return
	}
	var req struct {
		StatementID, Token string
		Decision           *struct{ TaskID, UpdatedAt string }
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 16384)).Decode(&req) != nil || req.StatementID == "" || req.StatementID != r.PathValue("id") || req.Token == "" {
		problem(w, 422, "请先预览这条资源的编号")
		return
	}
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		var a resourceProof
		e := tx.QueryRowContext(ctx, manualResourceEvidence+" AND id=?", req.StatementID).Scan(&a.ID, &a.Work, &a.Title, &a.Binding, &a.Updated)
		if errors.Is(e, sql.ErrNoRows) {
			return errNumberingChanged
		}
		if e != nil {
			return e
		}
		core, e := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
		if e != nil {
			return e
		}
		defer core.Rollback()
		nw, e := readNumberWork(ctx, core, a.Work)
		if errors.Is(e, sql.ErrNoRows) {
			return errNumberingChanged
		}
		if e != nil {
			return e
		}
		p, ok := proofFor(nw, a)
		if !ok || req.Token != p.token {
			return errNumberingChanged
		}
		if req.Decision != nil {
			var valid bool
			e = tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM acquisition_order WHERE id=? AND work_id=? AND canonical_episode_id=? AND selected_resource_id=? AND status='waiting_user' AND updated_at=?)`, strings.TrimPrefix(req.Decision.TaskID, "media:"), a.Work, p.ep.id, a.ID, req.Decision.UpdatedAt).Scan(&valid)
			if e != nil {
				return e
			}
			if !valid {
				return errNumberingChanged
			}
		}
		var state string
		e = tx.QueryRowContext(ctx, "SELECT state FROM resource_numbering_receipt WHERE token=?", p.token).Scan(&state)
		if e == nil {
			if state != "active" {
				return errNumberingChanged
			}
			return nil
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		_, e = tx.ExecContext(ctx, `INSERT INTO resource_numbering_receipt(token,resource_id,work_id,source_season,source_episode,episode_id,state,created_at,updated_at) VALUES(?,?,?,?,?,?,'active',?,?)`, p.token, a.ID, a.Work, p.source.s, p.source.e, p.ep.id, now, now)
		return e
	})
	if errors.Is(err, errNumberingChanged) {
		problem(w, 409, "编号依据已变化或不足，请重新核对")
		return
	}
	if err != nil {
		numberReadError(w)
		return
	}
	WriteJSON(w, 200, map[string]any{"confirmed": 1, "rematched": 0, "transferAuthorized": false})
}
func (s *Server) revokeResourceNumbering(w http.ResponseWriter, r *http.Request, work, token string) {
	if s.store == nil || s.store.Runtime == nil {
		numberReadError(w)
		return
	}
	if s.isShadowMode() {
		problem(w, 409, "只读模式无法撤回编号")
		return
	}
	e := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		res, e := tx.ExecContext(c, "UPDATE resource_numbering_receipt SET state='withdrawn',updated_at=CASE WHEN state='active' THEN ? ELSE updated_at END WHERE token=? AND work_id=?", time.Now().UTC().Format(time.RFC3339Nano), token, work)
		if e != nil {
			return e
		}
		n, e := res.RowsAffected()
		if e != nil {
			return e
		}
		if n == 0 {
			return sql.ErrNoRows
		}
		return nil
	})
	if errors.Is(e, sql.ErrNoRows) {
		problem(w, 404, "编号记录不存在")
		return
	}
	if e != nil {
		numberReadError(w)
		return
	}
	WriteJSON(w, 200, map[string]any{"revoked": true})
}
