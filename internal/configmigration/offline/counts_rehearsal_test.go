package offline

import (
	"automedia/internal/configmigration"
	"context"
	"database/sql"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Exercise the production-shaped *counts*, never the user's actual sources or credentials.
func TestRehearse28InertDraftsOnPinnedCopy(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	old, e := sql.Open("sqlite", in.V6DB)
	if e != nil {
		t.Fatal(e)
	}
	_, e = old.Exec(`WITH RECURSIVE x(n) AS(VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<18)
  INSERT INTO telegram_channel SELECT 'synthetic-'||n,CAST(15000+n AS TEXT),'never-export-my-label',NULL,'public',NULL,70,n<=16 FROM x;
  WITH RECURSIVE x(n) AS(VALUES(1) UNION ALL SELECT n+1 FROM x WHERE n<4)
  INSERT INTO external_source SELECT 'synthetic-'||n,'never-export-my-label','rss',1,'never-export-my-address',0,1 FROM x;
  INSERT INTO automation_schedule VALUES('subscription.reconcile','*/15 * * * *',1),('resource.refresh','0 */6 * * *',1),('temp.organize','0 4 * * *',1);
  INSERT INTO asset_scan_schedule VALUES('known-root',900,1);`)
	if e != nil {
		t.Fatal(e)
	}
	if e = old.Close(); e != nil {
		t.Fatal(e)
	}
	m.V6.DatabaseSHA256 = sum(bytesFile(t, in.V6DB))
	m.VerifiedCollections["operation_schedule"] = true
	m.VerifiedCollections["inventory_schedule"] = true
	m.VerifiedRoots = []string{"known-root"}
	in.ManifestSHA256 = jsonFile(t, in.Manifest, m)
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close(false)
	p, e := c.Preview(ctx)
	if e != nil {
		t.Fatal(e)
	}
	var keys []string
	enabledChannels := 0
	for _, x := range p.Entries {
		if x.Decision == configmigration.DisabledDraft {
			keys = append(keys, x.Key)
			if strings.HasPrefix(x.Key, "telegram_channels:") && x.WasEnabled != nil && *x.WasEnabled {
				enabledChannels++
			}
		}
	}
	if len(keys) != 28 || enabledChannels != 17 {
		t.Fatalf("candidate count %d/%d", len(keys), enabledChannels)
	}
	redacted, e := json.Marshal(p)
	if e != nil || strings.Contains(string(redacted), "never-export") {
		t.Fatal("preview leaked a private label")
	}
	r, e := c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, keys)
	if e != nil || r.Drafts != 28 || r.Scalars != 0 {
		t.Fatalf("receipt %v %v", r, e)
	}
	for kind, want := range map[string]int{"telegram_channels": 19, "external_sources": 5, "operation_schedule": 3, "inventory_schedule": 1} {
		var got int
		e = c.sql.QueryRowContext(ctx, `SELECT count(*) FROM app_config WHERE section=? AND json_extract(value_json,'$.kind')=?`, draftSection, kind).Scan(&got)
		if e != nil || got != want {
			t.Fatalf("draft %s got=%d want=%d err=%v", kind, got, want, e)
		}
		if e = c.sql.QueryRowContext(ctx, `SELECT count(*) FROM app_config WHERE section=?`, kind).Scan(&got); e != nil || got != 0 {
			t.Fatalf("live %s=%d", kind, got)
		}
	}
	if query(t, c.sql, `SELECT count(*) FROM app_config WHERE section='v6_recovery_disabled_drafts' AND (json_type(value_json,'$.enabled') IS NOT NULL OR value_json LIKE '%never-export%')`) != 0 {
		t.Fatal("draft enabled or private data leaked")
	}
	if query(t, c.sql, `SELECT count(*) FROM app_config WHERE section IN ('cloud_drive','player_subscriptions','telegram_session') AND updated_at='before'`) != 3 || query(t, c.sql, `SELECT count(*) FROM migration_episode_evidence WHERE hold=1`) != 32 {
		t.Fatal("unrelated records altered")
	}
	for file, mode := range map[string]os.FileMode{c.path: 0600, filepath.Dir(c.path): 0700} {
		st, e := os.Stat(file)
		if e != nil || st.Mode().Perm() != mode {
			t.Fatal("copy permissions", e)
		}
	}
	if sum(bytesFile(t, in.V7DB)) != m.V7DatabaseSHA256 || sum(bytesFile(t, in.V6DB)) != m.V6.DatabaseSHA256 {
		t.Fatal("source snapshot changed")
	}
}

// Defaults from v6.8.0 app/db.py and migrations v19/v54, not a NAS dump.
// The v7 schedule (including its zone) must NOT replace historical evidence.
func TestActualV68DefaultCronRetainedOnlyAsInertEvidence(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	want := map[string]string{"subscription.reconcile": "*/30 * * * *", "resource.refresh": "15 */12 * * *", "temp.organize": "40 4 * * *"}
	old, e := sql.Open("sqlite", in.V6DB)
	if e != nil {
		t.Fatal(e)
	}
	for id, cron := range want {
		if _, e := old.Exec("INSERT INTO automation_schedule VALUES(?,?,1)", id, cron); e != nil {
			t.Fatal(e)
		}
	}
	if e := old.Close(); e != nil {
		t.Fatal(e)
	}
	m.V6.DatabaseSHA256 = sum(bytesFile(t, in.V6DB))
	m.V6Zone = "Asia/Shanghai"
	m.V7Zone = "UTC"
	m.VerifiedCollections["operation_schedule"] = true
	in.ManifestSHA256 = jsonFile(t, in.Manifest, m)
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close(false)
	p, e := c.Preview(ctx)
	if e != nil {
		t.Fatal(e)
	}
	var keys []string
	for _, row := range p.Entries {
		if strings.HasPrefix(row.Key, "operation_schedule:") {
			if row.Decision != configmigration.DisabledDraft || row.Reason != "preserve_legacy_schedule_for_manual_review" {
				t.Fatal("not explicit inert review", row)
			}
			keys = append(keys, row.Key)
		}
	}
	if len(keys) != 3 {
		t.Fatal("missing verified defaults", len(keys))
	}
	r, e := c.Apply(ctx, p.Binding.PlanID, m.V7Revision, in.V7Instance, keys)
	if e != nil || r.Drafts != 3 {
		t.Fatal(r, e)
	}
	for id, cron := range want {
		var raw []byte
		if e = c.sql.QueryRow("SELECT value_json FROM app_config WHERE section=? AND key=?", draftSection, "operation_schedule:"+sum([]byte(id))).Scan(&raw); e != nil {
			t.Fatal(e)
		}
		var d staged
		if strict(raw, &d) != nil || d.Cron != cron || d.Zone != m.V6Zone || !d.LegacyScheduleNeedsReview || strings.Contains(string(raw), "enabled") {
			t.Fatal("not exact inert cron")
		}
	}
	if query(t, c.sql, "SELECT count(*) FROM app_config WHERE section='operation_schedule'") != 0 {
		t.Fatal("schedule became live")
	}
}
