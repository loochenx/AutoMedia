package api

import (
	"automedia/internal/runtime/orchestrator"
	"context"
	"database/sql"
	"encoding/json"
	"strings"
	"testing"
)

func TestDisabledRecoveryCleanInstallReturnsEmptyLists(t *testing.T) {
	s, _, cookie, _ := settingsHTTP(t)
	const base = "/api/v1/config/disabled-recovery/"
	for _, group := range []string{"telegram_channels", "external_sources", "operation_schedule", "inventory_schedule"} {
		rec := configReq(s, "GET", base+group, "", cookie, "")
		if rec.Code != 200 || strings.TrimSpace(rec.Body.String()) != "[]" {
			t.Fatalf("%s: response = %d %q; want 200 []", group, rec.Code, rec.Body.String())
		}
	}
	if rec := configReq(s, "GET", base+"unknown", "", cookie, ""); rec.Code != 404 {
		t.Errorf("unknown group: response = %d; want 404", rec.Code)
	}
}

func TestDisabledRecoveryIsExplicitlyInert(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{}))
	id := strings.Repeat("1", 64)
	base := "/api/v1/config/disabled-recovery/external_sources"
	raw := `{"group":"external_sources","sourceId":"old-feed","provenance":"manual-v6-recreation","title":"旧来源","enabled":false,"historicallyEnabled":true,"editVersion":1,"backupReference":"external.PRIVATE","referenceDigest":"PRIVATE-fingerprint"}`
	e := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, "INSERT INTO app_config VALUES(?,?,?,?)", disabledRecoverySection, id, raw, "before")
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	if rec := configReq(s, "GET", base, "", nil, ""); rec.Code != 401 {
		t.Fatal(rec.Code)
	}
	get := configReq(s, "GET", base, "", c, "")
	if get.Code != 200 || strings.Contains(get.Body.String(), "PRIVATE") || strings.Contains(get.Body.String(), "backupReference") || !strings.Contains(get.Body.String(), "旧来源") {
		t.Fatal(get.Code)
	}
	for _, x := range []struct {
		path, body string
		code       int
	}{{base + "/" + id, `{"title":"新名","editVersion":1,"enabled":true}`, 400}, {base + "/" + id, `{"title":"恶意","title":"新名","editVersion":1}`, 400}, {base + "/" + id, `{"title":"新名","editVersion":2}`, 409}, {strings.ReplaceAll(base, "external_sources", "telegram_channels") + "/" + id, `{"title":"新名","editVersion":1}`, 404}, {base + "/" + id, `{"title":"新名","editVersion":1}`, 200}, {base + "/" + id, `{"title":"冲突","editVersion":1}`, 409}} {
		rec := configReq(s, "PATCH", x.path, x.body, c, csrf)
		if rec.Code != x.code {
			t.Fatalf("wanted %d got %d", x.code, rec.Code)
		}
	}
	if rec := configReq(s, "PATCH", base+"/"+id, `{"editVersion":2,"title":"x"}`, c, "bad"); rec.Code != 403 {
		t.Fatal(rec.Code)
	}
	var got string
	if d.Core.ReadDB().QueryRow("select value_json from app_config where section=? and key=?", disabledRecoverySection, id).Scan(&got) != nil {
		t.Fatal("missing row")
	}
	var a, b map[string]any
	json.Unmarshal([]byte(raw), &a)
	json.Unmarshal([]byte(got), &b)
	a["title"] = "新名"
	a["editVersion"] = float64(2)
	ea, _ := json.Marshal(a)
	eb, _ := json.Marshal(b)
	if string(ea) != string(eb) {
		t.Fatal("edited outside rename")
	}
	if len(s.loadExternalSources(context.Background())) != 0 || len(s.loadTelegramChannels(context.Background())) != 0 {
		t.Fatal("inert rows seen by native readers")
	}
	if rec := configReq(s, "POST", base, `{"enabled":true}`, c, csrf); rec.Code != 405 && rec.Code != 404 {
		t.Fatal(rec.Code)
	}
	// A new server bound to the same store still sees only a disabled source, never a runnable one.
	restart := &Server{store: d}
	if len(restart.loadExternalSources(context.Background())) != 0 {
		t.Fatal("restart enabled source")
	}
}

