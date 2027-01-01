package tmdb

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Stable probe errors never include the request URL (which contains the API key)
// or an upstream body. Callers may present a safe, specific result.
var (
	ErrAuthRejected    = errors.New("tmdb authentication rejected")
	ErrInvalidResponse = errors.New("tmdb invalid response")
	ErrUnavailable     = errors.New("tmdb service unavailable")
	ErrRateLimited     = errors.New("tmdb rate limited")
	ErrChallenge       = errors.New("tmdb provider challenge requires review")
)

// HTTPStatusError retains a non-auth/non-rate status without the request
// path, query, upstream body or response headers.
type HTTPStatusError struct{ Code int }

func (e *HTTPStatusError) Error() string { return fmt.Sprintf("tmdb returned HTTP %d", e.Code) }
func (e *HTTPStatusError) Unwrap() error { return ErrUnavailable }

// Transport errors may contain the complete URL (including api_key), a
// self-hosted address, proxy credentials or a remote body. Never wrap them.
func requestFailure(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return fmt.Errorf("%w: %w", ErrUnavailable, err)
	}
	return ErrUnavailable
}

// Config configures the TMDB v3 HTTP client.
type Config struct {
	APIKey     string
	BaseURL    string // optional override
	Language   string // defaults to zh-CN
	HTTPClient *http.Client
}

type SearchResult struct {
	ID            int      `json:"id"`
	Title         string   `json:"title"`
	OriginalTitle string   `json:"original_title"`
	FirstAirDate  string   `json:"first_air_date,omitempty"`
	ReleaseDate   string   `json:"release_date,omitempty"`
	PosterPath    string   `json:"poster_path,omitempty"`
	OriginCountry []string `json:"origin_country,omitempty"`
}

type SeasonSummary struct {
	ID           int    `json:"id"`
	SeasonNumber int    `json:"season_number"`
	EpisodeCount int    `json:"episode_count"`
	Name         string `json:"name"`
	AirDate      string `json:"air_date,omitempty"`
}

type EpisodeSummary struct {
	SeasonNumber  int    `json:"season_number"`
	EpisodeNumber int    `json:"episode_number"`
	Name          string `json:"name"`
	AirDate       string `json:"air_date,omitempty"`
	Runtime       int    `json:"runtime,omitempty"`
}

type TVDetails struct {
	ID           int             `json:"id"`
	Name         string          `json:"name"`
	OriginalName string          `json:"original_name"`
	EnglishTitle string          `json:"english_title,omitempty"`
	Status       string          `json:"status"`
	FirstAirDate string          `json:"first_air_date"`
	PosterPath   string          `json:"poster_path"`
	Overview     string          `json:"overview"`
	Rating       float64         `json:"rating,omitempty"`
	Genres       []string        `json:"genres,omitempty"`
	Seasons      []SeasonSummary `json:"seasons"`
	SnapshotHash string          `json:"snapshot_hash"`
}

type MovieDetails struct {
	ID            int      `json:"id"`
	Title         string   `json:"title"`
	OriginalTitle string   `json:"original_title"`
	Status        string   `json:"status"`
	ReleaseDate   string   `json:"release_date"`
	PosterPath    string   `json:"poster_path"`
	Overview      string   `json:"overview"`
	Runtime       int      `json:"runtime,omitempty"`
	Rating        float64  `json:"rating,omitempty"`
	Genres        []string `json:"genres,omitempty"`
}

type EpisodeGroup struct {
	ID           string `json:"id"`
	Name         string `json:"name"`
	Type         int    `json:"type"`
	GroupCount   int    `json:"group_count"`
	EpisodeCount int    `json:"episode_count"`
}

type cacheEntry[T any] struct {
	val       T
	expiresAt time.Time
}

type Client struct {
	cfg        Config
	http       *http.Client
	mu         sync.RWMutex
	tvCache    map[int]cacheEntry[TVDetails]
	movieCache map[int]cacheEntry[MovieDetails]
}

