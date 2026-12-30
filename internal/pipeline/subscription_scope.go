package pipeline

import "time"

// Shared read/plan scope; all queries must alias media_episode e and subscription s.
// Preserve the old namespace policy: a whole-series subscription excludes specials.
const ScopeStartSQL = `CASE WHEN json_valid(s.quality_policy_json) THEN MAX(1,CAST(COALESCE(json_extract(s.quality_policy_json,'$.start_episode'),json_extract(s.quality_policy_json,'$.startEpisode'),1) AS INTEGER)) ELSE 1 END`
const MatchesScopeSQL = `((s.season_number IS NULL AND e.season_number>0) OR s.season_number=e.season_number) AND e.episode_number >= ` + ScopeStartSQL
const ValidAirDateSQL = `(e.air_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(e.air_date,'+0 days')=e.air_date AND substr(e.air_date,1,4)!='0000')`

func SubscriptionToday() string { return time.Now().UTC().Add(8 * time.Hour).Format(time.DateOnly) }
