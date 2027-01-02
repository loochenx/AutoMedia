package pipeline

import "time"

// Shared read/plan scope; all queries must alias media_episode e and subscription s.
// Preserve the old namespace policy: a whole-series subscription excludes specials.
const ScopeStartSQL = `CASE WHEN json_valid(s.quality_policy_json) THEN MAX(1,CAST(COALESCE(json_extract(s.quality_policy_json,'$.start_episode'),json_extract(s.quality_policy_json,'$.startEpisode'),1) AS INTEGER)) ELSE 1 END`
const MatchesScopeSQL = `((s.season_number IS NULL AND e.season_number>0) OR s.season_number=e.season_number) AND e.episode_number >= ` + ScopeStartSQL
const ValidAirDateSQL = `(e.air_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(e.air_date,'+0 days')=e.air_date AND substr(e.air_date,1,4)!='0000')`

// EligibleAirDateSQL enforces YYYY-MM-DD <= today for TV episodes and dated movies,
// while allowing movie S00E00 rows whose release date is empty/unknown.
const EligibleAirDateSQL = `((e.work_id LIKE 'movie:%' AND trim(e.air_date)='') OR (` + ValidAirDateSQL + ` AND e.air_date<=?))`

func SubscriptionToday() string { return time.Now().UTC().Add(8 * time.Hour).Format(time.DateOnly) }

// Callers must alias the target episode as e. Never let a refreshed/native
// episode ID, another subscription, or a new job sidestep unresolved external
// history. The historical evidence is not itself permission for remote I/O.
const HistoricalHoldSQL = `EXISTS(SELECT 1 FROM historical_episode_protection h WHERE h.work_id=e.work_id AND (h.season_number=0 OR (h.season_number=e.season_number AND h.episode_number=e.episode_number)))`
