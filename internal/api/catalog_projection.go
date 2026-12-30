package api

// catalogViews overlays historical dates for reads only. In particular, neither
// this relation nor these synthetic identifiers can enter the planner. Native
// conflicting/future dates take precedence. Multiple subscriptions do not
// multiply library rows. The original subscription instance and current scope
// both have to match before archived evidence can be displayed.
const catalogViews = `live_history AS (
 SELECT h.subscription_id,h.work_id,h.season_number,h.episode_number,min(h.title) title,CASE WHEN count(DISTINCT h.air_date)=1 THEN min(h.air_date) ELSE '' END air_date FROM migration_episode_evidence h JOIN subscription s ON s.id=h.subscription_id
 AND s.work_id=h.work_id AND am_creation_utc(s.created_at)=am_creation_utc(h.subscription_created) AND s.status='active'
 JOIN media_work canonical ON canonical.id=h.work_id AND canonical.media_type='tv' AND canonical.id='tv:'||canonical.primary_tmdb_id
 WHERE json_valid(s.quality_policy_json) AND NOT EXISTS(SELECT 1 FROM work_external_anchor a JOIN media_work w ON w.id=h.work_id WHERE a.provider='tmdb_alias' AND a.external_id=CAST(w.primary_tmdb_id AS text) AND a.primary_work_id!=w.id AND a.state='active') AND (s.season_number IS NULL OR s.season_number=h.season_number) AND h.episode_number>=` + scopeStartSQL + ` GROUP BY h.subscription_id,h.work_id,h.season_number,h.episode_number
 ), hist_coords AS (
 SELECT work_id,season_number,episode_number,min(title) title,
 CASE WHEN count(DISTINCT air_date)=1 THEN min(air_date) ELSE '' END air_date FROM live_history GROUP BY work_id,season_number,episode_number
 ), display_episodes AS (
 SELECT n.id,n.work_id,n.season_number,n.episode_number,n.title,coalesce(nullif(n.air_date,''),h.air_date,'') air_date,1 native_row
 FROM media_episode n LEFT JOIN hist_coords h USING(work_id,season_number,episode_number)
 UNION ALL
 SELECT printf('legacy-catalog:%s:S%02dE%02d',h.work_id,h.season_number,h.episode_number),
 h.work_id,h.season_number,h.episode_number,h.title,h.air_date,0 native_row FROM hist_coords h
 WHERE NOT EXISTS(SELECT 1 FROM media_episode n WHERE n.work_id=h.work_id AND n.season_number=h.season_number AND n.episode_number=h.episode_number)
 ), subscription_display_episodes AS (
 SELECT s.id subscription_id,n.id,n.work_id,n.season_number,n.episode_number,n.title,
   coalesce(nullif(base.air_date,''), h.air_date,'') air_date,n.native_row
 FROM subscription s JOIN display_episodes n ON n.work_id=s.work_id
 LEFT JOIN live_history h ON h.subscription_id=s.id AND h.work_id=n.work_id
  AND h.season_number=n.season_number AND h.episode_number=n.episode_number
 LEFT JOIN media_episode base ON base.id=n.id AND n.native_row=1
 WHERE n.native_row=1 OR h.subscription_id IS NOT NULL
 )`

const visibleToSub = `e.subscription_id=s.id`
