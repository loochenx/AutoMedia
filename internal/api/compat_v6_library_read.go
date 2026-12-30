package api

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// Read the recorded v7 inventory. This view does not make provider calls, scan
// the NAS or turn a partial result into a new acquisition/transfer.
const activeInventorySQL = `EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='active')`

// Both spellings are produced by supported writers. Invalid/missing preference
// JSON must not bring down a whole library page.
const scopeStartSQL = `CASE WHEN json_valid(s.quality_policy_json) THEN MAX(1,CAST(COALESCE(json_extract(s.quality_policy_json,'$.start_episode'),json_extract(s.quality_policy_json,'$.startEpisode'),1) AS INTEGER)) ELSE 1 END`
const matchesScopeSQL = `((s.season_number IS NULL AND e.season_number>0) OR s.season_number=e.season_number) AND e.episode_number >= ` + scopeStartSQL

// SQLite's normalization step rejects impossible dates such as February 31.
// The comparison is against the service's calendar date, not a guessed release.
const validAirDateSQL = `(e.air_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(e.air_date,'+0 days')=e.air_date AND substr(e.air_date,1,4)!='0000')`

func libraryToday() string { return time.Now().UTC().Add(8 * time.Hour).Format(time.DateOnly) }

func libraryReadCTE(selection string) string {
	return `WITH selected AS (SELECT * FROM media_work w WHERE ` + selection + `),
 episode_facts AS MATERIALIZED (
  SELECT e.id,e.work_id,e.season_number,e.episode_number,e.title,e.air_date,
    CASE WHEN NOT COALESCE(` + validAirDateSQL + `,0) THEN 'unknown' WHEN e.air_date<=? THEN 'due' ELSE 'scheduled' END AS air_state,
    ` + activeInventorySQL + ` AS present,
    (w.media_type='tv' AND EXISTS(SELECT 1 FROM subscription s WHERE s.work_id=e.work_id AND s.status='active' AND ` + matchesScopeSQL + `)) AS in_scope
  FROM selected w JOIN media_episode e ON e.work_id=w.id
 ), counts AS (
  SELECT work_id, SUM(present) present, SUM(in_scope AND air_state='due') expected,
    SUM(in_scope AND air_state='due' AND NOT present) missing, SUM(in_scope AND air_state='unknown') unknown_dates
  FROM episode_facts GROUP BY work_id
 ), summaries AS (
  SELECT w.*, COALESCE(c.present,0) present, COALESCE(c.expected,0) expected, COALESCE(c.missing,0) missing,
    (COALESCE(c.expected,0)>0 AND c.unknown_dates=0) expected_known,
    EXISTS(SELECT 1 FROM subscription s WHERE s.work_id=w.id AND s.status IN ('active','paused','completed')) tracked,
    CASE WHEN w.media_type='movie' THEN CASE WHEN c.present>0 THEN 'complete' ELSE 'not_in_library' END
      WHEN c.missing>0 THEN 'partial' WHEN COALESCE(c.present,0)=0 THEN 'not_in_library'
      WHEN LOWER(w.airing_status) IN ('ended','canceled','cancelled') THEN 'ended'
      WHEN LOWER(w.airing_status) IN ('returning series','airing','ongoing','in production') THEN 'current_complete'
      ELSE 'in_library' END status
  FROM selected w LEFT JOIN counts c ON c.work_id=w.id
 ) `
}

const librarySummaryCols = `id,media_type,primary_tmdb_id,title,original_title,year,poster_path,updated_at,present,expected,missing,expected_known,tracked,status`

type libraryScanner interface{ Scan(...any) error }

func readLibrarySummary(row libraryScanner, tail ...any) (map[string]any, error) {
	var id, kind, title, original, poster, updated, status string
	var tmdb, present, expected, missing int
	var year sql.NullInt64
	var known, tracked bool
	cols := []any{&id, &kind, &tmdb, &title, &original, &year, &poster, &updated, &present, &expected, &missing, &known, &tracked, &status}
	if err := row.Scan(append(cols, tail...)...); err != nil {
		return nil, err
	}
	var yr any
	if year.Valid && year.Int64 > 0 {
		yr = year.Int64
	}
	return map[string]any{"id": id, "kind": kind, "tmdbId": tmdb, "title": title, "originalTitle": original, "productionYear": yr,
		"posterURL": formatPosterURL(poster), "updatedAt": updated, "status": status, "presentEpisodeCount": present, "expectedEpisodeCount": expected,
		"expectedEpisodeCountKnown": known, "missingEpisodeCount": missing, "subscriptionTracked": tracked}, nil
}