func NewClient(cfg Config) *Client {
	if cfg.BaseURL == "" {
		cfg.BaseURL = "https" + "://api.themoviedb.org/3"
	}
	cfg.BaseURL = strings.TrimRight(cfg.BaseURL, "/")
	if cfg.Language == "" {
		cfg.Language = "zh-CN"
	}
	hc := cfg.HTTPClient
	if hc == nil {
		hc = &http.Client{Timeout: 15 * time.Second}
	}
	return &Client{
		cfg:        cfg,
		http:       hc,
		tvCache:    make(map[int]cacheEntry[TVDetails]),
		movieCache: make(map[int]cacheEntry[MovieDetails]),
	}
}

// Configured reports whether a request has an explicit credential.
func (c *Client) Configured() bool { return c != nil && strings.TrimSpace(c.cfg.APIKey) != "" }

func (c *Client) BaseURL() string {
	if c == nil {
		return ""
	}
	return c.cfg.BaseURL
}

func (c *Client) getJSON(ctx context.Context, path string, params url.Values) ([]byte, error) {
	if params == nil {
		params = url.Values{}
	}
	params.Set("api_key", c.cfg.APIKey)
	if params.Get("language") == "" {
		params.Set("language", c.cfg.Language)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.cfg.BaseURL+path+"?"+params.Encode(), nil)
	if err != nil {
		return nil, requestFailure(ctx)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, requestFailure(ctx)
	}
	defer resp.Body.Close()
	// Cloudflare can return an HTML challenge with HTTP 200 or 403. Never
	// mistake an explicitly signalled challenge for invalid metadata or auth.
	if strings.EqualFold(strings.TrimSpace(resp.Header.Get("Cf-Mitigated")), "challenge") {
		return nil, ErrChallenge
	}
	switch resp.StatusCode {
	case http.StatusOK:
	case http.StatusUnauthorized, http.StatusForbidden:
		return nil, ErrAuthRejected
	case http.StatusMethodNotAllowed:
		return nil, &EndpointCooldownError{Until: retryUntil(resp.Header.Get("Retry-After"), time.Now())}
	case http.StatusTooManyRequests:
		return nil, rateLimit(resp.Header.Get("Retry-After"), time.Now())
	default:
		return nil, &HTTPStatusError{Code: resp.StatusCode}
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, requestFailure(ctx)
	}
	return raw, nil
}

