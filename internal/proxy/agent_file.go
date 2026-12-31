package proxy

import (
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

var ambiguousEscape = regexp.MustCompile(`(?i)%25[0-9a-f]{2}`)

type redirectStatus struct {
	http.ResponseWriter
	code int
}

func (r *redirectStatus) WriteHeader(code int) { r.code = code; r.ResponseWriter.WriteHeader(code) }

func isAgentSTRMRoute(r *http.Request) bool {
	return strings.HasPrefix(r.URL.Path, "/f/") && strings.HasSuffix(strings.ToLower(r.URL.Path), ".strm")
}

func validAgentFileRequestPath(r *http.Request) bool {
	path := strings.ToLower(r.URL.EscapedPath())
	if !strings.HasPrefix(path, "/f/") || len(r.URL.RequestURI()) > 8192 || strings.ContainsAny(r.URL.Path, "\\?#") || strings.Contains(path, "%2f") || strings.Contains(path, "%5c") || ambiguousEscape.MatchString(path) || strings.Contains(path, "%2e") || strings.Contains(r.URL.Path, "//") {
		return false
	}
	for _, c := range r.URL.Path {
		if c < 32 || c == 127 {
			return false
		}
	}
	for _, part := range strings.Split(r.URL.Path, "/") {
		if part == "." || part == ".." {
			return false
		}
	}
	return true
}

// Every logged field comes from a small closed set. In particular, don't
// include URL, query, IP, file name, token, actual UA or provider response.
func ingressEvents(event func(string)) func(*http.Request, string) {
	var mu sync.Mutex
	last := make(map[string]time.Time)
	return func(r *http.Request, stage string) {
		if event == nil {
			return
		}
		route := "other"
		switch {
		case isAgentSTRMRoute(r):
			route = "file"
		case r.URL.Path == "/emby" || strings.HasPrefix(r.URL.Path, "/emby/"):
			route = "emby"
		}
		ua := "absent"
		if strings.TrimSpace(r.UserAgent()) != "" {
			ua = "present"
		}
		msg := "agent_ingress route=" + route + " ua=" + ua + " stage=" + stage
		mu.Lock()
		now := time.Now()
		if ts, ok := last[msg]; ok && now.Sub(ts) < time.Minute {
			mu.Unlock()
			return
		}
		last[msg] = now
		mu.Unlock()
		event(msg)
	}
}

// NewAgentIngressObserver can identify the first real player request without
// calling Agent, playback or any external service. It is deliberately not a
// functional proxy, and never returns a successful playback response.
func NewAgentIngressObserver(authority string, event func(string)) (http.Handler, error) {
	if strings.TrimSpace(authority) == "" {
		return nil, errors.New("Agent playback authority required")
	}
	record := ingressEvents(event)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !strings.EqualFold(r.Host, authority) {
			record(r, "blocked_host")
			w.WriteHeader(421)
			return
		}
		if r.Method != "GET" && r.Method != "HEAD" {
			record(r, "blocked_method")
			w.Header().Set("Allow", "GET, HEAD")
			w.WriteHeader(405)
			return
		}
		stage := "observe_eligible"
		switch {
		case !isAgentSTRMRoute(r) || r.ContentLength != 0 || len(r.TransferEncoding) > 0:
			stage = "observe_blocked_route"
		case !usablePlaybackUA(r.Header.Values("User-Agent")):
			stage = "observe_blocked_ua"
		case !validAgentFileRequestPath(r):
			stage = "observe_blocked_path"
		}
		record(r, stage)
		w.Header().Set("Retry-After", "60")
		w.WriteHeader(503)
	}), nil
}

