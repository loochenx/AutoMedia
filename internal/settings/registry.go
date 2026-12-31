// Package settings is the sole persistence boundary for scalar application settings.
// Collections (e.g. player subscriptions/channels), console auth and provider sessions
// retain their own existing stores; they are never read or written here.
package settings

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"path"
	"strconv"
	"strings"
	"unicode"
)

const (
	SchemaVersion = 1
	SourceUser    = "user"
	SourceImport  = "import"
	SourceV6      = "v6-import"
)

var (
	ErrInvalid               = errors.New("invalid settings")
	ErrCorrupt               = errors.New("persisted settings invalid; no changes made")
	ErrConflict              = errors.New("settings revision changed")
	ErrUninitialized         = errors.New("settings bootstrap required")
	ErrUnsafeCloudRoots      = fmt.Errorf("%w: temporary, library and recycle roots must be distinct, non-nested directories other than /", ErrInvalid)
	ErrTelegramSessionActive = fmt.Errorf("%w: sign out of Telegram before changing application credentials", ErrConflict)
)

type field struct {
	kind                            string
	def                             any
	env                             []string
	sensitive, restart, unsupported bool
}

type flags uint8

const (
	private flags = 1 << iota
	onRestart
	noConsumer
)

func f(kind string, def any, env string, flags flags) field {
	return field{kind: kind, def: def, env: strings.Fields(env), sensitive: flags&private != 0, restart: flags&onRestart != 0, unsupported: flags&noConsumer != 0}
}

var fields = map[string]field{
	"tempDir":                   f("root", "/MediaTemp", "AUTOMEDIA_CLOUD_TEMP_ROOT", onRestart),
	"targetDir":                 f("root", "/Media", "AUTOMEDIA_CLOUD_MEDIA_ROOT", onRestart),
	"localMediaRoot":            f("root", "/media", "AUTOMEDIA_LOCAL_STRM_ROOT AUTOMEDIA_LOCAL_MEDIA_ROOT", onRestart),
	"recycleDir":                f("root", "/MediaRecycle", "AUTOMEDIA_CLOUD_RECYCLE_ROOT", onRestart),
	"embyMediaRoot":             f("root", "", "AUTOMEDIA_EMBY_MEDIA_ROOT", onRestart),
	"redirectBaseURL":           f("url", "", "AUTOMEDIA_REDIRECT_BASE_URL", onRestart),
	"playBaseURL":               f("play", "/proxy/play", "AUTOMEDIA_PLAY_BASE_URL", onRestart),
	"tmdbAPIKey":                f("text", "", "AUTOMEDIA_TMDB_API_KEY", private|onRestart),
	"tmdbAPIBaseURL":            f("url", "https://api.themoviedb.org/3", "AUTOMEDIA_TMDB_BASE_URL", onRestart),
	"observeSubscriptionAiring": f("bool", false, "", onRestart),
	"tmdbUseProxy":              f("bool", false, "AUTOMEDIA_TMDB_USE_PROXY", onRestart),
	"httpProxy":                 f("proxy", "", "HTTP_PROXY HTTPS_PROXY http_proxy https_proxy", private|onRestart),
	"pansouAPIAddress":          f("url", "", "AUTOMEDIA_PANSOU_URL", onRestart),
	"pansouToken":               f("text", "", "AUTOMEDIA_PANSOU_TOKEN", private|onRestart),
	"embyURL":                   f("url", "", "AUTOMEDIA_EMBY_URL", onRestart),
	"embyAPIKey":                f("text", "", "AUTOMEDIA_EMBY_API_KEY", private|onRestart),
	"pan115DriveId":             f("text", "", "AUTOMEDIA_PAN115_DRIVE_ID", private|onRestart),
	"pan115Cookie":              f("text", "", "AUTOMEDIA_PAN115_COOKIE", private|onRestart),
	"pan115UserAgent":           f("text", "Mozilla/5.0", "AUTOMEDIA_PAN115_UA", private|onRestart),
	"pan115LoginApp":            f("text", "", "", noConsumer),
	"telegramAPIId":             f("positive-id", "", "", private|onRestart),
	"telegramAPIHash":           f("text", "", "", private|onRestart),
	"tgBotToken":                f("text", "", "AUTOMEDIA_TG_BOT_TOKEN", private|noConsumer),
	"tgChatId":                  f("text", "", "AUTOMEDIA_TG_CHAT_ID", private|noConsumer),
	"enableTgNotify":            f("bool", false, "", noConsumer),
	"enableTgIntake":            f("bool", false, "", noConsumer),
	"resourcePrewarmScope":      f("scope", "subscriptions", "", noConsumer),
	"organizeDedupeRule":        f("dedupe", "quality", "", noConsumer),
	"jobRetentionDays":          f("days", 30, "", noConsumer),
	"taskEventRetentionDays":    f("days", 0, "", noConsumer),
	"logBufferSize":             f("capacity", 2000, "", onRestart),
}
var legacyClear = map[string]string{"tmdbAPIKeyCleared": "tmdbAPIKey", "pansouTokenCleared": "pansouToken", "tgBotTokenCleared": "tgBotToken"}

