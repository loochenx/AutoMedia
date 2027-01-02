package api

import (
	"automedia/internal/identity"
	"automedia/internal/runtime/orchestrator"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var singleCoverage = regexp.MustCompile(`^S([0-9]{1,2})E([0-9]{1,5})$`)

type episodeQueryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}
type resourceCoordinate struct {
	TMDBID  int `json:"tmdbId"`
	Season  int `json:"season"`
	Episode int `json:"episode"`
}
type resourceEpisodeTarget struct {
	DeclaredEpisode int                 `json:"declaredEpisode"`
	EpisodeID       string              `json:"episodeId"`
	Output          *resourceCoordinate `json:"output"`
}
type resourceEpisodeEvidence struct {
	id, workID, title, rawTitle, provider, source, publishedAt, reason, coverage, statement string
	matched, blocked, season, episode, revision                                             int
	target                                                                                  resourceEpisodeTarget
}

// Only an existing deterministic catalog match with an exact canonical episode
// can be acknowledged here. The catalog never takes new identity claims from
// the browser. Unresolved/alias-specific coordinates use the numbering review
// workflow instead of guessing a mapping in this compatibility endpoint.
func (s *Server) readResourceEpisodeEvidence(ctx context.Context, q episodeQueryer, id string) (resourceEpisodeEvidence, error) {
	var e resourceEpisodeEvidence
	if err := q.QueryRowContext(ctx, `SELECT id,work_id,work_title,title,provider,source_name,published_at,matched,blocked,resolve_reason,coverage_label FROM discovered_resource WHERE id=?`, id).
		Scan(&e.id, &e.workID, &e.title, &e.rawTitle, &e.provider, &e.source, &e.publishedAt, &e.matched, &e.blocked, &e.reason, &e.coverage); err != nil {
		return e, err
	}
	e.revision = 1
	if err := q.QueryRowContext(ctx, `SELECT revision FROM resource_episode_resolution WHERE resource_id=?`, id).Scan(&e.revision); err != nil && !errors.Is(err, sql.ErrNoRows) {
		return e, err
	}
	if s.store.Core == nil {
		return e, nil
	}
	core, err := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return e, err
	}
	defer core.Rollback()
	work := identity.WorkContext{WorkID: e.workID, MediaType: "tv"}
	err = core.QueryRowContext(ctx, `SELECT title,original_title,primary_tmdb_id,COALESCE(year,0) FROM media_work WHERE id=? AND media_type='tv'`, e.workID).Scan(&work.Title, &work.OriginalTitle, &work.PrimaryTMDBID, &work.Year)
	if errors.Is(err, sql.ErrNoRows) {
		return e, nil
	}
	if err != nil {
		return e, err
	}
	if err = orchestrator.LoadWorkIdentityContextTx(ctx, core, &work); err != nil {
		return e, err
	}
	names := []string{work.Title, work.OriginalTitle}
	for _, a := range work.Anchors {
		names = append(names, a.Title)
		names = append(names, a.Aliases...)
	}
	sn, ep, ok := explicitSource(e.rawTitle, names...)
	if !ok {
		return e, nil
	}
	e.season, e.episode = sn, ep
	result := identity.ResolveDeterministically(work, identity.ResolveInput{SourceOrigin: e.source, RawText: e.rawTitle})
	// Bind to current resolver inputs, not only to a cached resource row.
	// Any live identity/numbering rule change invalidates the issued statement.
	proof, err := json.Marshal([]any{e.id, e.workID, e.rawTitle, e.provider, e.source, e.publishedAt, e.reason, e.coverage, e.matched, e.blocked, work, result})
	if err != nil {
		return e, err
	}
	digest := sha256.Sum256(proof)
	e.statement = "stmt_" + hex.EncodeToString(digest[:])
	if !result.Matched || result.WorkID != e.workID || result.CanonicalEpisodeID == "" || e.blocked != 0 || e.matched != 1 {
		e.reason = result.Reason
		return e, nil
	}
	m := singleCoverage.FindStringSubmatch(strings.ToUpper(strings.TrimSpace(e.coverage)))
	if m == nil {
		return e, nil
	}
	cs, _ := strconv.Atoi(m[1])
	ce, _ := strconv.Atoi(m[2])
	if cs != result.Coord.Season || ce != result.Coord.Episode {
		e.reason = "catalog_evidence_changed"
		return e, nil
	}
	var canonical string
	err = core.QueryRowContext(ctx, `SELECT id FROM media_episode WHERE work_id=? AND season_number=? AND episode_number=? AND id=?`, e.workID, cs, ce, result.CanonicalEpisodeID).Scan(&canonical)
	if errors.Is(err, sql.ErrNoRows) {
		return e, nil
	}
	if err != nil {
		return e, err
	}
	e.target = resourceEpisodeTarget{DeclaredEpisode: ep, EpisodeID: canonical, Output: &resourceCoordinate{TMDBID: work.PrimaryTMDBID, Season: cs, Episode: ce}}
	return e, nil
}

func (e resourceEpisodeEvidence) targets() []map[string]any {
	out := make([]map[string]any, 0, 1)
	if e.target.Output != nil {
		out = append(out, map[string]any{"episodeId": e.target.EpisodeID, "output": e.target.Output, "continuous": []map[string]int{}, "seasonal": []map[string]int{}})
	}
	return out
}