func (s *Server) handleV6LibraryList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": nil, "total": 0})
		return
	}
	q := r.URL.Query()
	kind := q.Get("kind")
	if kind == "" {
		kind = q.Get("libraryId")
	}
	where := "1=1"
	args := []any{}
	if search := strings.TrimSpace(q.Get("query")); search != "" {
		where += " AND (w.title LIKE ? OR w.original_title LIKE ?)"
		pat := "%" + search + "%"
		args = append(args, pat, pat)
	}
	if kind == "tv" || kind == "movie" {
		where += " AND w.media_type=?"
		args = append(args, kind)
	}
	sqlText := libraryReadCTE(where) + `SELECT ` + librarySummaryCols + `,COUNT(*) OVER() FROM summaries`
	args = append(args, libraryToday())
	if status := strings.TrimSpace(q.Get("status")); status != "" {
		sqlText += " WHERE status=?"
		args = append(args, status)
	}
	limit := 50
	if n, err := strconv.Atoi(q.Get("limit")); err == nil && n > 0 && n <= 100 {
		limit = n
	}
	offset := 0
	if cursor := q.Get("cursor"); cursor != "" {
		n, err := strconv.Atoi(cursor)
		if err != nil || n < 0 {
			WriteJSON(w, 400, map[string]string{"detail": "分页位置无效"})
			return
		}
		offset = n
	}
	sqlText += " ORDER BY present DESC,updated_at DESC,id LIMIT ? OFFSET ?"
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), sqlText, append(args, limit, offset)...)
	if err != nil {
		libraryReadError(w)
		return
	}
	defer rows.Close()
	total := 0
	for rows.Next() {
		item, err := readLibrarySummary(rows, &total)
		if err != nil {
			libraryReadError(w)
			return
		}
		items = append(items, item)
	}
	if rows.Err() != nil {
		libraryReadError(w)
		return
	}
	var next any
	if total-offset > len(items) {
		next = strconv.Itoa(offset + len(items))
	}
	WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": next, "total": total})
}
func libraryReadError(w http.ResponseWriter) {
	WriteJSON(w, 500, map[string]string{"detail": "媒体库记录读取失败"})
}

type librarySubScope struct {
	SubscriptionID string `json:"subscriptionId"`
	Title          string `json:"title"`
	Season         *int   `json:"season"`
	StartEpisode   int    `json:"startEpisode"`
}

func scopesForWork(ctx context.Context, tx *sql.Tx, id, title string) ([]librarySubScope, []librarySubScope, error) {
	scopes := []librarySubScope{}
	active := []librarySubScope{}
	rows, err := tx.QueryContext(ctx, `SELECT id,season_number,status,`+scopeStartSQL+` FROM subscription s WHERE work_id=? AND status IN ('paused','active','completed') ORDER BY id`, id)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	for rows.Next() {
		sc := librarySubScope{Title: title}
		var status string
		if err := rows.Scan(&sc.SubscriptionID, &sc.Season, &status, &sc.StartEpisode); err != nil {
			return nil, nil, err
		}
		scopes = append(scopes, sc)
		if status == "active" {
			active = append(active, sc)
		}
	}
	return scopes, active, rows.Err()
}
func (s *Server) handleV6LibraryDetail(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, 404, map[string]string{"detail": "媒体项目不存在"})
		return
	}
	ctx := r.Context()
	tx, err := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		libraryReadError(w)
		return
	}
	defer tx.Rollback()
	cte := libraryReadCTE("w.id=?")
	today := libraryToday()
	item, err := readLibrarySummary(tx.QueryRowContext(ctx, cte+`SELECT `+librarySummaryCols+` FROM summaries`, id, today))
	if errors.Is(err, sql.ErrNoRows) {
		WriteJSON(w, 404, map[string]string{"detail": "媒体项目不存在"})
		return
	}
	if err != nil {
		libraryReadError(w)
		return
	}
	scopes, gaps, err := scopesForWork(ctx, tx, id, item["title"].(string))
	if err != nil {
		libraryReadError(w)
		return
	}
	rows, err := tx.QueryContext(ctx, cte+`SELECT season_number,episode_number,title,air_date,air_state,present FROM episode_facts ORDER BY season_number,episode_number`, id, today)
	if err != nil {
		libraryReadError(w)
		return
	}
	defer rows.Close()
	episodes := make([]map[string]any, 0)
	var latestSeason, latestEp any
	for rows.Next() {
		var sn, en int
		var title, date, air string
		var present bool
		if err := rows.Scan(&sn, &en, &title, &date, &air, &present); err != nil {
			libraryReadError(w)
			return
		}
		status := "not_in_library"
		if present {
			status = "completed"
			if sn > 0 || en > 0 {
				latestSeason = sn
				latestEp = en
			}
		} else if air == "scheduled" {
			status = "not_aired"
		} else if air == "unknown" {
			status = "air_date_unknown"
		}
		episodes = append(episodes, map[string]any{"season": sn, "episode": en, "title": title, "airDate": emptyToNil(date), "airState": air, "aired": air == "due", "status": status, "taskId": nil})
	}
	if rows.Err() != nil {
		libraryReadError(w)
		return
	}
	item["gapScopes"] = gaps
	item["subscriptionScopes"] = scopes
	item["episodes"] = episodes
	item["latestEpisodeSeason"] = latestSeason
	item["latestEpisodeNumber"] = latestEp
	item["activeTaskCount"] = 0
	item["prewarm"] = map[string]any{"status": "untracked", "lastCompletedAt": nil, "resultCount": 0}
	WriteJSON(w, 200, item)
}
