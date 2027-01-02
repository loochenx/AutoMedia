package proxy

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"path"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
)

const (
	maxAgentAttachmentBytes int64 = 64 << 20
	agentSTRMTimeout              = 5 * time.Second
	agentAttachmentTimeout        = 60 * time.Second
)

var (
	ambiguousEscape       = regexp.MustCompile(`(?i)%25[0-9a-f]{2}`)
	attachmentRequestHdrs = []string{"Range", "If-Range", "If-Modified-Since", "If-None-Match"}
	attachmentRespHdrs    = []string{"Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified"}
	attachmentNotModHdrs  = []string{"ETag", "Last-Modified"}
)

type redirectStatus struct {
	http.ResponseWriter
	code int
}

func (r *redirectStatus) WriteHeader(code int) { r.code = code; r.ResponseWriter.WriteHeader(code) }

func hasInvalidAuthorityChars(s string) bool {
	if s == "" || strings.ContainsAny(s, "/\\@?#,") {
		return true
	}
	for _, c := range s {
		if c < 32 || c == 127 || unicode.IsSpace(c) {
			return true
		}
	}
	return false
}

func validPort(port string) bool {
	if port == "" {
		return false
	}
	for _, c := range port {
		if c < '0' || c > '9' {
			return false
		}
	}
	n, err := strconv.Atoi(port)
	return err == nil && n >= 1 && n <= 65535
}

func parseAllowedAuthorities(lanAuthority, publicHost string) (string, map[string]bool, error) {
	if hasInvalidAuthorityChars(lanAuthority) {
		return "", nil, errors.New("Agent playback authority required")
	}
	lanHost, lanPort, err := net.SplitHostPort(lanAuthority)
	if err != nil || lanHost == "" || !validPort(lanPort) {
		return "", nil, errors.New("invalid Agent playback authority")
	}
	canonicalLAN := strings.ToLower(lanAuthority)
	allowed := map[string]bool{canonicalLAN: true}
	if publicHost != "" {
		if hasInvalidAuthorityChars(publicHost) || strings.Contains(publicHost, "://") {
			return "", nil, errors.New("invalid Agent public host")
		}
		if host, port, splitErr := net.SplitHostPort(publicHost); splitErr == nil {
			if host == "" || !validPort(port) {
				return "", nil, errors.New("invalid Agent public host")
			}
			allowed[strings.ToLower(publicHost)] = true
			if port == "443" {
				allowed[strings.ToLower(host)] = true
			}
		} else {
			if strings.Contains(publicHost, ":") {
				return "", nil, errors.New("invalid Agent public host")
			}
			lower := strings.ToLower(publicHost)
			allowed[lower] = true
			allowed[lower+":443"] = true
		}
	}
	return canonicalLAN, allowed, nil
}

func hostAllowed(r *http.Request, allowed map[string]bool) bool {
	if r.Host == "" || len(r.Header.Values("Host")) > 1 {
		return false
	}
	return allowed[strings.ToLower(r.Host)]
}

func isAgentSTRMRoute(r *http.Request) bool {
	return strings.HasPrefix(r.URL.Path, "/f/") && strings.HasSuffix(strings.ToLower(r.URL.Path), ".strm")
}

func isAgentAttachmentRoute(r *http.Request) bool {
	if !strings.HasPrefix(r.URL.Path, "/f/") {
		return false
	}
	switch strings.ToLower(path.Ext(r.URL.Path)) {
	case ".ass", ".ssa", ".srt", ".vtt", ".sub", ".sup", ".jpg", ".jpeg", ".png", ".webp", ".gif":
		return true
	default:
		return false
	}
}

func validSafeHeaderValue(v string) bool {
	if v == "" || len(v) > 512 {
		return false
	}
	for i := 0; i < len(v); i++ {
		if v[i] < 32 || v[i] == 127 {
			return false
		}
	}
	return true
}

func copyAttachmentRequestHeaders(dst, src http.Header) {
	for _, k := range attachmentRequestHdrs {
		vals := src.Values(k)
		if len(vals) == 1 && validSafeHeaderValue(vals[0]) {
			dst.Set(k, vals[0])
		}
	}
}

func copySafeResponseHeaders(dst, src http.Header, keys []string) {
	for _, k := range keys {
		if v := src.Get(k); v != "" {
			dst.Set(k, v)
		}
	}
}

func validAgentFileRequestPath(r *http.Request) bool {
	p := strings.ToLower(r.URL.EscapedPath())
	if !strings.HasPrefix(p, "/f/") || len(r.URL.RequestURI()) > 8192 || strings.ContainsAny(r.URL.Path, "\\?#") || strings.Contains(p, "%2f") || strings.Contains(p, "%5c") || ambiguousEscape.MatchString(p) || strings.Contains(p, "%2e") || strings.Contains(r.URL.Path, "//") {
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
		case isAgentAttachmentRoute(r):
			route = "attachment"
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
	return NewAgentIngressObserverWithHosts(authority, "", event)
}

// NewAgentIngressObserverWithHosts observes requests for the LAN authority and
// an optional public host without calling Agent, playback or external services.
func NewAgentIngressObserverWithHosts(lanAuthority, publicHost string, event func(string)) (http.Handler, error) {
	_, allowed, err := parseAllowedAuthorities(lanAuthority, publicHost)
	if err != nil {
		return nil, err
	}
	record := ingressEvents(event)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !hostAllowed(r, allowed) {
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
		isSTRM := isAgentSTRMRoute(r)
		isAttach := isAgentAttachmentRoute(r)
		stage := "observe_eligible"
		switch {
		case (!isSTRM && !isAttach) || r.ContentLength != 0 || len(r.TransferEncoding) > 0:
			stage = "observe_blocked_route"
		case isSTRM && !usablePlaybackUA(r.Header.Values("User-Agent")):
			stage = "observe_blocked_ua"
		case !validAgentFileRequestPath(r):
			stage = "observe_blocked_path"
		}
		record(r, stage)
		w.Header().Set("Retry-After", "60")
		w.WriteHeader(503)
	}), nil
}

