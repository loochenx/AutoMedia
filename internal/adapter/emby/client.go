package emby

import (
	"automedia/internal/adapter/operationgate"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// Client triggers targeted Emby library refreshes after atomic STRM writes.
// Implements pipeline.EmbyNotifier.
type Client struct {
	baseURL string
	apiKey  string
	http    *http.Client
}

func NewClient(baseURL, apiKey string, httpClient *http.Client) *Client {
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 10 * time.Second}
	}
	return &Client{
		baseURL: strings.TrimRight(baseURL, "/"),
		apiKey:  strings.TrimSpace(apiKey),
		http:    httpClient,
	}
}

// RefreshPath notifies Emby of a specific updated STRM/media path so Emby does
// not need to run a full library scan.
func (c *Client) RefreshPath(ctx context.Context, embyPath string) error {
	if c.baseURL == "" || c.apiKey == "" {
		return nil
	}
	body, err := json.Marshal(map[string]any{
		"Updates": []map[string]string{
			{"Path": embyPath, "UpdateType": "Created"},
		},
	})
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/Library/Media/Updated", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Emby-Token", c.apiKey)

	ref := operationgate.ReferenceFrom(ctx)
	ref.Operation = "emby_refresh"
	release, gateErr := operationgate.Admit(operationgate.WithReference(ctx, ref), true)
	if gateErr != nil {
		return gateErr
	}
	defer release()
	// An individual authorization admits this exact mutating request, not a
	// redirected URL or an implicit replay after revocation. A shallow client
	// copy preserves the configured transport (including proxy/TLS), timeout
	// and jar without changing redirect behavior of a shared client or Ping.
	refreshHTTP := *c.http
	refreshHTTP.CheckRedirect = func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}
	resp, err := refreshHTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return nil
	}
	return fmt.Errorf("emby refresh path returned http %d", resp.StatusCode)
}

func (c *Client) Ping(ctx context.Context) error {
	if c.baseURL == "" {
		return fmt.Errorf("emby base url not configured")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/System/Ping", nil)
	if err != nil {
		return err
	}
	if c.apiKey != "" {
		req.Header.Set("X-Emby-Token", c.apiKey)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("emby ping http %d", resp.StatusCode)
	}
	return nil
}
