-- Read-only identity closure of unresolved historical remote evidence.
-- Original migration_episode_evidence rows are never rewritten. An exact
-- active TMDB association with a unique coordinate pair propagates its hold
-- in both directions, including chains. A missing/conflicting/withdrawn or
-- previously revised association is not proof that earlier remote evidence
-- disappeared: conservatively freeze its connected identity component.
-- Before an identity edit can discard an existing protected coordinate,
-- freeze that *effective* fact. No FK/cascade: former aliases/works may
-- disappear, while the old remote receipt remains unresolved. The evidence
-- is append-only and retains the association/redirect responsible.
CREATE TABLE IF NOT EXISTS historical_episode_hold_snapshot (
 work_id TEXT NOT NULL, season_number INTEGER NOT NULL CHECK(season_number>=0),
 episode_number INTEGER NOT NULL CHECK(episode_number>=0),
 entity_kind TEXT NOT NULL,
 entity_id TEXT NOT NULL,
 change_kind TEXT NOT NULL,
 captured_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 PRIMARY KEY(work_id,season_number,episode_number,entity_kind,entity_id,change_kind),
 CHECK((season_number=0 AND episode_number=0) OR (season_number>0 AND episode_number>0))
);
CREATE INDEX IF NOT EXISTS idx_historical_hold_snapshot_work ON historical_episode_hold_snapshot(work_id,season_number,episode_number);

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
  SELECT work_id,season_number,episode_number FROM historical_episode_hold_snapshot
  UNION
  SELECT l.target_work,coalesce(e.target_season,0),coalesce(e.target_episode,0)
   FROM held h JOIN links l ON l.source_work=h.work_id
   LEFT JOIN exact e ON l.verified=1 AND e.source_work=h.work_id AND e.target_work=l.target_work
      AND e.source_season=h.season_number AND e.source_episode=h.episode_number
 )
SELECT work_id,season_number,episode_number FROM held;

-- Resolve all work identities actually implicated in the OLD editable record,
-- including malformed cross-work redirects. Do not snapshot unrelated work.
CREATE VIEW IF NOT EXISTS historical_identity_edit_targets AS
WITH a AS (
 SELECT id,primary_work_id,CASE WHEN provider='tmdb_alias' AND external_id<>''
  AND external_id NOT GLOB '*[^0-9]*' AND CAST(external_id AS INTEGER)>0
  THEN 'tv:'||CAST(external_id AS INTEGER) END alias_work
 FROM work_external_anchor a0 WHERE a0.provider='tmdb_alias' OR EXISTS(SELECT 1 FROM episode_redirect r0 WHERE r0.anchor_id=a0.id AND r0.alias_provider='tmdb_alias')
), r AS (
 SELECT r.id,r.anchor_id,n.work_id target_work,CASE WHEN r.alias_provider='tmdb_alias'
  AND r.alias_external_id<>'' AND r.alias_external_id NOT GLOB '*[^0-9]*'
  AND CAST(r.alias_external_id AS INTEGER)>0 THEN 'tv:'||CAST(r.alias_external_id AS INTEGER) END alias_work
 FROM episode_redirect r JOIN a ON a.id=r.anchor_id LEFT JOIN media_episode n ON n.id=r.canonical_episode_id
)
SELECT 'anchor' entity_kind,a.id entity_id,a.primary_work_id work_id FROM a
UNION SELECT 'anchor',a.id,a.alias_work FROM a WHERE a.alias_work IS NOT NULL
UNION SELECT 'anchor',r.anchor_id,r.target_work FROM r WHERE r.target_work IS NOT NULL
UNION SELECT 'anchor',r.anchor_id,r.alias_work FROM r WHERE r.alias_work IS NOT NULL
UNION SELECT 'redirect',r.id,r.target_work FROM r WHERE r.target_work IS NOT NULL
UNION SELECT 'redirect',r.id,r.alias_work FROM r WHERE r.alias_work IS NOT NULL
UNION SELECT 'redirect',r.id,a.primary_work_id FROM r JOIN a ON a.id=r.anchor_id
UNION SELECT 'redirect',r.id,a.alias_work FROM r JOIN a ON a.id=r.anchor_id WHERE a.alias_work IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS preserve_history_before_anchor_remap
BEFORE UPDATE OF primary_work_id,external_id,provider,id ON work_external_anchor
WHEN OLD.primary_work_id IS NOT NEW.primary_work_id OR OLD.external_id IS NOT NEW.external_id
 OR OLD.provider IS NOT NEW.provider OR OLD.id IS NOT NEW.id
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'anchor',OLD.id,'remap'
 FROM historical_episode_protection h JOIN historical_identity_edit_targets t ON t.work_id=h.work_id
 WHERE t.entity_kind='anchor' AND t.entity_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS preserve_history_before_anchor_delete