func (s *Server) handleV6ResourceEpisodeResolution(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		problem(w, 404, "资源不存在")
		return
	}
	id := r.PathValue("id")
	e, err := s.readResourceEpisodeEvidence(r.Context(), s.store.Runtime.ReadDB(), id)
	if errors.Is(err, sql.ErrNoRows) {
		problem(w, 404, "资源不存在")
		return
	}
	if err != nil {
		problem(w, 500, "编号资料读取失败")
		return
	}
	q := r.URL.Query()
	mode := q.Get("previewMode")
	if (mode != "" && mode != "auto") || q.Get("previewVariantId") != "" || q.Get("previewSourceTmdbId") != "" {
		problem(w, 409, "该编号方案尚未核实")
		return
	}
	if (q.Get("statementId") != "" && q.Get("statementId") != e.statement) || (q.Get("originId") != "" && q.Get("originId") != "origin_"+id) || (q.Get("declaredEpisode") != "" && q.Get("declaredEpisode") != strconv.Itoa(e.episode)) {
		problem(w, 409, "来源声明已变化")
		return
	}
	items := make([]map[string]any, 0)
	options := make([]map[string]any, 0)
	if e.episode > 0 && q.Get("cursor") == "" {
		status := "ambiguous"
		if e.blocked != 0 {
			status = "excluded"
		} else if e.target.Output != nil {
			status = "resolved"
		}
		reason := e.reason
		if reason == "" {
			reason = status
		}
		var primary any
		if e.target.Output != nil {
			primary = e.target.Output.TMDBID
		}
		items = append(items, map[string]any{"statementId": e.statement, "originId": "origin_" + id, "seriesId": e.workID, "primaryTmdbId": primary, "workTitle": e.title, "declaredSeason": e.season, "declaredEpisode": e.episode, "status": status, "reason": reason, "revision": e.revision, "pendingDecision": nil, "selected": map[string]any{"mode": "auto", "sourceTmdbId": nil, "variantId": nil}, "targets": e.targets()})
		choices := make([]map[string]any, 0)
		if e.target.Output != nil && !s.isShadowMode() {
			choices = append(choices, map[string]any{"label": "自动识别（Core 1）", "mode": "auto", "sourceTmdbId": nil, "variantId": nil})
		}
		options = append(options, map[string]any{"seriesId": e.workID, "truncated": false, "options": choices})
	}
	WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": nil, "pending": false, "preview": mode != "", "seriesOptions": options})
}

func (s *Server) handleV6ResourceEpisodeResolutionPut(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() || s.store == nil || s.store.Runtime == nil {
		problem(w, 409, "影子模式或运行库未就绪，不可修改剧集编号")
		return
	}
	id := r.PathValue("id")
	var req struct {
		StatementID      string                  `json:"statementId"`
		OriginID         string                  `json:"originId"`
		Episodes         []int                   `json:"episodes"`
		ExpectedRevision int                     `json:"expectedRevision"`
		Mode             string                  `json:"mode"`
		VariantID        *string                 `json:"variantId"`
		SourceTMDBID     *int                    `json:"sourceTmdbId"`
		ExpectedTargets  []resourceEpisodeTarget `json:"expectedTargets"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 16384)).Decode(&req) != nil || req.StatementID == "" || req.OriginID != "origin_"+id || req.Mode != "auto" || req.VariantID != nil || req.SourceTMDBID != nil || len(req.Episodes) != 1 || len(req.ExpectedTargets) != 1 || req.ExpectedTargets[0].Output == nil || req.ExpectedRevision < 1 {
		problem(w, 400, "编号确认参数无效或该方案未开放")
		return
	}
	var next int
	conflict := errors.New("来源或编号已变化")
	err := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		e, err := s.readResourceEpisodeEvidence(c, tx, id)
		if err != nil {
			return err
		}
		t := req.ExpectedTargets[0]
		if e.statement != req.StatementID || e.revision != req.ExpectedRevision || e.episode != req.Episodes[0] || e.target.Output == nil || t.EpisodeID != e.target.EpisodeID || t.DeclaredEpisode != e.episode || *t.Output != *e.target.Output {
			return conflict
		}
		next = e.revision + 1
		raw, err := json.Marshal(e.targets())
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(c, `INSERT INTO resource_episode_resolution(resource_id,statement_id,origin_id,mode,targets_json,revision,status,updated_at) VALUES(?,?,?,'auto',?,?,'resolved',?)
ON CONFLICT(resource_id) DO UPDATE SET statement_id=excluded.statement_id,origin_id=excluded.origin_id,mode='auto',variant_id='',source_tmdb_id=NULL,targets_json=excluded.targets_json,revision=excluded.revision,status=excluded.status,updated_at=excluded.updated_at`, id, req.StatementID, req.OriginID, string(raw), next, time.Now().UTC().Format(time.RFC3339Nano))
		return err
	})
	switch {
	case errors.Is(err, sql.ErrNoRows):
		problem(w, 404, "资源不存在")
	case errors.Is(err, conflict):
		problem(w, 409, conflict.Error())
	case err != nil:
		problem(w, 500, "保存剧集编号确认失败")
	default:
		WriteJSON(w, 200, map[string]any{"statementId": req.StatementID, "revision": next, "status": "resolved"})
	}
}
