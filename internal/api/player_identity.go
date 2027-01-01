package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

var playerNumber = regexp.MustCompile(`^(0|[1-9][0-9]{0,18})$`)
var playerYear = regexp.MustCompile(`^[0-9]{4}$`)

type playerIdentity struct {
	ID     int64
	Kind   string
	Season *int64
	Title  string
	Year   *string
}

func playerInt(v json.RawMessage, zero bool) (int64, error) {
	if len(v) == 0 {
		return 0, errPlayerInput
	}
	raw := string(v)
	if strings.HasPrefix(raw, "\"") {
		if err := json.Unmarshal(v, &raw); err != nil {
			return 0, errPlayerInput
		}
	}
	if !playerNumber.MatchString(raw) {
		return 0, errPlayerInput
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || (!zero && n == 0) {
		return 0, errPlayerInput
	}
	return n, nil
}
func parsePlayerCreate(raw map[string]json.RawMessage) (playerIdentity, error) {
	for k := range raw {
		switch k {
		case "media_source", "media_id", "tmdbid", "name", "type", "year", "season":
		default:
			return playerIdentity{}, errPlayerInput
		}
	}
	var i playerIdentity
	var src, kind string
	if json.Unmarshal(raw["media_source"], &src) != nil || src != "themoviedb" || json.Unmarshal(raw["type"], &kind) != nil || json.Unmarshal(raw["name"], &i.Title) != nil {
		return i, errPlayerInput
	}
	i.Title = strings.TrimSpace(i.Title)
	if i.Title == "" || len(i.Title) > 500 {
		return i, errPlayerInput
	}
	var err error
	if i.ID, err = playerInt(raw["media_id"], false); err != nil {
		return i, err
	}
	if v, ok := raw["tmdbid"]; ok {
		n, e := playerInt(v, false)
		if e != nil || n != i.ID {
			return i, errPlayerInput
		}
	}
	switch kind {
	case "电影":
		i.Kind = "movie"
		if v, ok := raw["season"]; ok && string(v) != "null" {
			return i, errPlayerInput
		}
	case "电视剧":
		i.Kind = "tv"
		n, e := playerInt(raw["season"], true)
		if e != nil {
			return i, e
		}
		i.Season = &n
	default:
		return i, errPlayerInput
	}
	if v, ok := raw["year"]; ok && string(v) != "null" {
		var year string
		if json.Unmarshal(v, &year) != nil || !playerYear.MatchString(year) {
			return i, errPlayerInput
		}
		i.Year = &year
	}
	return i, nil
}

type playerScope struct {
	work, kind string
	season     *int64
	known      bool
}

func playerSeasonEqual(a, b *int64) bool {
	return a == nil && b == nil || a != nil && b != nil && *a == *b
}
func nullSeason(v *int64) any {
	if v == nil {
		return nil
	}
	return *v
}

// Only trusted local active anchors may map a non-primary ID. Never infer
// that a whole alias season equals the canonical season from one redirect.
func resolvePlayerScope(ctx context.Context, q playerQuery, i playerIdentity) (playerScope, error) {
	var scope playerScope
	type match struct {
		work, kind string
		mapped     sql.NullInt64
		alias      bool
		anchor     string
	}
	matches := []match{}
	rows, err := q.QueryContext(ctx, `SELECT id,media_type,NULL,0,'' FROM media_work WHERE primary_tmdb_id=?
 UNION ALL SELECT w.id,w.media_type,a.mapped_season,1,a.id FROM work_external_anchor a JOIN media_work w ON w.id=a.primary_work_id WHERE a.provider='tmdb_alias' AND a.external_id=? AND a.state='active'`, i.ID, strconv.FormatInt(i.ID, 10))
	if err != nil {
		return scope, err
	}
	for rows.Next() {
		var m match
		if err = rows.Scan(&m.work, &m.kind, &m.mapped, &m.alias, &m.anchor); err != nil {
			rows.Close()
			return scope, err
		}
		matches = append(matches, m)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return scope, err
	}
	if len(matches) > 1 {
		return scope, errPlayerConflict
	}
	if len(matches) == 0 {
		var blocked int
		err = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM work_external_anchor WHERE provider='tmdb_alias' AND external_id=?) OR EXISTS(SELECT 1 FROM tmdb_sibling WHERE sibling_tmdb_id=?)`, strconv.FormatInt(i.ID, 10), i.ID).Scan(&blocked)
		if err != nil {
			return scope, err
		}
		if blocked != 0 {
			return scope, errPlayerConflict
		}
		if i.Kind == "" {
			return scope, sql.ErrNoRows
		}
		if i.Season != nil && *i.Season == 0 {
			return scope, errPlayerConflict
		}
		return playerScope{fmt.Sprintf("%s:%d", i.Kind, i.ID), i.Kind, i.Season, false}, nil
	}
	m := matches[0]
	if i.Kind != "" && i.Kind != m.kind {
		return scope, errPlayerConflict
	}
	if m.kind == "tv" && i.Season == nil {
		return scope, errPlayerConflict
	}
	if m.kind == "movie" && i.Season != nil {
		return scope, errPlayerConflict
	}
	season := i.Season
	if m.alias {
		if m.kind != "tv" || season == nil || !m.mapped.Valid {
			return scope, errPlayerConflict
		}
		// Require explicit reviewed coordinates for this alias season and no
		// conflicting target seasons, plus coverage of all canonical local episodes.
		var matched, total, wrong, mappedRows int
		err = q.QueryRowContext(ctx, `SELECT COUNT(DISTINCT CASE WHEN e.work_id=? AND e.season_number=? THEN e.id END),
  COUNT(DISTINCT e.id),COALESCE(SUM(CASE WHEN e.work_id<>? OR e.season_number<>? THEN 1 ELSE 0 END),0),COUNT(*)
  FROM episode_redirect d JOIN media_episode e ON e.id=d.canonical_episode_id
  WHERE d.anchor_id=? AND d.alias_provider='tmdb_alias' AND d.alias_external_id=? AND d.alias_season=? AND d.state='active'`,
			m.work, m.mapped.Int64, m.work, m.mapped.Int64, m.anchor, strconv.FormatInt(i.ID, 10), *season).Scan(&matched, &total, &wrong, &mappedRows)
		if err != nil {
			return scope, err
		}
		var expected int
		if err = q.QueryRowContext(ctx, `SELECT count(*) FROM media_episode WHERE work_id=? AND season_number=?`, m.work, m.mapped.Int64).Scan(&expected); err != nil {
			return scope, err
		}
		if wrong != 0 || matched == 0 || matched != total || matched != expected || mappedRows != matched {
			return scope, errPlayerConflict
		}
		v := m.mapped.Int64
		season = &v
	}
	var count int
	if err = q.QueryRowContext(ctx, `SELECT count(*) FROM media_episode WHERE work_id=? AND season_number=?`, m.work, func() int64 {
		if season == nil {
			return 0
		}
		return *season
	}()).Scan(&count); err != nil {
		return scope, err
	}
	if m.kind == "tv" && *season == 0 && count == 0 {
		return scope, errPlayerConflict
	}
	return playerScope{m.work, m.kind, season, count > 0}, nil
}
func playerLookupScope(rKey string, query map[string][]string) (playerIdentity, error) {
	if !strings.HasPrefix(rKey, "tmdb:") {
		return playerIdentity{}, errPlayerInput
	}
	raw := strings.TrimPrefix(rKey, "tmdb:")
	if !playerNumber.MatchString(raw) {
		return playerIdentity{}, errPlayerInput
	}
	n, e := playerInt(json.RawMessage(raw), false)
	if e != nil {
		return playerIdentity{}, e
	}
	i := playerIdentity{ID: n}
	for k, vals := range query {
		if k != "season" || len(vals) != 1 {
			return i, errPlayerInput
		}
		if !playerNumber.MatchString(vals[0]) {
			return i, errPlayerInput
		}
		s, e := playerInt(json.RawMessage(vals[0]), true)
		if e != nil {
			return i, e
		}
		i.Season = &s
		i.Kind = "tv"
	}
	return i, nil
}
func playerScopeNotFound(err error) bool { return errors.Is(err, sql.ErrNoRows) }

// Legacy reads omit season. Resolve only among the requesting principal's
// visible declarations, never globally, so another person's subscriptions
// cannot change the presence/ambiguity response. Mutations still require
// explicit TV season.
func lookupPlayerUnscoped(ctx context.Context, q playerQuery, i playerIdentity, principal string) (*playerSubscription, error) {
	rows, e := q.QueryContext(ctx, playerSelect+` WHERE o.principal_id=? AND s.status!='archived' AND
   (w.primary_tmdb_id=? OR EXISTS(SELECT 1 FROM work_external_anchor a WHERE a.primary_work_id=w.id AND a.provider='tmdb_alias' AND a.external_id=? AND a.state='active' AND a.mapped_season IS s.season_number)) LIMIT 3`, principal, i.ID, strconv.FormatInt(i.ID, 10))
	if e != nil {
		return nil, e
	}
	var visible []playerSubscription
	for rows.Next() {
		p, e := scanPlayerSubscription(rows)
		if e != nil {
			rows.Close()
			return nil, e
		}
		visible = append(visible, p)
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return nil, e
	}
	if len(visible) == 0 {
		return nil, nil
	}
	if len(visible) != 1 {
		return nil, errPlayerConflict
	}
	p := visible[0]
	i.Kind = p.Kind
	if p.Kind == "tv" {
		if !p.Season.Valid {
			return nil, errPlayerConflict
		}
		season := p.Season.Int64
		if p.TMDB != i.ID {
			// Alias source season must itself be unique for this visible canonical
			// season. The ordinary full-coverage resolver then validates the mapping.
			ar, e := q.QueryContext(ctx, `SELECT DISTINCT d.alias_season FROM work_external_anchor a JOIN episode_redirect d ON d.anchor_id=a.id JOIN media_episode ep ON ep.id=d.canonical_episode_id
   WHERE a.primary_work_id=? AND a.provider='tmdb_alias' AND a.external_id=? AND a.state='active' AND a.mapped_season=? AND d.alias_provider='tmdb_alias' AND d.alias_external_id=a.external_id AND d.state='active' AND ep.work_id=a.primary_work_id AND ep.season_number=? LIMIT 2`, p.Work, strconv.FormatInt(i.ID, 10), p.Season.Int64, p.Season.Int64)
			if e != nil {
				return nil, e
			}
			var options []int64
			for ar.Next() {
				var n int64
				if e = ar.Scan(&n); e != nil {
					ar.Close()
					return nil, e
				}
				options = append(options, n)
			}
			e = ar.Err()
			ar.Close()
			if e != nil {
				return nil, e
			}
			if len(options) != 1 {
				return nil, errPlayerConflict
			}
			season = options[0]
		}
		i.Season = &season
	}
	scope, e := resolvePlayerScope(ctx, q, i)
	if e != nil {
		return nil, e
	}
	if scope.work != p.Work || !playerSeasonEqual(scope.season, func() *int64 {
		if !p.Season.Valid {
			return nil
		}
		return &p.Season.Int64
	}()) {
		return nil, errPlayerConflict
	}
	return &p, nil
}
