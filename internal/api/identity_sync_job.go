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
	"automedia/internal/runtime/airing"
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
	invalid := errors.New("原生季集资料缺失或冲突，未修改记录")
	protectedOnly := errors.New("全部分集受历史保护，未修改资料")
	// Resolve and freeze the local native/alias binding before contacting TMDB.
	// Check it again in the write transaction, not against a stale projection.
	reader, err := s.store.Core.ReadDB().BeginTx(c, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, errors.New("无法核对原生作品归属")
	}
	initial, err := readIdentitySyncBinding(c, reader, id)
	reader.Rollback()
	if err != nil {
		return nil, tmdbSyncBindingError
	}
	d, err := client.AiringManifest(c, id)
	if err != nil || d.ID != id || strings.TrimSpace(d.Name) == "" || len(d.Seasons) == 0 || len(d.Seasons) > 20 {
		return nil, invalid
	}
	episodes := []tmdb.AiringEpisode{}
	snapshots := map[int][]tmdb.AiringEpisode{}
	seenSeasons, seenSeasonIDs, seenEpisodeIDs := map[int]bool{}, map[int]bool{}, map[int]bool{}
	// A manifest season ID is part of the identity, not merely a label.
	for _, sn := range d.Seasons {
		if sn.ID < 1 || sn.SeasonNumber < 0 || seenSeasons[sn.SeasonNumber] || seenSeasonIDs[sn.ID] || sn.EpisodeCount < 0 || sn.EpisodeCount > 3000 {
			return nil, invalid
		}
		seenSeasons[sn.SeasonNumber], seenSeasonIDs[sn.ID] = true, true
		if sn.EpisodeCount == 0 {
			continue
		}
		eps, err := client.SeasonAiring(c, id, sn.SeasonNumber, sn.ID)
		if err != nil || len(eps) != sn.EpisodeCount {
			return nil, invalid
		}
		for _, ep := range eps {
			if seenEpisodeIDs[ep.ID] || ep.Number > 9999 {
				return nil, invalid
			}
			seenEpisodeIDs[ep.ID] = true
			if ep.Date != "" && !validIdentityDate(ep.Date) {
				return nil, invalid
			}
		}
		snapshots[sn.SeasonNumber] = eps
		episodes = append(episodes, eps...)
	}
	if len(episodes) == 0 {
		return nil, invalid
	}
	workID := fmt.Sprintf("tv:%d", id)
	nowTime := time.Now()
	now := nowTime.UTC().Format(time.RFC3339Nano)
	today := nowTime.UTC().Add(8 * time.Hour).Format(time.DateOnly)
	var synced, held int
	err = s.store.Core.Write(c, func(wctx context.Context, tx *sql.Tx) error {
		current, err := readIdentitySyncBinding(wctx, tx, id)
		if err != nil || current != initial {
			return tmdbSyncBindingError
		}
		if err := airing.ValidateManualIdentitySnapshot(wctx, tx, workID, id, snapshots, nowTime); err != nil {
			return err
		}
		// The historical hold view includes aliases and withdrawn relationships.
		// A held coordinate must not gain new catalog/date facts here.
		rows, err := tx.QueryContext(wctx, `SELECT season_number,episode_number FROM historical_episode_protection WHERE work_id=?`, workID)
		if err != nil {
			return err
		}
		protected := map[[2]int]bool{}
		for rows.Next() {
			var sn, en int
			if err := rows.Scan(&sn, &en); err != nil {
				rows.Close()
				return err
			}
			protected[[2]int{sn, en}] = true
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return err
		}
		rows.Close()
		existing := map[[2]int]string{}
		rows, err = tx.QueryContext(wctx, `SELECT season_number,episode_number,air_date FROM media_episode WHERE work_id=?`, workID)
		if err != nil {
			return err
		}
		for rows.Next() {
			var sn, en int
			var d string
			if err := rows.Scan(&sn, &en, &d); err != nil {
				rows.Close()
				return err
			}
			existing[[2]int{sn, en}] = d
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return err
		}
		rows.Close()
		for _, ep := range episodes {
			coordinate := [2]int{ep.Season, ep.Number}
			if protected[[2]int{0, 0}] || protected[coordinate] {
				held++
				continue
			}
			old := existing[coordinate]
			if old != "" && old != ep.Date && (!validIdentityDate(old) || old <= today || !validIdentityDate(ep.Date) || ep.Date <= today) {
				return invalid
			}
		}
		if held == len(episodes) {
			return protectedOnly
		}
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
			if protected[[2]int{0, 0}] || protected[[2]int{ep.Season, ep.Number}] {
				continue
			}
			epID := fmt.Sprintf("%s:S%02dE%02d", workID, ep.Season, ep.Number)
			// Local episode ID, history, and assets are never replaced. A
			// future re-schedule was explicitly validated above; aired dates
			// retain prior evidence rather than silently changing numbering.
			_, err := tx.ExecContext(wctx, `INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date,title,runtime_minutes) VALUES(?,?,?,?,?,?,NULLIF(max(?,0),0))
           ON CONFLICT(work_id,season_number,episode_number) DO UPDATE SET
           air_date=coalesce(nullif(excluded.air_date,''),media_episode.air_date),
           title=coalesce(nullif(excluded.title,''),media_episode.title),
           runtime_minutes=coalesce(excluded.runtime_minutes,media_episode.runtime_minutes)`, epID, workID, ep.Season, ep.Number, ep.Date, ep.Name, ep.Runtime)
			if err != nil {
				return err
			}
			synced++
		}
		return nil
	})
	if err != nil {
		switch {
		case errors.Is(err, tmdbSyncBindingError):
			return nil, tmdbSyncBindingError
		case errors.Is(err, invalid), errors.Is(err, tmdb.ErrInvalidResponse):
			return nil, invalid
		case errors.Is(err, protectedOnly):
			return map[string]any{"tmdbId": id, "syncedCount": 0, "protectedCount": held}, protectedOnly
		default:
			return nil, errors.New("同步资料写入失败，未修改记录")
		}
	}
	return map[string]any{"tmdbId": id, "workId": workID, "syncedCount": synced, "protectedCount": held, "summary": fmt.Sprintf("已同步 %d 集原生编号，保留 %d 集历史保护", synced, held)}, nil
}

func validIdentityDate(d string) bool {
	v, err := time.Parse(time.DateOnly, d)
	return err == nil && v.Year() > 0 && v.Format(time.DateOnly) == d
}
