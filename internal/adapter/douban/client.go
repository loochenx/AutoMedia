package douban

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"automedia/internal/identity"
)

// Subject represents minimal Douban subject metadata used solely as an
// on-demand auxiliary external anchor (never bulk-crawled).
type Subject struct {
	ID            string   `json:"id"`
	Title         string   `json:"title"`
	OriginalTitle string   `json:"original_title,omitempty"`
	AKA           []string `json:"aka,omitempty"`
	Year          string   `json:"year,omitempty"`
	EpisodesCount int      `json:"episodes_count,omitempty"`
}

type cacheItem struct {
	subject   Subject
	notFound  bool
	expiresAt time.Time
}

// Client fetches Douban subject metadata on demand with strict local caching
// and polite rate-limiting to prevent anti-bot blocks.
type Client struct {
	baseURL string
	referer string
	http    *http.Client
	minGap  time.Duration
	mu      sync.Mutex
	lastReq time.Time
	cache   map[string]cacheItem
}

func NewClient(baseURL string, httpClient *http.Client) *Client {
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 12 * time.Second}
	}
	return &Client{
		baseURL: strings.TrimRight(baseURL, "/"),
		http:    httpClient,
		minGap:  1200 * time.Millisecond,
		cache:   make(map[string]cacheItem),
	}
}

// SetReferer configures an optional Referer header prefix for upstream requests.
func (c *Client) SetReferer(prefix string) {
	c.referer = strings.TrimRight(prefix, "/")
}

// LookupSubject fetches a Douban TV subject by numeric ID on demand and caches both hits and misses.
func (c *Client) LookupSubject(ctx context.Context, subjectID string) (Subject, bool, error) {
	subjectID = strings.TrimSpace(subjectID)
	if subjectID == "" {
		return Subject{}, false, fmt.Errorf("empty douban subject id")
	}
	if c.baseURL == "" {
		return Subject{}, false, fmt.Errorf("douban api base url not configured")
	}
	c.mu.Lock()
	if item, ok := c.cache[subjectID]; ok && time.Now().Before(item.expiresAt) {
		c.mu.Unlock()
		return item.subject, !item.notFound, nil
	}
	wait := c.minGap - time.Since(c.lastReq)
	c.mu.Unlock()

	if wait > 0 {
		select {
		case <-time.After(wait):
		case <-ctx.Done():
			return Subject{}, false, ctx.Err()
		}
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/"+subjectID, nil)
	if err != nil {
		return Subject{}, false, err
	}
	req.Header.Set("User-Agent", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15")
	if c.referer != "" {
		req.Header.Set("Referer", c.referer+"/"+subjectID+"/")
	}

	resp, err := c.http.Do(req)
	c.mu.Lock()
	c.lastReq = time.Now()
	c.mu.Unlock()
	if err != nil {
		return Subject{}, false, err
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusNotFound {
		c.mu.Lock()
		c.cache[subjectID] = cacheItem{notFound: true, expiresAt: time.Now().Add(6 * time.Hour)}
		c.mu.Unlock()
		return Subject{}, false, nil
	}
	if resp.StatusCode != http.StatusOK {
		return Subject{}, false, fmt.Errorf("douban subject %s http %d", subjectID, resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	if err != nil {
		return Subject{}, false, err
	}
	var sub Subject
	if err := json.Unmarshal(raw, &sub); err != nil {
		return Subject{}, false, err
	}
	if sub.ID == "" {
		sub.ID = subjectID
	}
	c.mu.Lock()
	c.cache[subjectID] = cacheItem{subject: sub, expiresAt: time.Now().Add(24 * time.Hour)}
	c.mu.Unlock()
	return sub, true, nil
}

// ToExternalAnchor converts a Douban Subject into an immutable Core 1 ExternalAnchor
// bound to a specific TMDB work season (e.g. 逆天邪神年番1 36838657 -> Season 2).
func (s Subject) ToExternalAnchor(primaryWorkID string, targetSeason int) identity.ExternalAnchor {
	aliases := make([]string, 0, len(s.AKA)+1)
	if s.OriginalTitle != "" && s.OriginalTitle != s.Title {
		aliases = append(aliases, s.OriginalTitle)
	}
	aliases = append(aliases, s.AKA...)
	var epCount *int
	if s.EpisodesCount > 0 {
		v := s.EpisodesCount
		epCount = &v
	}
	var mappedSeason *int
	if targetSeason > 0 {
		v := targetSeason
		mappedSeason = &v
	}
	return identity.ExternalAnchor{
		ID:            "douban:" + s.ID,
		PrimaryWorkID: primaryWorkID,
		Provider:      identity.ProviderDouban,
		ExternalID:    s.ID,
		Title:         s.Title,
		Aliases:       aliases,
		EpisodeCount:  epCount,
		MappedSeason:  mappedSeason,
		Active:        true,
	}
}
