package api

import (
	"context"
	"database/sql"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

var versionEpisodeKey = regexp.MustCompile("(?i)^S([0-9]{1,4})E([0-9]{1,5})$")

func ruleCoversVersion(ctx context.Context, q versionQuery, r persistedUpgradeRule, a grantAsset) (bool, string, error) {
	policy := r.Policy
	kind, _ := policy["kind"].(string)
	tmdbF, ok := policy["tmdbId"].(float64)
	if !ok || tmdbF != float64(int64(tmdbF)) || tmdbF <= 0 || kind != a.Kind {
		return false, "", nil
	}
	tmdb := int64(tmdbF)
	season, episode := a.Season, a.Episode
	evidence := "primary"
	if tmdb != int64(a.TMDB) {
		if kind != "tv" {
			return false, "", nil
		}
		// Only an active, unique and explicit alias redirect to this exact
		// canonical episode can make this rule apply. Never infer an offset
		// or treat mapped season metadata alone as an episode association.
		var anchors, primary int
		if e := q.QueryRowContext(ctx, `SELECT (SELECT count(*) FROM work_external_anchor WHERE provider='tmdb_alias' AND external_id=? AND state='active'),
      (SELECT count(*) FROM media_work WHERE primary_tmdb_id=?)`, strconv.FormatInt(tmdb, 10), tmdb).Scan(&anchors, &primary); e != nil {
			return false, "", e
		}
		rows, e := q.QueryContext(ctx, `SELECT a.id,a.revision,a.mapped_season,r.id,r.alias_season,r.alias_episode,r.updated_at
    FROM work_external_anchor a JOIN episode_redirect r ON r.anchor_id=a.id AND r.alias_provider='tmdb_alias' AND r.alias_external_id=a.external_id
    WHERE a.provider='tmdb_alias' AND a.external_id=? AND a.primary_work_id=? AND a.state='active' AND r.state='active' AND r.canonical_episode_id=?`, strconv.FormatInt(tmdb, 10), a.WorkID, a.EpisodeID)
		if e != nil {
			return false, "", e
		}
		n := 0
		var aid, rid, updated string
		var rev int
		var mapped sql.NullInt64
		for rows.Next() {
			n++
			if e = rows.Scan(&aid, &rev, &mapped, &rid, &season, &episode, &updated); e != nil {
				rows.Close()
				return false, "", e
			}
		}
		e = rows.Err()
		rows.Close()
		if e != nil {
			return false, "", e
		}
		if n == 0 {
			return false, "", nil
		}
		if n != 1 || anchors != 1 || primary != 0 || season < 0 || episode <= 0 || rev <= 0 || (mapped.Valid && mapped.Int64 != int64(a.Season)) {
			return false, "", errVersionRestore
		}
		var conflicting bool
		if e = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM episode_redirect WHERE alias_provider='tmdb_alias' AND alias_external_id=? AND alias_season=? AND alias_episode=? AND state='active' AND canonical_episode_id<>?)`, strconv.FormatInt(tmdb, 10), season, episode, a.EpisodeID).Scan(&conflicting); e != nil || conflicting {
			return false, "", errVersionRestore
		}
		evidence = grantDigest([]any{aid, rev, mapped, rid, season, episode, updated})
	} else {
		var conflict bool
		if e := q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM work_external_anchor WHERE provider='tmdb_alias' AND external_id=? AND state='active' AND primary_work_id<>?)`, strconv.FormatInt(tmdb, 10), a.WorkID).Scan(&conflict); e != nil || conflict {
			return false, "", errVersionRestore
		}
	}
	if scope := policy["season"]; scope != nil {
		v, ok := scope.(float64)
		if !ok || v != float64(int(v)) {
			return false, "", errVersionRestore
		}
		if kind != "tv" || int(v) != season {
			return false, "", nil
		}
	}
	if exclusions := policy["excludeEpisodes"]; exclusions != nil {
		values, ok := exclusions.([]any)
		if !ok {
			return false, "", errVersionRestore
		}
		if kind != "tv" && len(values) > 0 {
			return false, "", errVersionRestore
		}
		for _, v := range values {
			str, ok := v.(string)
			if !ok {
				return false, "", errVersionRestore
			}
			match := versionEpisodeKey.FindStringSubmatch(strings.TrimSpace(str))
			if len(match) != 3 {
				return false, "", errVersionRestore
			}
			ss, _ := strconv.Atoi(match[1])
			ee, _ := strconv.Atoi(match[2])
			if ee <= 0 {
				return false, "", errVersionRestore
			}
			if ss == season && ee == episode {
				return false, "", nil
			}
		}
	}
	return true, fmt.Sprintf("%s:S%dE%d", evidence, season, episode), nil
}
