// Package feedsource reads only explicitly configured feed/search endpoints.
// Enclosures and resource links are metadata, never fetched by this adapter.
package feedsource

import (
	"context"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/pansou"
)

const maxBody = 2 << 20
const MaxHits = 200

var (
	shareRef    = regexp.MustCompile(`(?i)(?:code115://[a-z0-9_-]+(?:\?[^\s<>"#]+)?|https?://(?:115\.com|115cdn\.com|anxia\.com)/s/[a-z0-9_-]+(?:\?[^\s<>"#]+)?|magnet:\?xt=urn:btih:[a-z0-9]+[^\s<>"]*|ed2k://\|file\|[^\s<>"]+)`)
	accessCode  = regexp.MustCompile(`(?:访问码|提取码|密码)[：:\s]*([a-zA-Z0-9]{4})`)
	ErrNetwork  = errors.New("来源连接失败")
	ErrResponse = errors.New("来源响应不是有效的订阅源")
	ErrAuth     = errors.New("来源鉴权失败")
)

type Protection struct{ Wait time.Duration }

func (e *Protection) Error() string { return "来源频控或验证保护，已停止后续请求" }

type Source struct {
	ID, Name, Kind, Address, Token string
	Enabled                        bool
}

// Explicit IP literals and single-label private service names are legitimate NAS
// endpoints. Public-looking names may not resolve to internal targets. Never
// follow redirects, use a proxy, or make a second connection to a resource URL.
func client() *http.Client {
	dial := &net.Dialer{Timeout: 5 * time.Second}
	transport := &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
		host, port, e := net.SplitHostPort(addr)
		if e != nil {
			return nil, ErrNetwork
		}
		explicit := net.ParseIP(host) != nil || !strings.Contains(host, ".")
		ips, e := net.DefaultResolver.LookupIPAddr(ctx, host)
		if e != nil || len(ips) == 0 {
			return nil, ErrNetwork
		}
		for _, i := range ips {
			ip := i.IP
			// Link-local, metadata, multicast and unspecified routes are never feed targets.
			if ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsMulticast() || ip.IsUnspecified() || (!explicit && !publicDestination(ip)) {
				return nil, ErrNetwork
			}
		}
		for _, i := range ips {
			if c, e := dial.DialContext(ctx, network, net.JoinHostPort(i.IP.String(), port)); e == nil {
				return c, nil
			}
		}
		return nil, ErrNetwork
	}}
	return &http.Client{Timeout: 8 * time.Second, Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func publicDestination(ip net.IP) bool {
	if !ip.IsGlobalUnicast() || ip.IsPrivate() || ip.IsLoopback() {
		return false
	}
	a, ok := netip.AddrFromSlice(ip)
	if !ok {
		return false
	}
	a = a.Unmap()
	for _, block := range []string{"100.64.0.0/10", "198.18.0.0/15", "0.0.0.0/8", "192.0.0.0/24", "240.0.0.0/4"} {
		if netip.MustParsePrefix(block).Contains(a) {
			return false
		}
	}
	return true
}

type feedItem struct {
	Title       string `xml:"title"`
	Description string `xml:"description"`
	Summary     string `xml:"summary"`
	Content     string `xml:"content"`
	Date        string `xml:"pubDate"`
	Updated     string `xml:"updated"`
	GUID        string `xml:"guid"`
	Links       []struct {
		Href string `xml:"href,attr"`
		Text string `xml:",chardata"`
	} `xml:"link"`
	Enclosures []struct {
		URL string `xml:"url,attr"`
	} `xml:"enclosure"`
	Attributes []struct {
		Name  string `xml:"name,attr"`
		Value string `xml:"value,attr"`
	} `xml:"attr"`
}
type document struct {
	XMLName xml.Name
	Channel *struct {
		Items []feedItem `xml:"item"`
	} `xml:"channel"`
	Items   []feedItem `xml:"item"`
	Entries []feedItem `xml:"entry"`
}

func Parse(raw []byte, src Source) ([]pansou.ResourceHit, error) {
	var d document
	if len(raw) > maxBody || xml.Unmarshal(raw, &d) != nil {
		return nil, ErrResponse
	}
	var items []feedItem
	switch strings.ToLower(d.XMLName.Local) {
	case "rss":
		if d.Channel == nil {
			return nil, ErrResponse
		}
		items = d.Channel.Items
	case "rdf":
		items = d.Items
	case "feed":
		items = d.Entries
	default:
		return nil, ErrResponse
	}
	hits := make([]pansou.ResourceHit, 0)
	seen := map[string]bool{}
	for _, it := range items {
		title := strings.TrimSpace(it.Title)
		if title == "" || len(title) > 2048 {
			continue
		}
		values := []string{it.Description, it.Summary, it.Content, it.GUID}
		for _, l := range it.Links {
			values = append(values, l.Href, l.Text)
		}
		for _, l := range it.Enclosures {
			values = append(values, l.URL)
		}
		for _, a := range it.Attributes {
			if strings.EqualFold(a.Name, "magneturl") || strings.EqualFold(a.Name, "downloadurl") {
				values = append(values, a.Value)
			}
		}
		date := it.Date
		if date == "" {
			date = it.Updated
		}
		if t, e := http.ParseTime(date); e == nil {
			date = t.UTC().Format(time.RFC3339)
		}
		text := strings.Join(values, "\n")
		pwd := ""
		if m := accessCode.FindStringSubmatch(text); len(m) == 2 {
			pwd = m[1]
		}
		for _, link := range shareRef.FindAllString(text, -1) {
			link = strings.TrimRight(link, ".,;)>]】）")
			if len(link) > 4096 {
				continue
			}
			u, e := url.Parse(link)
			if e != nil {
				continue
			}
			kind := "pan115_share"
			code := ""
			switch strings.ToLower(u.Scheme) {
			case "magnet":
				kind = "magnet"
			case "ed2k":
				kind = "ed2k"
			default:
				values := u.Query()
				for _, key := range []string{"password", "pwd", "code", "receive_code", "p"} {
					if v := values.Get(key); v != "" {
						code = v
						break
					}
				}
				if code == "" && pwd != "" {
					code = pwd
					values.Set("password", code)
					u.RawQuery = values.Encode()
					link = u.String()
				}
			}
			key := link + "\x00" + title
			if seen[key] {
				continue
			}
			seen[key] = true
			hits = append(hits, pansou.ResourceHit{Provider: src.Kind, Source: src.Kind + ":" + src.Name, Title: title, Link: link, Password: code, LinkType: kind, PublishedAt: date})
			if len(hits) >= MaxHits {
				return hits, nil
			}
		}
	}
	return hits, nil
}
func Search(ctx context.Context, src Source, title string) ([]pansou.ResourceHit, error) {
	u, e := url.Parse(strings.TrimSpace(src.Address))
	if e != nil || u.Hostname() == "" || u.User != nil || u.Fragment != "" || (u.Scheme != "http" && u.Scheme != "https") {
		return nil, ErrNetwork
	}
	if src.Kind == "torznab" {
		q := u.Query()
		q.Set("t", "search")
		q.Set("q", title)
		q.Set("limit", strconv.Itoa(MaxHits))
		if src.Token != "" {
			q.Set("apikey", src.Token)
		}
		u.RawQuery = q.Encode()
	} else if src.Kind != "rss" {
		return nil, ErrNetwork
	}
	req, e := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if e != nil {
		return nil, ErrNetwork
	}
	req.Header.Set("Accept", "application/rss+xml, application/atom+xml, application/xml, text/xml")
	if src.Token != "" {
		if src.Kind == "rss" {
			req.Header.Set("Authorization", "Bearer "+src.Token)
		} else {
			req.Header.Set("X-Api-Key", src.Token)
		}
	}
	resp, e := client().Do(req)
	if e != nil {
		return nil, ErrNetwork
	}
	defer resp.Body.Close()
	if resp.StatusCode == 429 || resp.StatusCode == 405 || strings.EqualFold(resp.Header.Get("cf-mitigated"), "challenge") {
		wait := time.Hour
		if n, e := strconv.Atoi(resp.Header.Get("Retry-After")); e == nil && n > 0 && n <= 2592000 {
			wait = max(wait, time.Duration(n)*time.Second)
		} else if t, e := http.ParseTime(resp.Header.Get("Retry-After")); e == nil {
			wait = max(wait, time.Until(t))
		}
		return nil, &Protection{wait}
	}
	if resp.StatusCode == 401 || resp.StatusCode == 403 {
		return nil, ErrAuth
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("来源 HTTP %d", resp.StatusCode)
	}
	raw, e := io.ReadAll(io.LimitReader(resp.Body, maxBody+1))
	if e != nil {
		return nil, ErrNetwork
	}
	if len(raw) > maxBody {
		return nil, ErrResponse
	}
	lower := strings.ToLower(strings.TrimSpace(string(raw)))
	if strings.Contains(strings.ToLower(resp.Header.Get("Content-Type")), "text/html") || strings.HasPrefix(lower, "<!doctype html") || strings.HasPrefix(lower, "<html") {
		if strings.Contains(lower, "cf-chl") || strings.Contains(lower, "challenge-platform") || strings.Contains(lower, "captcha") || strings.Contains(lower, "验证码") {
			return nil, &Protection{time.Hour}
		}
	}
	var problem struct {
		XMLName xml.Name
		Code    int `xml:"code,attr"`
	}
	if xml.Unmarshal(raw, &problem) == nil && problem.XMLName.Local == "error" {
		switch problem.Code {
		case 405, 429:
			return nil, &Protection{time.Hour}
		case 100, 101, 401, 403:
			return nil, ErrAuth
		}
	}
	return Parse(raw, src)
}
