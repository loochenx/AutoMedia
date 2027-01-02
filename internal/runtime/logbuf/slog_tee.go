package logbuf

import (
	"context"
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
			redacted.AddAttrs(redactAttr(a))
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
		parts := []string{r.Message}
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
		redacted[i] = redactAttr(a)
	}
	var p slog.Handler
	if h.primary != nil {
		p = h.primary.WithAttrs(redacted)
	}
	merged := append(append([]slog.Attr(nil), h.attrs...), redacted...)
	return &teeHandler{primary: p, buf: h.buf, attrs: merged, groups: h.groups}
}

func (h *teeHandler) WithGroup(name string) slog.Handler {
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

func redactAttr(a slog.Attr) slog.Attr {
	if isSensitiveKey(a.Key) {
		return slog.String(a.Key, "***")
	}
	val := a.Value.Resolve()
	if val.Kind() == slog.KindString {
		return slog.String(a.Key, Redact(val.String()))
	}
	if val.Kind() == slog.KindAny {
		if err, ok := val.Any().(error); ok && err != nil {
			return slog.String(a.Key, Redact(err.Error()))
		}
	}
	return a
}

func formatAttr(prefix string, a slog.Attr) string {
	if isSensitiveKey(a.Key) {
		return fmt.Sprintf("%s%s=***", prefix, a.Key)
	}
	val := a.Value.Resolve()
	return fmt.Sprintf("%s%s=%s", prefix, a.Key, Redact(fmt.Sprint(val.Any())))
}