func TestLegacyFrequencyNotAppliedAsGoSchedule(t *testing.T) {
	s, d, cookie, csrf := settingsHTTP(t)
	ctx := context.Background()
	id := strings.Repeat("2", 64)
	e := d.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, "INSERT INTO app_config VALUES(?,?,?,?)", disabledRecoverySection, id, `{"group":"operation_schedule","sourceId":"subscription.reconcile","provenance":"manual-v6-recreation","title":"旧计划","enabled":false,"historicallyEnabled":true,"editVersion":1,"cron":"*/30 * * * *","zone":"Asia/Shanghai"}`, "before"); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx, "INSERT INTO app_config VALUES(?,?,?,?)", disabledRecoverySection, strings.Repeat("3", 64), `{"group":"inventory_schedule","sourceId":"root1","provenance":"manual-v6-recreation","title":"旧扫描","enabled":false,"historicallyEnabled":true,"editVersion":1,"intervalSeconds":900}`, "before")
		return err
	})
	if e != nil {
		t.Fatal(e)
	}
	if len(s.loadOperationSchedules(ctx)) != 0 || s.loadAssetRootScheduleEnabled(ctx, "root1") {
		t.Fatal("legacy schedule activated")
	}
	base := "/api/v1/config/disabled-recovery/operation_schedule"
	q := configReq(s, "GET", base, "", cookie, "")
	if q.Code != 200 || !strings.Contains(q.Body.String(), "*/30 * * * *") || !strings.Contains(q.Body.String(), "Asia/Shanghai") || strings.Contains(q.Body.String(), "sourceId") {
		t.Fatal("legacy plan projection missing or leaked")
	}
	// Without a live orchestrator, the server is shadow/read-only.
	if rec := configReq(s, "PATCH", base+"/"+id, `{"title":"改名","editVersion":1}`, cookie, csrf); rec.Code != 409 {
		t.Fatal("shadow write allowed")
	}
}

func TestDisabledRecoveryDeleteEndpoint(t *testing.T) {
	s, d, cookie, csrf := settingsHTTP(t)
	id := strings.Repeat("a", 64)
	base := "/api/v1/config/disabled-recovery/external_sources"
	raw := `{"group":"external_sources","sourceId":"old","provenance":"manual-v6-recreation","title":"旧源","enabled":false,"historicallyEnabled":true,"editVersion":2}`
	if err := d.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, "INSERT INTO app_config VALUES(?,?,?,?)", disabledRecoverySection, id, raw, "now")
		return e
	}); err != nil {
		t.Fatal(err)
	}
	// Shadow mode blocks delete
	if rec := configReq(s, "DELETE", base+"/"+id, "", cookie, csrf); rec.Code != 409 {
		t.Fatalf("shadow DELETE = %d, want 409", rec.Code)
	}
	s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{}))
	if rec := configReq(s, "DELETE", base+"/"+id, "", cookie, "bad-csrf"); rec.Code != 403 {
		t.Fatalf("bad CSRF DELETE = %d, want 403", rec.Code)
	}
	if rec := configReq(s, "DELETE", strings.ReplaceAll(base, "external_sources", "telegram_channels")+"/"+id+"?editVersion=2", "", cookie, csrf); rec.Code != 404 {
		t.Fatalf("wrong group DELETE = %d, want 404", rec.Code)
	}
	if rec := configReq(s, "DELETE", base+"/"+id, "", cookie, csrf); rec.Code != 400 {
		t.Fatalf("unversioned DELETE accepted: %d", rec.Code)
	}
	if rec := configReq(s, "DELETE", base+"/"+id+"?editVersion=1", "", cookie, csrf); rec.Code != 409 {
		t.Fatalf("stale editVersion DELETE = %d, want 409", rec.Code)
	}
	if rec := configReq(s, "DELETE", base+"/"+id+"?editVersion=2", "", cookie, csrf); rec.Code != 200 || !strings.Contains(rec.Body.String(), `"deleted":true`) {
		t.Fatalf("valid DELETE = %d %s", rec.Code, rec.Body.String())
	}
	var cnt int
	_ = d.Core.ReadDB().QueryRow("SELECT COUNT(*) FROM app_config WHERE section=? AND key=?", disabledRecoverySection, id).Scan(&cnt)
	if cnt != 0 {
		t.Fatalf("expected deleted row, got count=%d", cnt)
	}
}
