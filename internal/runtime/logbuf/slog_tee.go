package logbuf

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
)

type teeHandler struct {
	primary slog.Handler
	buf     *Buffer
	attrs   []slog.Attr
	groups  []string
}

// NewTeeHandler forwards slog records to both primary and the redacted in-memory logbuf.
func NewTeeHandler(primary slog.Handler, buf *Buffer) slog.Handler {
	return &teeHandler{primary: primary, buf: buf}
}

func (h *teeHandler) Enabled(ctx context.Context, lvl slog.Level) bool {
	if h.primary != nil && h.primary.Enabled(ctx, lvl) {
		return true
	}
	return h.buf != nil && lvl >= slog.LevelInfo
}

func (h *teeHandler) Handle(ctx context.Context, r slog.Record) error {
	var err error
	if h.primary != nil && h.primary.Enabled(ctx, r.Level) {
		redacted := slog.NewRecord(r.Time, r.Level, Redact(r.Message), r.PC)
		r.Attrs(func(a slog.Attr) bool {
			redacted.AddAttrs(redactWithGroups(h.groups, a))
			return true
		})
		err = h.primary.Handle(ctx, redacted)
	}
	if h.buf != nil && r.Level >= slog.LevelInfo {
		level := "INFO"
		switch {
		case r.Level >= slog.LevelError:
			level = "ERROR"
		case r.Level >= slog.LevelWarn:
			level = "WARNING"
		}
		parts := []string{Redact(r.Message)}
		prefix := ""
		if len(h.groups) > 0 {
			prefix = strings.Join(h.groups, ".") + "."
		}
		for _, a := range h.attrs {
			parts = append(parts, formatAttr(prefix, a))
		}
		r.Attrs(func(a slog.Attr) bool {
			parts = append(parts, formatAttr(prefix, a))
			return true
		})
		h.buf.Add(level, "runtime", strings.Join(parts, " "))
	}
	return err
}

func (h *teeHandler) WithAttrs(attrs []slog.Attr) slog.Handler {
	redacted := make([]slog.Attr, len(attrs))
	for i, a := range attrs {
		redacted[i] = redactWithGroups(h.groups, a)
	}
	var p slog.Handler
	if h.primary != nil {
		p = h.primary.WithAttrs(redacted)
	}
	merged := append(append([]slog.Attr(nil), h.attrs...), redacted...)
	return &teeHandler{primary: p, buf: h.buf, attrs: merged, groups: h.groups}
}

func (h *teeHandler) WithGroup(name string) slog.Handler {
	if name == "" {
		return h
	}
	// Sensitive parent groups mask every descendant, including WithAttrs.
	var p slog.Handler
	if h.primary != nil {
		p = h.primary.WithGroup(name)
	}
	groups := append(append([]string(nil), h.groups...), name)
	return &teeHandler{primary: p, buf: h.buf, attrs: h.attrs, groups: groups}
}

func isSensitiveKey(k string) bool {
	lk := strings.ToLower(strings.TrimSpace(k))
	for _, needle := range []string{"token", "cookie", "password", "secret", "api_key", "apikey", "authorization", "sig"} {
		if strings.Contains(lk, needle) {
			return true
		}
	}
	return false
}

func redactWithGroups(groups []string, a slog.Attr) slog.Attr {
	for _, g := range groups {
		if isSensitiveKey(g) {
			return slog.String(a.Key, "***")
		}
	}
	return redactAttr(a)
}

func redactAttr(a slog.Attr) slog.Attr {
	if isSensitiveKey(a.Key) {
		return slog.String(a.Key, "***")
	}
	val := a.Value.Resolve()
	switch val.Kind() {
	case slog.KindString:
		return slog.String(a.Key, Redact(val.String()))
	case slog.KindGroup:
		children := val.Group()
		safe := make([]slog.Attr, 0, len(children))
		for _, child := range children {
			safe = append(safe, redactAttr(child))
		}
		return slog.Attr{Key: a.Key, Value: slog.GroupValue(safe...)}
	case slog.KindAny:
		// Structured arbitrary objects may hide sensitive nested keys, and
		// Stringer/TextMarshaler implementations can bypass key redaction.
		// Encode JSON, recursively scrub it, or fail closed on unsupported
		// structures rather than logging an uninspectable representation.
		if err, ok := val.Any().(error); ok && err != nil {
			return slog.String(a.Key, Redact(err.Error()))
		}
		b, err := json.Marshal(val.Any())
		if err != nil {
			return slog.String(a.Key, "[redacted structured value]")
		}
		var v any
		if json.Unmarshal(b, &v) != nil {
			return slog.String(a.Key, "[redacted structured value]")
		}
		return slog.Any(a.Key, redactJSON(v))
	default:
		return slog.Attr{Key: a.Key, Value: val}
	}
}
func redactJSON(v any) any {
	switch x := v.(type) {
	case map[string]any:
		for k, value := range x {
			if isSensitiveKey(k) {
				x[k] = "***"
			} else {
				x[k] = redactJSON(value)
			}
		}
	case []any:
		for i, value := range x {
			x[i] = redactJSON(value)
		}
	case string:
		return Redact(x)
	}
	return v
}
func formatAttr(prefix string, a slog.Attr) string {
	if isSensitiveKey(prefix) {
		return fmt.Sprintf("%s%s=***", prefix, a.Key)
	}
	a = redactAttr(a)
	return fmt.Sprintf("%s%s=%s", prefix, a.Key, Redact(fmt.Sprint(a.Value.Any())))
}