// NewAgentFiles serves only managed STRM file and allowlisted attachment
// requests. The private Agent remains the authority for its expiring file
// token. Never follow Location over the network: pass known signed local
// redirects to the existing handler.
func NewAgentFiles(upstream, authority, origins, driveID string, playback http.Handler, event func(string)) (http.Handler, error) {
	return NewAgentFilesWithHosts(upstream, authority, "", origins, driveID, playback, event)
}

// NewAgentFilesWithHosts serves managed STRM file and allowlisted attachment
// requests for the LAN authority and an optional public host.
func NewAgentFilesWithHosts(upstream, lanAuthority, publicHost, origins, driveID string, playback http.Handler, event func(string)) (http.Handler, error) {
	canonicalLAN, allowedHosts, err := parseAllowedAuthorities(lanAuthority, publicHost)
	if err != nil {
		return nil, err
	}
	endpoint, err := url.Parse(upstream)
	if err != nil || endpoint.Scheme != "http" || endpoint.Host == "" || endpoint.User != nil || endpoint.Path != "" || endpoint.RawQuery != "" || endpoint.Fragment != "" || endpoint.ForceQuery || driveID == "" {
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
	transport := &http.Transport{
		Proxy:                  nil,
		DialContext:            (&net.Dialer{Timeout: 3 * time.Second}).DialContext,
		ResponseHeaderTimeout:  5 * time.Second,
		MaxConnsPerHost:        8,
		MaxIdleConnsPerHost:    4,
		IdleConnTimeout:        time.Minute,
		MaxResponseHeaderBytes: 32768,
	}
	client := &http.Client{
		Transport:     transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	sem := make(chan struct{}, 8)
	record := ingressEvents(event)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		reject := func(code int, reason string) {
			record(r, reason)
			http.Error(w, http.StatusText(code), code)
		}
		if !hostAllowed(r, allowedHosts) {
			reject(421, "blocked_host")
			return
		}
		if r.Method != "GET" && r.Method != "HEAD" {
			w.Header().Set("Allow", "GET, HEAD")
			reject(405, "blocked_method")
			return
		}
		isSTRM := isAgentSTRMRoute(r)
		isAttach := isAgentAttachmentRoute(r)
		if (!isSTRM && !isAttach) || r.ContentLength != 0 || len(r.TransferEncoding) > 0 {
			reject(404, "blocked_route")
			return
		}
		if isSTRM && !usablePlaybackUA(r.Header.Values("User-Agent")) {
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
		timeout := agentSTRMTimeout
		if isAttach {
			timeout = agentAttachmentTimeout
		}
		reqCtx, cancel := context.WithTimeout(r.Context(), timeout)
		defer cancel()

		target := *endpoint
		target.Path = r.URL.Path
		target.RawPath = r.URL.RawPath
		target.RawQuery = r.URL.RawQuery
		req, e := http.NewRequestWithContext(reqCtx, r.Method, target.String(), nil)
		if e != nil {
			reject(400, "blocked_path")
			return
		}
		req.Host = canonicalLAN
		req.Header.Set("User-Agent", "AutoMedia/AgentFile")
		if isAttach {
			copyAttachmentRequestHeaders(req.Header, r.Header)
		}
		resp, e := client.Do(req)
		if e != nil {
			reject(502, "agent_unreachable")
			return
		}
		defer resp.Body.Close()

		if isAttach {
			switch resp.StatusCode {
			case 401, 403, 404, 410, 416, 429:
				reject(resp.StatusCode, "agent_refused_or_missing")
			case http.StatusNotModified:
				copySafeResponseHeaders(w.Header(), resp.Header, attachmentNotModHdrs)
				w.Header().Set("Cache-Control", "private, no-store")
				w.WriteHeader(http.StatusNotModified)
				record(r, "verified_attachment_http_304")
			case http.StatusOK, http.StatusPartialContent:
				if resp.ContentLength > maxAgentAttachmentBytes {
					reject(502, "agent_attachment_too_large")
					return
				}
				copySafeResponseHeaders(w.Header(), resp.Header, attachmentRespHdrs)
				w.Header().Set("Cache-Control", "private, no-store")
				w.Header().Set("X-Content-Type-Options", "nosniff")
				w.WriteHeader(resp.StatusCode)
				if r.Method != http.MethodHead {
					_, _ = io.Copy(w, io.LimitReader(resp.Body, maxAgentAttachmentBytes))
				}
				record(r, "verified_attachment_http_"+strconv.Itoa(resp.StatusCode))
			default:
				reject(502, "agent_not_attachment")
			}
			return
		}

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
