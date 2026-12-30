package schema

import (
	"database/sql/driver"
	"modernc.org/sqlite"
	"regexp"
	"strings"
	"time"
)

var creationTimeSyntax = regexp.MustCompile(`^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-](0[0-9]|1[0-4]):[0-5][0-9])?$`)

func ParseCreationTime(v string) (time.Time, bool) {
	if !creationTimeSyntax.MatchString(v) || strings.HasSuffix(v, "-00:00") {
		return time.Time{}, false
	}
	// ±14:00 is the largest real UTC offset. A naive historical timestamp
	// is UTC per the old schema contract, not the host's local timezone.
	if strings.Contains(v[19:], "+14:") || strings.Contains(v[19:], "-14:") {
		if !strings.HasSuffix(v, "14:00") {
			return time.Time{}, false
		}
	}
	v = strings.Replace(v, " ", "T", 1)
	suffix := v[19:]
	if !strings.ContainsAny(suffix, "Z+-") {
		v += "Z"
	}
	t, err := time.Parse(time.RFC3339Nano, v)
	return t, err == nil && t.Year() > 0
}

// Fixed precision makes UTC text comparison chronological and lossless.
func CanonicalCreationTime(v string) string {
	t, ok := ParseCreationTime(v)
	if !ok {
		return ""
	}
	return t.UTC().Format("2006-01-02T15:04:05.000000000Z")
}
func init() {
	sqlite.MustRegisterDeterministicScalarFunction("am_creation_utc", 1, func(_ *sqlite.FunctionContext, args []driver.Value) (driver.Value, error) {
		v, ok := args[0].(string)
		if !ok {
			return nil, nil
		}
		c := CanonicalCreationTime(v)
		if c == "" {
			return nil, nil
		}
		return c, nil
	})
}
