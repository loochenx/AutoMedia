package logbuf

import (
	"bytes"
	"log/slog"
	"strings"
	"testing"
)

type wrappedSecret struct{}

func (wrappedSecret) LogValue() slog.Value {
	return slog.GroupValue(slog.String("token", "hidden_value_from_valuer"))
}

func TestTeeRedactsNestedGroupsAndStructuredAttrs(t *testing.T) {
	for _, newHandler := range []func(*bytes.Buffer) slog.Handler{
		func(b *bytes.Buffer) slog.Handler { return slog.NewJSONHandler(b, nil) },
		func(b *bytes.Buffer) slog.Handler { return slog.NewTextHandler(b, nil) },
	} {
		var dest bytes.Buffer
		buf := New(10)
		l := slog.New(NewTeeHandler(newHandler(&dest), buf))
		l.With("data", map[string]any{"rows": []any{map[string]any{"token": "hidden_nested_token", "safe": "visible"}}}).Info("message",
			slog.Group("http", slog.String("cookie", "hidden_cookie"), slog.Any("value", wrappedSecret{})))
		l.WithGroup("authorization").With("header", "hidden_group_header").Info("second", "raw", "hidden_group_raw")
		all := dest.String()
		for _, e := range buf.Query(QueryOptions{}).Items {
			all += e.Message
		}
		if strings.Contains(all, "hidden_") {
			t.Fatalf("nested credential leaked: %s", all)
		}
		if !strings.Contains(all, "visible") {
			t.Fatal("non-sensitive evidence was hidden")
		}
	}
}
