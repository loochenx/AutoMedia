package logbuf

import "regexp"

var redactPatterns = []struct {
	re   *regexp.Regexp
	repl string
}{
	// Also redact JSON/structured text and credentials embedded in proxy URLs.
	{regexp.MustCompile(`(?i)(https?://)[^/@\s"']+:[^/@\s"']+@`), `${1}***@`},
	{regexp.MustCompile(`(?i)("(?:[^"]*(?:token|cookie|password|secret|api[_-]?key|authorization|sig)[^"]*)"\s*:\s*")([^"\\]|\\.)*"`), `${1}***"`},
	{regexp.MustCompile(`(?i)\b(UID|CID|SEID|KID)=([^;\s"'&]+)`), `$1=***`},
	{regexp.MustCompile(`(?i)(Authorization:\s*Bearer\s+)[^\s"',;]+`), `${1}***`},
	{regexp.MustCompile(`(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*`), `Bearer ***`},
	{regexp.MustCompile(`bot\d+:[A-Za-z0-9_-]{20,}`), `bot***:***`},
	{regexp.MustCompile(`(?i)(X-Emby-Token[:=]\s*)[^\s"',;&]+`), `${1}***`},
	{regexp.MustCompile(`(?i)([?&;\s"']?(?:api[_-]?key|[a-z0-9_-]*token|password|secret|sig|cookie)=)[^&\s"';]+`), `${1}***`},
}

// Redact masks credentials, cookies, tokens, and redirect signatures before logs are buffered or written.
func Redact(s string) string {
	out := s
	for _, p := range redactPatterns {
		out = p.re.ReplaceAllString(out, p.repl)
	}
	return out
}