func (c *Client) SearchTV(ctx context.Context, query string, year int) ([]SearchResult, error) {
	params := url.Values{"query": {query}}
	if year > 0 {
		params.Set("first_air_date_year", strconv.Itoa(year))
	}
	raw, err := c.getJSON(ctx, "/search/tv", params)
	if err != nil {
		return nil, err
	}
	var payload struct {
		Results []struct {
			ID            int      `json:"id"`
			Name          string   `json:"name"`
			OriginalName  string   `json:"original_name"`
			FirstAirDate  string   `json:"first_air_date"`
			PosterPath    string   `json:"poster_path"`
			OriginCountry []string `json:"origin_country"`
		} `json:"results"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, ErrInvalidResponse
	}
	out := make([]SearchResult, 0, len(payload.Results))
	for _, r := range payload.Results {
		out = append(out, SearchResult{
			ID:            r.ID,
			Title:         r.Name,
			OriginalTitle: r.OriginalName,
			FirstAirDate:  r.FirstAirDate,
			PosterPath:    r.PosterPath,
			OriginCountry: r.OriginCountry,
		})
	}
	return out, nil
}

func (c *Client) TVDetails(ctx context.Context, tmdbID int, force bool) (TVDetails, error) {
	if !force {
		c.mu.RLock()
		if entry, ok := c.tvCache[tmdbID]; ok && time.Now().Before(entry.expiresAt) {
			c.mu.RUnlock()
			return entry.val, nil
		}
		c.mu.RUnlock()
	}

	params := url.Values{"append_to_response": {"translations"}}
	raw, err := c.getJSON(ctx, fmt.Sprintf("/tv/%d", tmdbID), params)
	if err != nil {
		return TVDetails{}, err
	}
	var payload struct {
		ID           int     `json:"id"`
		Name         string  `json:"name"`
		OriginalName string  `json:"original_name"`
		Status       string  `json:"status"`
		FirstAirDate string  `json:"first_air_date"`
		PosterPath   string  `json:"poster_path"`
		Overview     string  `json:"overview"`
		VoteAverage  float64 `json:"vote_average"`
		Genres       []struct {
			Name string `json:"name"`
		} `json:"genres"`
		Seasons      []SeasonSummary `json:"seasons"`
		Translations struct {
			Translations []struct {
				ISO6391  string `json:"iso_639_1"`
				ISO31661 string `json:"iso_3166_1"`
				Data     struct {
					Name string `json:"name"`
				} `json:"data"`
			} `json:"translations"`
		} `json:"translations"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil || tmdbID <= 0 || payload.ID != tmdbID {
		return TVDetails{}, ErrInvalidResponse
	}
	sum := sha256.Sum256(raw)
	english := ""
	for _, tr := range payload.Translations.Translations {
		if tr.ISO6391 == "en" && strings.TrimSpace(tr.Data.Name) != "" {
			if tr.ISO31661 == "US" {
				english = strings.TrimSpace(tr.Data.Name)
				break
			}
			if english == "" {
				english = strings.TrimSpace(tr.Data.Name)
			}
		}
	}
	genres := make([]string, 0, len(payload.Genres))
	for _, g := range payload.Genres {
		if strings.TrimSpace(g.Name) != "" {
			genres = append(genres, strings.TrimSpace(g.Name))
		}
	}
	seasons := payload.Seasons
	if seasons == nil {
		seasons = make([]SeasonSummary, 0)
	}
	details := TVDetails{
		ID:           payload.ID,
		Name:         payload.Name,
		OriginalName: payload.OriginalName,
		EnglishTitle: english,
		Status:       payload.Status,
		FirstAirDate: payload.FirstAirDate,
		PosterPath:   payload.PosterPath,
		Overview:     payload.Overview,
		Rating:       payload.VoteAverage,
		Genres:       genres,
		Seasons:      seasons,
		SnapshotHash: hex.EncodeToString(sum[:]),
	}
	c.mu.Lock()
	c.tvCache[tmdbID] = cacheEntry[TVDetails]{val: details, expiresAt: time.Now().Add(30 * time.Minute)}
	c.mu.Unlock()
	return details, nil
}

func (c *Client) SearchMovie(ctx context.Context, query string, year int) ([]SearchResult, error) {
	params := url.Values{"query": {query}}
	if year > 0 {
		params.Set("year", strconv.Itoa(year))
	}
	raw, err := c.getJSON(ctx, "/search/movie", params)
	if err != nil {
		return nil, err
	}
	var payload struct {
		Results []struct {
			ID            int    `json:"id"`
			Title         string `json:"title"`
			OriginalTitle string `json:"original_title"`
			ReleaseDate   string `json:"release_date"`
			PosterPath    string `json:"poster_path"`
		} `json:"results"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, ErrInvalidResponse
	}
	out := make([]SearchResult, 0, len(payload.Results))
	for _, r := range payload.Results {
		out = append(out, SearchResult{
			ID:            r.ID,
			Title:         r.Title,
			OriginalTitle: r.OriginalTitle,
			ReleaseDate:   r.ReleaseDate,
			PosterPath:    r.PosterPath,
		})
	}
	return out, nil
}

func (c *Client) MovieDetails(ctx context.Context, tmdbID int, force bool) (MovieDetails, error) {
	if !force {
		c.mu.RLock()
		if entry, ok := c.movieCache[tmdbID]; ok && time.Now().Before(entry.expiresAt) {
			c.mu.RUnlock()
			return entry.val, nil
		}
		c.mu.RUnlock()
	}
	raw, err := c.getJSON(ctx, fmt.Sprintf("/movie/%d", tmdbID), nil)
	if err != nil {
		return MovieDetails{}, err
	}
	var payload struct {
		ID            int     `json:"id"`
		Title         string  `json:"title"`
		OriginalTitle string  `json:"original_title"`
		Status        string  `json:"status"`
		ReleaseDate   string  `json:"release_date"`
		PosterPath    string  `json:"poster_path"`
		Overview      string  `json:"overview"`
		Runtime       int     `json:"runtime"`
		VoteAverage   float64 `json:"vote_average"`
		Genres        []struct {
			Name string `json:"name"`
		} `json:"genres"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return MovieDetails{}, ErrInvalidResponse
	}
	genres := make([]string, 0, len(payload.Genres))
	for _, g := range payload.Genres {
		if strings.TrimSpace(g.Name) != "" {
			genres = append(genres, strings.TrimSpace(g.Name))
		}
	}
	details := MovieDetails{
		ID:            payload.ID,
		Title:         payload.Title,
		OriginalTitle: payload.OriginalTitle,
		Status:        payload.Status,
		ReleaseDate:   payload.ReleaseDate,
		PosterPath:    payload.PosterPath,
		Overview:      payload.Overview,
		Runtime:       payload.Runtime,
		Rating:        payload.VoteAverage,
		Genres:        genres,
	}
	c.mu.Lock()
	c.movieCache[tmdbID] = cacheEntry[MovieDetails]{val: details, expiresAt: time.Now().Add(30 * time.Minute)}
	c.mu.Unlock()
	return details, nil
}

func (c *Client) EpisodeGroups(ctx context.Context, tmdbID int) ([]EpisodeGroup, error) {
	raw, err := c.getJSON(ctx, fmt.Sprintf("/tv/%d/episode_groups", tmdbID), nil)
	if err != nil {
		return nil, err
	}
	var payload struct {
		Results []EpisodeGroup `json:"results"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, ErrInvalidResponse
	}
	if payload.Results == nil {
		return make([]EpisodeGroup, 0), nil
	}
	return payload.Results, nil
}

func (c *Client) TVSeasonEpisodes(ctx context.Context, tmdbID, seasonNumber int) ([]EpisodeSummary, error) {
	raw, err := c.getJSON(ctx, fmt.Sprintf("/tv/%d/season/%d", tmdbID, seasonNumber), nil)
	if err != nil {
		return nil, err
	}
	var payload struct {
		Episodes []EpisodeSummary `json:"episodes"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, ErrInvalidResponse
	}
	if payload.Episodes == nil {
		return make([]EpisodeSummary, 0), nil
	}
	return payload.Episodes, nil
}

// Ping verifies the documented /configuration shape instead of accepting
// HTML login pages, reverse-proxy landing pages or arbitrary HTTP 200 JSON.
// https://developer.themoviedb.org/reference/configuration-details
func (c *Client) Ping(ctx context.Context) error {
	raw, err := c.getJSON(ctx, "/configuration", nil)
	if err != nil {
		if errors.Is(err, ErrAuthRejected) || errors.Is(err, ErrRateLimited) {
			return err
		}
		return ErrUnavailable
	}
	var payload struct {
		Success    *bool `json:"success"`
		StatusCode *int  `json:"status_code"`
		Images     *struct {
			BaseURL       string   `json:"base_url"`
			SecureBaseURL string   `json:"secure_base_url"`
			PosterSizes   []string `json:"poster_sizes"`
		} `json:"images"`
	}
	if json.Unmarshal(raw, &payload) != nil {
		return ErrInvalidResponse
	}
	if payload.StatusCode != nil && *payload.StatusCode != 1 {
		// TMDB documents authentication failure codes independently of HTTP.
		switch *payload.StatusCode {
		case 3, 7, 10, 14, 16, 17, 30, 31, 32, 33, 35, 36, 38, 39, 45:
			return ErrAuthRejected
		case 25:
			return ErrRateLimited
		default:
			return ErrUnavailable
		}
	}
	if payload.Success != nil && !*payload.Success {
		return ErrUnavailable
	}
	if payload.Images == nil ||
		(!imageBaseURL(payload.Images.BaseURL) && !imageBaseURL(payload.Images.SecureBaseURL)) ||
		len(payload.Images.PosterSizes) == 0 {
		return ErrInvalidResponse
	}
	for _, size := range payload.Images.PosterSizes {
		if strings.TrimSpace(size) == "" {
			return ErrInvalidResponse
		}
	}
	return nil
}

func imageBaseURL(value string) bool {
	u, err := url.Parse(value)
	return err == nil && u.Hostname() != "" && u.User == nil &&
		(u.Scheme == "http" || u.Scheme == "https")
}