// NewAgentFiles serves only managed STRM file requests. The private Agent
// remains the authority for its expiring file token. Never follow Location
// over the network: pass known signed local redirects to the existing handler.
func NewAgentFiles(upstream, authority, origins, driveID string, playback http.Handler, event func(string)) (http.Handler, error) {
	endpoint, err := url.Parse(upstream)
	if err != nil || endpoint.Scheme != "http" || endpoint.Host == "" || endpoint.User != nil || endpoint.Path != "" || endpoint.RawQuery != "" || endpoint.Fragment != "" || endpoint.ForceQuery || authority == "" || driveID == "" {
		return nil, errors.New("incomplete Agent playback deployment settings")
	}
	allowed := map[string]bool{}
	for _, raw := range strings.Split(origins, ",") {
		u, e := url.Parse(strings.TrimSpace(raw))
		if e != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.Path != "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.ForceQuery {
			return nil, errors.New("invalid managed STRM origin")
		}
		allowed[u.Scheme+"://"+strings.ToLower(u.Host)] = true
	}
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{Proxy: nil, MaxConnsPerHost: 8, MaxIdleConnsPerHost: 4, IdleConnTimeout: time.Minute, MaxResponseHeaderBytes: 32768}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	sem := make(chan struct{}, 8)
	record := ingressEvents(event)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		reject := func(code int, reason string) {
			record(r, reason)
			http.Error(w, http.StatusText(code), code)
		}
		if !strings.EqualFold(r.Host, authority) {
			reject(421, "blocked_host")
			return
		}
		if r.Method != "GET" && r.Method != "HEAD" {
			w.Header().Set("Allow", "GET, HEAD")
			reject(405, "blocked_method")
			return
		}
		if !isAgentSTRMRoute(r) || r.ContentLength != 0 || len(r.TransferEncoding) > 0 {
			reject(404, "blocked_route")
			return
		}
		if !usablePlaybackUA(r.Header.Values("User-Agent")) {
			reject(400, "blocked_ua")
			return
		}
		if !validAgentFileRequestPath(r) {
			reject(400, "blocked_path")
			return
		}
		select {
		case sem <- struct{}{}:
			defer func() { <-sem }()
		default:
			reject(503, "ingress_busy")
			return
		}
		target := *endpoint
		target.Path = r.URL.Path
		target.RawPath = r.URL.RawPath
		target.RawQuery = r.URL.RawQuery
		req, e := http.NewRequestWithContext(r.Context(), r.Method, target.String(), nil)
		if e != nil {
			reject(400, "blocked_path")
			return
		}
		req.Host = authority
		req.Header.Set("User-Agent", "AutoMedia/AgentFile")
		resp, e := client.Do(req)
		if e != nil {
			reject(502, "agent_unreachable")
			return
		}
		defer resp.Body.Close()
		if resp.StatusCode != 302 {
			switch resp.StatusCode {
			case 401, 403, 404, 410, 429:
				reject(resp.StatusCode, "agent_refused_or_missing")
			default:
				reject(502, "agent_not_redirect")
			}
			return
		}
		loc := resp.Header.Values("Location")
		if len(loc) != 1 {
			reject(502, "agent_invalid_redirect")
			return
		}
		u, e := url.Parse(loc[0])
		if e != nil || u.User != nil || u.Fragment != "" || !allowed[u.Scheme+"://"+strings.ToLower(u.Host)] || u.EscapedPath() != "/redirect" {
			reject(502, "agent_unmanaged_redirect")
			return
		}
		q, e := url.ParseQuery(u.RawQuery)
		if e != nil || len(q) != 4 || q.Get("driveId") != driveID {
			reject(403, "agent_unbound_redirect")
			return
		}
		for _, k := range []string{"driveId", "path", "sig", "pickcode"} {
			if len(q[k]) != 1 || q.Get(k) == "" {
				reject(403, "agent_invalid_signature_fields")
				return
			}
		}
		follow := r.Clone(r.Context())
		follow.URL = &url.URL{Path: "/redirect", RawQuery: u.RawQuery}
		follow.RequestURI = follow.URL.RequestURI()
		out := &redirectStatus{ResponseWriter: w, code: http.StatusOK}
		playback.ServeHTTP(out, follow)
		record(r, "verified_redirect_http_"+strconv.Itoa(out.code))
	}), nil
}