func invalid(key string) error {
	if _, ok := fields[key]; !ok {
		return ErrInvalid
	} // never echo an input-controlled key
	return fmt.Errorf("%w: %s", ErrInvalid, key)
}
func decode(k string, raw json.RawMessage, legacy bool) (any, error) {
	raw = bytes.TrimSpace(raw)
	d, ok := fields[k]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return nil, invalid(k)
	}
	switch d.kind {
	case "bool":
		var b bool
		if json.Unmarshal(raw, &b) != nil {
			return nil, invalid(k)
		}
		return b, nil
	case "days", "capacity":
		var n int
		if json.Unmarshal(raw, &n) != nil || n < 0 || (d.kind == "capacity" && (n < 100 || n > 50000)) {
			return nil, invalid(k)
		}
		return n, nil
	}
	var s string
	if json.Unmarshal(raw, &s) != nil || len(s) > 65536 || strings.IndexFunc(s, unicode.IsControl) >= 0 {
		return nil, invalid(k)
	}
	s = strings.TrimSpace(s)
	if s == "" {
		return nil, invalid(k)
	}
	switch d.kind {
	case "root":
		if legacy && s != "/" {
			s = strings.TrimRight(s, "/")
		}
		if !validPath(s) || (s == "/" && !legacy) {
			return nil, invalid(k)
		}
	case "play", "url", "proxy":
		if d.kind == "play" && validPath(s) && !strings.ContainsAny(s, "?#") {
			break
		}
		u, e := url.Parse(s)
		if e != nil || u.Hostname() == "" || u.Opaque != "" || u.Fragment != "" || (u.Scheme != "http" && u.Scheme != "https" && !(d.kind == "proxy" && u.Scheme == "socks5")) {
			return nil, invalid(k)
		}
		// A proxy endpoint is a host, not a service URL. Use the common subset
		// understood by both HTTP transport and Telegram CONNECT/SOCKS5.
		if d.kind == "proxy" {
			if (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.ForceQuery || strings.Contains(s, "#") || strings.HasSuffix(u.Host, ":") {
				return nil, invalid(k)
			}
			if port := u.Port(); port != "" {
				n, err := strconv.Atoi(port)
				if err != nil || n < 1 || n > 65535 {
					return nil, invalid(k)
				}
			}
		}
		// Existing credentials embedded in a URL stay private; never propagate them via export.
		if !legacy && d.kind != "proxy" && (u.User != nil || u.RawQuery != "" || u.ForceQuery) {
			return nil, invalid(k)
		}
	case "scope":
		if s != "subscriptions" && s != "missing" && s != "disabled" && !(legacy && s == "enabled") {
			return nil, invalid(k)
		}
	case "dedupe":
		if s != "quality" && s != "size" && !(legacy && s == "replace_higher") {
			return nil, invalid(k)
		}
	case "positive-id":
		n, e := strconv.ParseInt(s, 10, 32)
		if e != nil || n < 1 {
			return nil, invalid(k)
		}
	}
	return s, nil
}
func validPath(s string) bool {
	return strings.HasPrefix(s, "/") && path.Clean(s) == s && !strings.Contains(s, "\\")
}

func origin(raw string) string {
	if raw == "" {
		return ""
	}
	u, err := url.Parse(raw)
	if err != nil {
		return ""
	}
	port := u.Port()
	scheme := strings.ToLower(u.Scheme)
	if port == "" {
		if scheme == "http" {
			port = "80"
		} else if scheme == "https" {
			port = "443"
		}
	}
	return scheme + "://" + strings.ToLower(u.Hostname()) + "|" + port
}
