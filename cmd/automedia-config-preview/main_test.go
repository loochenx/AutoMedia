package main

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestOfflineCLI(t *testing.T) {
	in, e := os.ReadFile("testdata/synthetic-envelope.json")
	if e != nil {
		t.Fatal(e)
	}
	var out bytes.Buffer
	if e := run(nil, bytes.NewReader(in), &out); e != nil {
		t.Fatal(e)
	}
	var p struct {
		Counts  map[string]int
		Entries []json.RawMessage
	}
	if e = json.Unmarshal(out.Bytes(), &p); e != nil {
		t.Fatal(e)
	}
	if p.Counts["disabled_draft"] != 3 || p.Counts["can_restore"] != 2 || p.Counts["keep_explicit_clear"] != 1 || p.Counts["already_matches"] != 1 || len(p.Entries) == 0 {
		t.Fatal(p.Counts)
	}
	if strings.Contains(out.String(), "fictional-") || strings.Contains(out.String(), "/MediaTemp") {
		t.Fatal("exposed source value")
	}
	if e := run([]string{"--apply"}, nil, &out); e == nil {
		t.Fatal("CLI must have no apply path")
	}
}
