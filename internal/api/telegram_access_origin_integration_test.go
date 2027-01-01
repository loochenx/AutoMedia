package api

import (
	"automedia/internal/adapter/telegram"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestDerivedCodeRetainsExactTGOriginAndMaintenanceUsesRealLocalReceipt(t *testing.T) {
	s := tgServer(t, t.TempDir())
	ctx := t.Context()
	ch := persistedTelegramChannel{ID: "one", ChannelID: "@one", Username: "one", Enabled: true, CreatedAt: "2026-01-01T00:00:00Z", UpdatedAt: "2026-01-02T00:00:00Z"}
	if e := s.saveTelegramChannel(ctx, ch); e != nil {
		t.Fatal(e)
	}
	link, title := "code115://fixture?password=abcd", "Fixture S01E01"
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		return []telegram.ChannelMessage{{ID: 1, Text: title, Date: time.Now(), Links: []telegram.ExtractedLink{{Link: link, LinkType: "pan115_share"}}}}, nil
	}
	if w := tgSync(s, ch.ID); w.Code != 202 {
		t.Fatal(w.Code, w.Body.String())
	}
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		t.Fatal("local maintenance sent TG RPC")
		return nil, nil
	}
	// The persisted origin records exactly the indexed raw code (here empty).
	var oldDigest string
	if e := s.store.Runtime.ReadDB().QueryRow("SELECT evidence_digest FROM telegram_resource_origin").Scan(&oldDigest); e != nil {
		t.Fatal(e)
	}
	if oldDigest != tgEvidenceDigest(title, link, "", "pan115_share") {
		t.Fatal("fixture did not preserve raw origin")
	}
	c, csrf := loginForConfig(t, s)
	request := func(method, path string, code int, parts ...string) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, "", c, csrf)
		if w.Code != code {
			t.Fatal(path, w.Code, w.Body.String())
		}
		for _, part := range parts {
			if !strings.Contains(w.Body.String(), part) {
				t.Fatal(path, part, w.Body.String())
			}
		}
		return w.Body.String()
	}
	hits, configured, e := s.telegramCatalog(ctx, "Fixture")
	if e != nil || !configured || len(hits) != 1 {
		t.Fatal(hits, configured, e)
	}
	var ops struct {
		Items []struct {
			ID, Requires, UnavailableReason string
			Available, Schedulable          bool
		}
	}
	if e = json.Unmarshal([]byte(request(http.MethodGet, "operations", 200)), &ops); e != nil {
		t.Fatal(e)
	}
	count := 0
	for _, op := range ops.Items {
		if strings.HasPrefix(op.ID, "telegram.accesscode.") {
			count++
			if op.Requires != "telegram_channels" || op.Available || op.Schedulable || strings.Contains(op.UnavailableReason, "登录") {
				t.Fatal(op)
			}
		}
	}
	if count != 2 {
		t.Fatal("missing maintenance entries")
	}
	request("POST", "operations/telegram.accesscode.backfill/run", 409, "资源频道")
	response := request("POST", "telegram/access-codes/backfill", 202, `"recovered":1`)
	var result struct{ JobID string }
	if e = json.Unmarshal([]byte(response), &result); e != nil || result.JobID == "" {
		t.Fatal(response, e)
	}
	request("GET", "jobs/"+result.JobID, 200, `"state":"succeeded"`)
	request("POST", "jobs/clear-completed", 200, `"deletedJobs":0`)
	request("GET", "jobs/track?ids="+result.JobID, 200, `"missingIds":[]`)
	hits, configured, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || !configured || len(hits) != 1 || hits[0].Password != "abcd" {
		t.Fatal("deterministic local derivative disappeared", hits, configured, e)
	}
	var still string
	if e = s.store.Runtime.ReadDB().QueryRow("SELECT evidence_digest FROM telegram_resource_origin").Scan(&still); e != nil || still != oldDigest {
		t.Fatal("origin rewritten", still, e)
	}
	// Simulate a conflicting catalog edit. It must not become an origin claim.
	if e = s.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.Exec("UPDATE discovered_resource SET access_code='other' WHERE provider='telegram'")
		return err
	}); e != nil {
		t.Fatal(e)
	}
	hits, _, e = s.telegramCatalog(ctx, "Fixture")
	if e != nil || len(hits) != 0 {
		t.Fatal("unproven derivative admitted", hits, e)
	}
}
