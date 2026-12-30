-- Read-only identity closure of unresolved historical remote evidence.
-- Original migration_episode_evidence rows are never rewritten. An exact
-- active TMDB association with a unique coordinate pair propagates its hold
-- in both directions, including chains. A missing/conflicting/withdrawn or
-- previously revised association is not proof that earlier remote evidence
-- disappeared: conservatively freeze its connected identity component.
CREATE VIEW IF NOT EXISTS historical_episode_protection AS
WITH RECURSIVE
 anchors AS (
  SELECT a.*,CASE WHEN a.provider='tmdb_alias' AND a.external_id<>''
   AND a.external_id NOT GLOB '*[^0-9]*' AND CAST(a.external_id AS INTEGER)>0
   THEN 'tv:'||CAST(a.external_id AS INTEGER) END alias_work
  FROM work_external_anchor a
 ),
 redirects AS (
  SELECT a.alias_work,a.primary_work_id,a.external_id,a.state anchor_state,a.revision,
    r.alias_provider,r.alias_external_id,r.alias_season,r.alias_episode,r.state redirect_state,
    n.work_id target_work,n.season_number target_season,n.episode_number target_episode,
    CASE WHEN r.alias_external_id<>'' AND r.alias_external_id NOT GLOB '*[^0-9]*'
      AND CAST(r.alias_external_id AS INTEGER)>0 THEN 'tv:'||CAST(r.alias_external_id AS INTEGER) END redirect_work
  FROM anchors a JOIN episode_redirect r ON r.anchor_id=a.id JOIN media_episode n ON n.id=r.canonical_episode_id
   WHERE a.provider='tmdb_alias' OR r.alias_provider='tmdb_alias'
 ),
 links_base(source_work,target_work,verified) AS (
  SELECT alias_work,primary_work_id,
    state='active' AND revision=1 AND alias_work='tv:'||external_id
  FROM anchors
  UNION ALL
  -- A malformed redirect may point outside its declared owner. Connect all
  -- implicated identities without accepting that relation as an exact pair.
  SELECT alias_work,target_work,0 FROM redirects WHERE target_work<>primary_work_id
  UNION ALL
  SELECT primary_work_id,target_work,0 FROM redirects WHERE target_work<>primary_work_id
  UNION ALL
  SELECT redirect_work,target_work,0 FROM redirects
    WHERE redirect_work IS NOT NULL AND (alias_work IS NULL OR redirect_work<>alias_work OR alias_provider<>'tmdb_alias')
  UNION ALL
  SELECT alias_work,primary_work_id,0 FROM redirects
    WHERE redirect_state<>'active' OR alias_provider<>'tmdb_alias' OR alias_external_id<>external_id
      OR target_work<>primary_work_id OR alias_season<=0 OR alias_episode<=0
      OR target_season<=0 OR target_episode<=0
 ),
 links_both(source_work,target_work,verified) AS (
  SELECT source_work,target_work,verified FROM links_base
  UNION ALL SELECT target_work,source_work,verified FROM links_base
 ),
 links AS (
  SELECT source_work,target_work,min(verified) verified FROM links_both
   WHERE source_work IS NOT NULL AND target_work IS NOT NULL AND source_work<>target_work
   GROUP BY source_work,target_work
 ),
 pair_base(source_work,source_season,source_episode,target_work,target_season,target_episode) AS (
  SELECT alias_work,alias_season,alias_episode,target_work,target_season,target_episode
  FROM redirects WHERE anchor_state='active' AND revision=1 AND redirect_state='active'
    AND alias_provider='tmdb_alias' AND alias_external_id=external_id
    AND alias_work='tv:'||external_id AND target_work=primary_work_id
    AND alias_season>0 AND alias_episode>0 AND target_season>0 AND target_episode>0
 ),
 pairs AS (
  SELECT * FROM pair_base UNION
  SELECT target_work,target_season,target_episode,source_work,source_season,source_episode FROM pair_base
 ),
 exact AS (
  SELECT p.* FROM pairs p WHERE NOT EXISTS(
   SELECT 1 FROM pairs q WHERE q.source_work=p.source_work AND q.source_season=p.source_season
     AND q.source_episode=p.source_episode AND q.target_work=p.target_work
     AND (q.target_season<>p.target_season OR q.target_episode<>p.target_episode))
  AND NOT EXISTS(
   SELECT 1 FROM pairs q WHERE q.target_work=p.target_work AND q.target_season=p.target_season
     AND q.target_episode=p.target_episode AND q.source_work=p.source_work
     AND (q.source_season<>p.source_season OR q.source_episode<>p.source_episode))
 ),
 held(work_id,season_number,episode_number) AS (
  SELECT work_id,season_number,episode_number FROM migration_episode_evidence WHERE hold=1
  UNION
  SELECT l.target_work,coalesce(e.target_season,0),coalesce(e.target_episode,0)
   FROM held h JOIN links l ON l.source_work=h.work_id
   LEFT JOIN exact e ON l.verified=1 AND e.source_work=h.work_id AND e.target_work=l.target_work
      AND e.source_season=h.season_number AND e.source_episode=h.episode_number
 )
SELECT work_id,season_number,episode_number FROM held;
