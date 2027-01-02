package logbuf

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBufferRingAndFiltering(t *testing.T) {
	b := New(3)
	b.Info("main", "boot")
	b.Warn("pansou", "rate limited")
	b.Error("pipeline", "timeout")
	b.Info("operations", "manual run")

	// Capacity 3 should have evicted "boot".
	all := b.Query(QueryOptions{Level: "all", Limit: 10})
	if len(all.Items) != 3 {
		t.Fatalf("all len = %d, want 3", len(all.Items))
	}
	if all.Items[0].Message != "manual run" || all.Items[2].Message != "rate limited" {
		t.Fatalf("unexpected order: %+v", all.Items)
	}

	problems := b.Query(QueryOptions{Level: "problems", Limit: 10})
	if len(problems.Items) != 2 {
		t.Fatalf("problems len = %d, want 2", len(problems.Items))
	}

	byCat := b.Query(QueryOptions{Category: "pansou", Limit: 10})
	if len(byCat.Items) != 1 || byCat.Items[0].Category != "pansou" {
		t.Fatalf("byCat = %+v", byCat.Items)
	}

	// Cursor pagination
	p1 := b.Query(QueryOptions{Level: "all", Limit: 2})
	if len(p1.Items) != 2 || p1.NextCursor == nil {
		t.Fatalf("p1 = %+v", p1)
	}
	p2 := b.Query(QueryOptions{Level: "all", Limit: 2, Cursor: *p1.NextCursor})
	if len(p2.Items) != 1 || p2.NextCursor != nil {
		t.Fatalf("p2 = %+v", p2)
	}
}

func TestRedactRotatingSinkAndSlogTee(t *testing.T) {
	raw := "UID=abc; CID=def; SEID=ghi; KID=jkl Authorization: Bearer secret-tok bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123 https://x.test?api_key=k1&sig=s1&password=p1&token=t1&cookie=c1 X-Emby-Token: emb1"
	got := Redact(raw)
	for _, leak := range []string{"abc", "def", "ghi", "jkl", "secret-tok", "ABCDEFGHIJKLMNOPQRSTUVWXYZ123", "k1", "s1", "p1", "t1", "c1", "emb1"} {
		if strings.Contains(got, leak) {
			t.Fatalf("Redact leaked %q in %q", leak, got)
		}
	}

	logPath := filepath.Join(t.TempDir(), "logs", "automedia.log")
	sink, err := NewRotatingFileSink(logPath, 160, 2)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 6; i++ {
		if err := sink.Write(Entry{EventID: "evt_1", Timestamp: "2026-01-01T00:00:00Z", Level: "INFO", Category: "test", Message: "UID=secretval message number padding"}); err != nil {
			t.Fatal(err)
		}
	}
	if err := sink.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("expected 0600 log file perm, got %o", info.Mode().Perm())
	}
	if _, err := os.Stat(logPath + ".1"); err != nil {
		t.Fatalf("expected rotated file .1: %v", err)
	}
	data, err := os.ReadFile(logPath)
	if err != nil || strings.Contains(string(data), "secretval") {
		t.Fatalf("log file leaked secret or unreadable: %q err=%v", string(data), err)
	}

	var out bytes.Buffer
	buf := New(10)
	logger := slog.New(NewTeeHandler(slog.NewTextHandler(&out, &slog.HandlerOptions{Level: slog.LevelInfo}), buf))
	logger.Warn("upstream failed", "token", "my-secret", "detail", "UID=myuid")
	if strings.Contains(out.String(), "my-secret") || strings.Contains(out.String(), "myuid") {
		t.Fatalf("primary slog output leaked secret: %q", out.String())
	}
	page := buf.Query(QueryOptions{Level: "warning", Limit: 10})
	if len(page.Items) != 1 || strings.Contains(page.Items[0].Message, "my-secret") || strings.Contains(page.Items[0].Message, "myuid") {
		t.Fatalf("logbuf tee failed or leaked: %+v", page.Items)
	}
}
