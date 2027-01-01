package api

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/tmdb"
	"automedia/internal/runtime/orchestrator"
)

// All expected season metadata is validated before a single write transaction.
// No partial success, guessed episode numbering, or new work on provider error.
func (s *Server) handleV6EpisodeIdentitySync(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || id < 1 {
		problem(w, 400, "无效的 TMDB ID")
		return
	}
	client := s.getTMDBClient()
	if client == nil || !client.Configured() {
		problem(w, 409, "请先配置 TMDB")
		return
	}
	if s.isShadowMode() {
		problem(w, 409, "当前模式只读，无法同步资料")
		return
	}
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		problem(w, 503, "存储未就绪")
		return
	}
	job := orchestrator.ManualJob{ID: "sync_" + randomHex(10), Kind: "episode_identity_sync", Key: fmt.Sprintf("identity_sync:%d", id), Guard: func(c context.Context, tx *sql.Tx) error {
		var pending bool
		err := tx.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM job_run WHERE job_kind='episode_identity_sync' AND dedupe_key=? AND status IN ('queued','running'))`, fmt.Sprintf("identity_sync:%d", id)).Scan(&pending)
		if err != nil {
			return err
		}
		if pending {
			return errors.New("已有资料同步进行中")
		}
		return nil
	}, Input: map[string]any{"tmdbId": id}, Run: func(c context.Context) (any, error) {
		return s.refreshIdentityMetadata(c, client, id)
	}}
	if err := s.orch.EnqueueManual(r.Context(), job); err != nil {
		problem(w, 503, "资料同步未能排队")
		return
	}
	WriteJSON(w, 202, map[string]any{"jobId": job.ID, "state": "queued", "deduplicated": false})
}

func (s *Server) refreshIdentityMetadata(ctx context.Context, client *tmdb.Client, id int) (any, error) {
	c, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	invalid := errors.New("TMDB 未返回完整的原生季集资料，未修改记录")
	d, err := client.TVDetails(c, id, true)
	if err != nil || d.ID != id || strings.TrimSpace(d.Name) == "" || len(d.Seasons) == 0 || len(d.Seasons) > 20 {
		return nil, invalid
	}
	episodes := []tmdb.EpisodeSummary{}
	seen := map[int]bool{}
	for _, sn := range d.Seasons {
		if sn.SeasonNumber < 0 || seen[sn.SeasonNumber] || sn.EpisodeCount < 0 || sn.EpisodeCount > 3000 {
			return nil, invalid
		}
		seen[sn.SeasonNumber] = true
		if sn.EpisodeCount == 0 {
			continue
		}
		eps, err := client.TVSeasonEpisodes(c, id, sn.SeasonNumber)
		if err != nil || len(eps) != sn.EpisodeCount {
			return nil, invalid
		}
		numbers := map[int]bool{}
		for _, ep := range eps {
			if ep.SeasonNumber != sn.SeasonNumber || ep.EpisodeNumber < 1 || ep.EpisodeNumber > 9999 || numbers[ep.EpisodeNumber] {
				return nil, invalid
			}
			numbers[ep.EpisodeNumber] = true
			if ep.AirDate != "" {
				if _, err := time.Parse(time.DateOnly, ep.AirDate); err != nil {
					return nil, invalid
				}
			}
		}
		episodes = append(episodes, eps...)
	}
	if len(episodes) == 0 {
		return nil, invalid
	}
	workID := fmt.Sprintf("tv:%d", id)
	now := time.Now().UTC().Format(time.RFC3339Nano)
	err = s.store.Core.Write(c, func(wctx context.Context, tx *sql.Tx) error {
		// Do not reinterpret a sibling/primary ID or replace an existing work.
		res, err := tx.ExecContext(wctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,original_title,year,airing_status,poster_path,updated_at)
  VALUES(?,'tv',?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
   title=excluded.title,original_title=coalesce(nullif(excluded.original_title,''),media_work.original_title),
   airing_status=coalesce(nullif(excluded.airing_status,''),media_work.airing_status),
   poster_path=coalesce(nullif(excluded.poster_path,''),media_work.poster_path),updated_at=excluded.updated_at
  WHERE media_work.primary_tmdb_id=excluded.primary_tmdb_id AND media_work.media_type='tv'`, workID, id, d.Name, d.OriginalName, yearFromDate(d.FirstAirDate), d.Status, d.PosterPath, now)
		if err != nil {
			return err
		}
		if n, e := res.RowsAffected(); e != nil || n != 1 {
			return invalid
		}
		for _, ep := range episodes {
			epID := fmt.Sprintf("%s:S%02dE%02d", workID, ep.SeasonNumber, ep.EpisodeNumber)
			// Existing aired/held identities and their episode IDs remain intact.
			_, err := tx.ExecContext(wctx, `INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date,title,runtime_minutes) VALUES(?,?,?,?,?,?,?)
    ON CONFLICT(work_id,season_number,episode_number) DO UPDATE SET
     air_date=CASE WHEN coalesce(media_episode.air_date,'')='' OR media_episode.air_date>? THEN coalesce(nullif(excluded.air_date,''),media_episode.air_date) ELSE media_episode.air_date END,
     title=coalesce(nullif(excluded.title,''),media_episode.title),
     runtime_minutes=CASE WHEN excluded.runtime_minutes>0 THEN excluded.runtime_minutes ELSE media_episode.runtime_minutes END`, epID, workID, ep.SeasonNumber, ep.EpisodeNumber, ep.AirDate, ep.Name, ep.Runtime, time.Now().UTC().Format(time.DateOnly))
			if err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return nil, errors.New("同步资料写入失败，未修改记录")
	}
	return map[string]any{"tmdbId": id, "workId": workID, "syncedCount": len(episodes), "summary": fmt.Sprintf("已同步 %d 集原生编号", len(episodes))}, nil
}
