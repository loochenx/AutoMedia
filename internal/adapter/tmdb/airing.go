package tmdb

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"time"
)

// RateLimitError exposes only the backoff, never URL, key or upstream body.
type RateLimitError struct{ Until time.Time }

func (e *RateLimitError) Error() string { return ErrRateLimited.Error() }
func (e *RateLimitError) Unwrap() error { return ErrRateLimited }
func rateLimit(header string, now time.Time) error {
	return &RateLimitError{Until: retryUntil(header, now)}
}

// A 405 is not proof of a challenge. Pause the endpoint independently.
type EndpointCooldownError struct{ Until time.Time }

func (e *EndpointCooldownError) Error() string { return "tmdb endpoint returned HTTP 405" }
func (e *EndpointCooldownError) Unwrap() error { return &HTTPStatusError{Code: 405} }
func retryUntil(header string, now time.Time) time.Time {
	until := now.Add(24 * time.Hour)
	if sec, e := strconv.ParseInt(header, 10, 32); e == nil && sec > 0 {
		until = now.Add(time.Duration(sec) * time.Second)
	} else if t, e := http.ParseTime(header); e == nil && t.After(now) {
		until = t
	}
	return until
}

type AiringEpisode struct {
	ID     int    `json:"id"`
	Show   int    `json:"show_id"`
	Season int    `json:"season_number"`
	Number int    `json:"episode_number"`
	Date   string `json:"air_date"`
	// Only the explicit catalog refresh uses these. Observation snapshots omit them.
	Name    string `json:"-"`
	Runtime int    `json:"-"`
}

// AiringManifest reads only season identities/counts, without translations or
// reading/writing the interactive TV details cache. A missing number must not
// default to season zero (specials); a missing count is not zero episodes.
func (c *Client) AiringManifest(ctx context.Context, id int) (TVDetails, error) {
	raw, err := c.getJSON(ctx, fmt.Sprintf("/tv/%d", id), nil)
	if err != nil {
		return TVDetails{}, err
	}
	var data struct {
		ID           int    `json:"id"`
		Name         string `json:"name"`
		Status       string `json:"status"`
		PosterPath   string `json:"poster_path"`
		FirstAirDate string `json:"first_air_date"`
		OriginalName string `json:"original_name"`
		Seasons      []struct {
			ID     int  `json:"id"`
			Number *int `json:"season_number"`
			Count  *int `json:"episode_count"`
		} `json:"seasons"`
	}
	if json.Unmarshal(raw, &data) != nil || id < 1 || data.ID != id || len(data.Seasons) == 0 || len(data.Seasons) > 256 {
		return TVDetails{}, ErrInvalidResponse
	}
	result := TVDetails{ID: id, Name: data.Name, Status: data.Status, PosterPath: data.PosterPath, FirstAirDate: data.FirstAirDate, OriginalName: data.OriginalName}
	for _, r := range data.Seasons {
		if r.ID < 1 || r.Number == nil || r.Count == nil {
			return TVDetails{}, ErrInvalidResponse
		}
		result.Seasons = append(result.Seasons, SeasonSummary{ID: r.ID, SeasonNumber: *r.Number, EpisodeCount: *r.Count})
	}
	return result, nil
}

// SeasonAiring rejects a season envelope for the wrong show/season, or a
// duplicate/missing identity. The tolerant browsing client stays unchanged.
func (c *Client) SeasonAiring(ctx context.Context, show, season, seasonID int) ([]AiringEpisode, error) {
	raw, err := c.getJSON(ctx, fmt.Sprintf("/tv/%d/season/%d", show, season), nil)
	if err != nil {
		return nil, err
	}
	var data struct {
		ID       int  `json:"id"`
		Show     *int `json:"show_id"`
		Season   *int `json:"season_number"`
		Episodes []struct {
			AiringEpisode
			Name           string `json:"name"`
			Runtime        int    `json:"runtime"`
			ExplicitSeason *int   `json:"season_number"`
		} `json:"episodes"`
	}
	if json.Unmarshal(raw, &data) != nil || seasonID < 1 || data.ID != seasonID || (data.Show != nil && *data.Show != show) || data.Season == nil || *data.Season != season || data.Episodes == nil || len(data.Episodes) > 4096 {
		return nil, ErrInvalidResponse
	}
	ids, nums := map[int]bool{}, map[int]bool{}
	out := make([]AiringEpisode, 0, len(data.Episodes))
	for _, wire := range data.Episodes {
		if wire.ExplicitSeason == nil {
			return nil, ErrInvalidResponse
		}
		v := wire.AiringEpisode
		v.Season = *wire.ExplicitSeason
		v.Name, v.Runtime = wire.Name, wire.Runtime
		if v.ID < 1 || v.Show != show || v.Season != season || v.Number < 1 || ids[v.ID] || nums[v.Number] {
			return nil, ErrInvalidResponse
		}
		ids[v.ID], nums[v.Number] = true, true
		out = append(out, v)
	}
	return out, nil
}
