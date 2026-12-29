package identity

import (
	"errors"
	"fmt"
)

type MediaType string

const (
	MediaTV    MediaType = "tv"
	MediaMovie MediaType = "movie"
)

type AnchorProvider string

const (
	ProviderTMDBAlias AnchorProvider = "tmdb_alias"
	ProviderDouban    AnchorProvider = "douban"
	ProviderBangumi   AnchorProvider = "bangumi"
	ProviderIMDB      AnchorProvider = "imdb"
)

type SiblingRole string

const (
	SiblingBlocked       SiblingRole = "blocked"
	SiblingDateRef       SiblingRole = "date_ref"
	SiblingPromotedAlias SiblingRole = "promoted_alias"
)

var (
	ErrRedirectCycle      = errors.New("episode redirect cycle detected")
	ErrSegmentOutOfBounds = errors.New("episode outside finite numbering segment")
	ErrSiblingBlocked     = errors.New("matched blocked sibling title")
)

// EpisodeCoord represents a concrete (Season, Episode) coordinate.
type EpisodeCoord struct {
	Season  int `json:"season"`
	Episode int `json:"episode"`
}

func CanonicalEpisodeID(workID string, coord EpisodeCoord) string {
	return fmt.Sprintf("%s:S%02dE%02d", workID, coord.Season, coord.Episode)
}

// ExternalAnchor binds a secondary TMDB ID, Douban subject, Bangumi subject, or IMDb ID
// to a primary work without ever mutating the primary delivery coordinate.
type ExternalAnchor struct {
	ID            string         `json:"id"`
	PrimaryWorkID string         `json:"primary_work_id"`
	Provider      AnchorProvider `json:"provider"`
	ExternalID    string         `json:"external_id"`
	Title         string         `json:"title"`
	Aliases       []string       `json:"aliases"`
	FirstAirDate  string         `json:"first_air_date"`
	EpisodeCount  *int           `json:"episode_count,omitempty"`
	MappedSeason  *int           `json:"mapped_season,omitempty"`
	Active        bool           `json:"active"`
}

// NumberingSegment defines a finite, reviewed episode range mapping.
// AutoMedia v7 strictly forbids unbounded linear offset extrapolation.
type NumberingSegment struct {
	ID            string `json:"id"`
	WorkID        string `json:"work_id"`
	SourceOrigin  string `json:"source_origin"`
	SourceSeason  *int   `json:"source_season,omitempty"`
	SourceEpStart int    `json:"source_ep_start"`
	SourceEpEnd   int    `json:"source_ep_end"`
	TargetSeason  int    `json:"target_season"`
	TargetEpStart int    `json:"target_ep_start"`
	Active        bool   `json:"active"`
}

// Resolve maps a source episode number strictly within [SourceEpStart, SourceEpEnd].
func (s NumberingSegment) Resolve(sourceSeason *int, sourceEpisode int) (EpisodeCoord, error) {
	if !s.Active {
		return EpisodeCoord{}, ErrSegmentOutOfBounds
	}
	if s.SourceSeason != nil {
		if sourceSeason == nil || *sourceSeason != *s.SourceSeason {
			return EpisodeCoord{}, ErrSegmentOutOfBounds
		}
	}
	if sourceEpisode < s.SourceEpStart || sourceEpisode > s.SourceEpEnd {
		return EpisodeCoord{}, ErrSegmentOutOfBounds
	}
	delta := sourceEpisode - s.SourceEpStart
	return EpisodeCoord{
		Season:  s.TargetSeason,
		Episode: s.TargetEpStart + delta,
	}, nil
}

// ResolveRedirect follows active episode_redirect edges to the canonical episode ID
// with deterministic cycle protection.
func ResolveRedirect(episodeID string, activeRedirects map[string]string) (string, error) {
	visited := make(map[string]struct{}, 4)
	curr := episodeID
	for {
		if _, seen := visited[curr]; seen || len(visited) >= 32 {
			return "", ErrRedirectCycle
		}
		visited[curr] = struct{}{}
		next, ok := activeRedirects[curr]
		if !ok || next == "" {
			return curr, nil
		}
		curr = next
	}
}
