// Package sourceguard classifies explicit source protection without retaining
// response bodies, URLs or credentials in errors or runtime receipts.
package sourceguard

import (
	"encoding/json"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"
)

const MinimumWait = time.Hour

// RetryWait respects valid Retry-After seconds or HTTP dates. Saturating an
// unrepresentably large positive interval is safer than retrying early.
func RetryWait(value string, now time.Time) time.Duration {
	value = strings.TrimSpace(value)
	if value != "" && strings.Trim(value, "0123456789") == "" {
		n, e := strconv.ParseUint(value, 10, 64)
		if e != nil || n > uint64(math.MaxInt64/int64(time.Second)) {
			return time.Duration(math.MaxInt64)
		}
		return max(MinimumWait, time.Duration(n)*time.Second)
	}
	if t, e := http.ParseTime(value); e == nil {
		return max(MinimumWait, t.Sub(now))
	}
	return MinimumWait
}
func HeaderProtected(header http.Header) bool {
	return strings.EqualFold(strings.TrimSpace(header.Get("cf-mitigated")), "challenge")
}
func explicitWords(s string) bool {
	return strings.Contains(s, "captcha verification") || strings.Contains(s, "captcha required") || strings.Contains(s, "captcha challenge") || strings.Contains(s, "captcha_required") ||
		strings.Contains(s, "verify you are human") || strings.Contains(s, "verify that you are human") ||
		strings.Contains(s, "验证码验证") || strings.Contains(s, "需要验证码") || strings.Contains(s, "人机验证") || strings.Contains(s, "cf-chl") ||
		strings.Contains(s, "challenge-platform") || strings.Contains(s, "g-recaptcha") || strings.Contains(s, "h-captcha")
}

// A provider can return a challenge with HTTP 200, 403, or 503. Recognize
// its explicit markers before interpreting that status as auth/network failure.
// Don't infer a challenge from a generic 'forbidden', 503, or resource title.
func ExplicitChallenge(header http.Header, preview []byte) bool {
	if HeaderProtected(header) {
		return true
	}
	lower := strings.ToLower(strings.TrimSpace(string(preview)))
	isHTML := strings.Contains(strings.ToLower(header.Get("Content-Type")), "text/html") ||
		strings.HasPrefix(lower, "<!doctype html") || strings.HasPrefix(lower, "<html")
	if isHTML && !strings.HasPrefix(lower, "{") && !strings.HasPrefix(lower, "[") {
		return explicitWords(lower) || strings.Contains(lower, "captcha") || strings.Contains(lower, "验证码")
	}
	if strings.HasPrefix(lower, "{") {
		var envelope struct {
			Error       any    `json:"error"`
			Message     string `json:"message"`
			Description string `json:"description"`
			Success     *bool  `json:"success"`
		}
		if json.Unmarshal(preview, &envelope) == nil {
			if envelope.Success != nil && *envelope.Success {
				return false
			}
			msg := envelope.Message + " " + envelope.Description
			if s, ok := envelope.Error.(string); ok {
				msg += " " + s
			} else if m, ok := envelope.Error.(map[string]any); ok {
				for _, key := range []string{"code", "message", "type", "description"} {
					if s, ok := m[key].(string); ok {
						msg += " " + s
					}
				}
			}
			return explicitWords(strings.ToLower(msg))
		}
		return false
	}
	// XML feed titles are metadata, not a verification response.
	if strings.HasPrefix(lower, "<") || strings.HasPrefix(lower, "[") {
		return false
	}
	// Plain-text errors may explicitly demand human verification.
	return explicitWords(lower)
}
