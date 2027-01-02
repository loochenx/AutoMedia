package api

import (
	"automedia/internal/runtime/orchestrator"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"
)

func (s *Server) cancelScan(w http.ResponseWriter, r *http.Request) {
	id := strings.TrimPrefix(r.PathValue("id"), "job:")
	err := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(c, `UPDATE job_run SET status='cancelled',updated_at=? WHERE id=? AND job_kind='pack_scan' AND status IN ('queued','running')`, time.Now().UTC().Format(time.RFC3339Nano), id)
		if err != nil {
			return err
		}
		if n, _ := res.RowsAffected(); n != 1 {
			return errors.New("任务已结束或不可取消")
		}
		return nil
	})
	if err != nil {
		problem(w, 409, "任务已结束或不可取消")
		return
	}
	WriteJSON(w, 200, map[string]string{"id": id, "state": "cancelled"})
}

func (s *Server) retryJob(w http.ResponseWriter, r *http.Request) {
	id := strings.TrimPrefix(r.PathValue("id"), "job:")
	var kind, raw string
	if s.isShadowMode() || s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT job_kind,payload_json FROM job_run WHERE id=? AND status='failed'`, id).Scan(&kind, &raw) != nil {
		problem(w, 409, "当前任务不可重试")
		return
	}
	var p struct{ SubscriptionID, URL, WorkID string }
	if json.Unmarshal([]byte(raw), &p) != nil {
		problem(w, 422, "原任务参数不完整")
		return
	}
	switch kind {
	case "pack_scan":
		j, err := s.scanJob(r.Context(), "pack_"+randomHex(12), id, p.SubscriptionID, p.URL)
		if err != nil {
			problem(w, 422, err.Error())
			return
		}
		if s.orch.EnqueueManual(r.Context(), j) != nil {
			problem(w, 503, "扫描未能排队")
			return
		}
		WriteJSON(w, 202, map[string]string{"id": j.ID, "jobId": j.ID, "state": "queued"})
	case "library_scrape":
		r.SetPathValue("id", p.WorkID)
		s.scrapeMedia(w, r)
	default:
		problem(w, 409, "请回到原操作核对范围，禁止直接重放")
	}
}

func (s *Server) scrapeMedia(w http.ResponseWriter, r *http.Request) {
	client := s.getTMDBClient()
	if s.isShadowMode() || client == nil {
		problem(w, 409, "需启用正常模式并配置 TMDB")
		return
	}
	id := r.PathValue("id")
	var kind string
	var tmdbID int
	if s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT media_type,primary_tmdb_id FROM media_work WHERE id=?", id).Scan(&kind, &tmdbID) != nil {
		problem(w, 404, "作品不存在")
		return
	}
	job := orchestrator.ManualJob{ID: "scrape_" + randomHex(10), Kind: "library_scrape", Input: map[string]string{"workId": id}, Run: func(c context.Context) (any, error) {
		var poster, status, original, firstDate string
		invalid := errors.New("TMDB 未返回对应作品，未修改资料")
		if kind == "tv" {
			d, err := client.TVDetails(c, tmdbID, true)
			if err != nil || d.ID != tmdbID {
				return nil, invalid
			}
			poster, status, original, firstDate = d.PosterPath, d.Status, d.OriginalName, d.FirstAirDate
			for _, season := range d.Seasons {
				if season.SeasonNumber < 1 || season.EpisodeCount <= 0 {
					continue
				}
				eps, sErr := client.SeasonAiring(c, tmdbID, season.SeasonNumber, season.ID)
				if sErr != nil {
					continue
				}
				_ = s.store.Core.Write(c, func(wctx context.Context, tx *sql.Tx) error {
					for _, ep := range eps {
						_, _ = tx.ExecContext(wctx, `
							UPDATE media_episode
							SET title = CASE WHEN title = '' AND ? != '' THEN ? ELSE title END,
							    air_date = CASE WHEN air_date = '' AND ? != '' THEN ? ELSE air_date END
							WHERE work_id = ? AND season_number = ? AND episode_number = ?
							  AND (title = '' OR air_date = '')
							  AND NOT EXISTS(SELECT 1 FROM media_asset WHERE work_id = media_episode.work_id AND episode_id = media_episode.id AND status = 'active')
							  AND NOT EXISTS(SELECT 1 FROM historical_episode_protection h WHERE h.work_id = media_episode.work_id AND (h.season_number = 0 OR (h.season_number = media_episode.season_number AND h.episode_number = media_episode.episode_number)))
						`, ep.Name, ep.Name, ep.Date, ep.Date, id, season.SeasonNumber, ep.Number)
					}
					return nil
				})
			}
		} else {
			d, err := client.MovieDetails(c, tmdbID, true)
			if err != nil || d.ID != tmdbID {
				return nil, invalid
			}
			poster, status, original, firstDate = d.PosterPath, d.Status, d.OriginalTitle, d.ReleaseDate
		}
		yearVal := yearFromDate(firstDate)
		if poster == "" && status == "" && original == "" && yearVal == nil {
			return nil, invalid
		}
		err := s.store.Core.Write(c, func(c context.Context, tx *sql.Tx) error {
			res, err := tx.ExecContext(c, `UPDATE media_work SET poster_path=coalesce(nullif(?,''),poster_path),airing_status=coalesce(nullif(?,''),airing_status),original_title=coalesce(nullif(?,''),original_title),year=coalesce(year,?),updated_at=? WHERE id=? AND primary_tmdb_id=? AND media_type=?`, poster, status, original, yearVal, time.Now().UTC().Format(time.RFC3339Nano), id, tmdbID, kind)
			if err != nil {
				return err
			}
			if n, _ := res.RowsAffected(); n != 1 {
				return invalid
			}
			return nil
		})
		if err != nil {
			return nil, errors.New("更新作品资料失败")
		}
		return map[string]any{"workId": id, "tmdbId": tmdbID, "summary": "作品资料已更新，保留原目录和文件名"}, nil
	}}
	if s.orch.EnqueueManual(r.Context(), job) != nil {
		problem(w, 503, "刮削未能排队")
		return
	}
	WriteJSON(w, 202, map[string]string{"id": job.ID, "jobId": job.ID, "state": "queued"})
}

func (s *Server) bindMedia(w http.ResponseWriter, r *http.Request) {
	var p struct {
		TMDBID, Season          int
		MediaKind, CoverageKind string
		Episodes                []int
	}
	if json.NewDecoder(r.Body).Decode(&p) != nil || p.TMDBID < 1 || p.Season < 0 || len(p.Episodes) > 500 {
		problem(w, 422, "请核对作品和季集范围")
		return
	}
	var work, title string
	if s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT id,title FROM media_work WHERE primary_tmdb_id=? AND media_type=?", p.TMDBID, p.MediaKind).Scan(&work, &title) != nil {
		problem(w, 422, "所选作品不存在")
		return
	}
	cov := ""
	if p.MediaKind == "tv" {
		if p.Season > 0 {
			cov = fmt.Sprintf("S%02d", p.Season)
		}
		for _, ep := range p.Episodes {
			if p.Season < 1 || ep < 1 || ep > 9999 {
				problem(w, 422, "请核对季集范围")
				return
			}
			cov += fmt.Sprintf("E%02d", ep)
		}
		if p.CoverageKind == "season_pack" && len(p.Episodes) == 0 {
			cov += " 全季"
		}
	}
	err := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(c, `UPDATE discovered_resource SET work_id=?,work_title=?,subscription_id='',coverage_label=?,matched=1,resolve_reason='manual_binding',updated_at=? WHERE id=? AND blocked=0`, work, title, cov, time.Now().UTC().Format(time.RFC3339Nano), r.PathValue("id"))
		if err != nil {
			return err
		}
		if n, _ := res.RowsAffected(); n != 1 {
			return errors.New("归类失败")
		}
		return nil
	})
	if err != nil {
		problem(w, 409, "资源不存在或已被拦截，未修改归类")
		return
	}
	WriteJSON(w, 200, map[string]string{"workId": work, "coverageLabel": cov})
}