BEFORE DELETE ON work_external_anchor
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'anchor',OLD.id,'delete'
 FROM historical_episode_protection h JOIN historical_identity_edit_targets t ON t.work_id=h.work_id
 WHERE t.entity_kind='anchor' AND t.entity_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS preserve_history_before_redirect_remap
BEFORE UPDATE OF canonical_episode_id,alias_season,alias_episode,alias_provider,alias_external_id,anchor_id,id ON episode_redirect
WHEN OLD.canonical_episode_id IS NOT NEW.canonical_episode_id OR OLD.alias_season IS NOT NEW.alias_season
 OR OLD.alias_episode IS NOT NEW.alias_episode OR OLD.alias_provider IS NOT NEW.alias_provider
 OR OLD.alias_external_id IS NOT NEW.alias_external_id OR OLD.anchor_id IS NOT NEW.anchor_id OR OLD.id IS NOT NEW.id
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'redirect',OLD.id,'remap'
 FROM historical_episode_protection h JOIN historical_identity_edit_targets t ON t.work_id=h.work_id
 WHERE t.entity_kind='redirect' AND t.entity_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS preserve_history_before_redirect_delete
BEFORE DELETE ON episode_redirect
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'redirect',OLD.id,'delete'
 FROM historical_episode_protection h JOIN historical_identity_edit_targets t ON t.work_id=h.work_id
 WHERE t.entity_kind='redirect' AND t.entity_id=OLD.id;
END;

-- The canonical media record can be deleted before a cascade reaches the
-- redirect. Capture its protection before that loss as well.
CREATE TRIGGER IF NOT EXISTS preserve_history_before_episode_delete
BEFORE DELETE ON media_episode
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'episode',OLD.id,'delete'
 FROM historical_episode_protection h WHERE h.work_id=OLD.work_id
 AND (h.season_number=0 OR (h.season_number=OLD.season_number AND h.episode_number=OLD.episode_number));
END;
CREATE TRIGGER IF NOT EXISTS preserve_history_before_episode_remap
BEFORE UPDATE OF work_id,season_number,episode_number ON media_episode
WHEN OLD.work_id IS NOT NEW.work_id OR OLD.season_number IS NOT NEW.season_number OR OLD.episode_number IS NOT NEW.episode_number
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'episode',OLD.id,'remap'
 FROM historical_episode_protection h WHERE h.work_id=OLD.work_id
 AND (h.season_number=0 OR (h.season_number=OLD.season_number AND h.episode_number=OLD.episode_number));
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT NEW.work_id,CASE WHEN NEW.season_number>0 AND NEW.episode_number>0 THEN NEW.season_number ELSE 0 END,
 CASE WHEN NEW.season_number>0 AND NEW.episode_number>0 THEN NEW.episode_number ELSE 0 END,'episode',OLD.id,'remap-target'
 WHERE EXISTS(SELECT 1 FROM historical_episode_protection h WHERE h.work_id=OLD.work_id
 AND (h.season_number=0 OR (h.season_number=OLD.season_number AND h.episode_number=OLD.episode_number)));
END;
CREATE TRIGGER IF NOT EXISTS preserve_history_before_work_delete
BEFORE DELETE ON media_work
BEGIN
 INSERT OR IGNORE INTO historical_episode_hold_snapshot(work_id,season_number,episode_number,entity_kind,entity_id,change_kind)
 SELECT h.work_id,h.season_number,h.episode_number,'work',OLD.id,'delete'
 FROM historical_episode_protection h WHERE h.work_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS historical_hold_snapshot_no_updates BEFORE UPDATE ON historical_episode_hold_snapshot
BEGIN SELECT RAISE(ABORT,'historical protection snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS historical_hold_snapshot_no_deletes BEFORE DELETE ON historical_episode_hold_snapshot
BEGIN SELECT RAISE(ABORT,'historical protection snapshots are immutable'); END;
