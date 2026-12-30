package configmigration

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

func baseline() (Source, Target) {
	s := Source{Evidence: Evidence{SourceInstance: hash([]byte("old")), Cutoff: time.Date(2026, 12, 28, 15, 10, 54, 0, time.UTC), ConfigSHA256: hash([]byte("cfg")), DatabaseSHA256: hash([]byte("frozen db")), CredentialIndexSHA256: hash([]byte("{}"))}, Config: map[string]json.RawMessage{}, CredentialPresence: map[string]bool{}, ScheduleZone: "Asia/Shanghai"}
	t := Target{Instance: hash([]byte("current")), Revision: 9, Complete: true, PeerIDs: map[string]bool{}, Fields: map[string]Current{}, Collections: map[string]map[string]Origin{}, BoundRoots: map[string]bool{"r1": true}, ScheduleZone: "Asia/Shanghai"}
	for _, f := range scalarSpecs {
		t.Fields[f.key] = Current{Origin: Unset, Supported: true}
	}
	for _, k := range protectedFields {
		t.Fields[k] = Current{Origin: Unset}
	}
	for _, name := range collectionNames {
		t.Collections[name] = map[string]Origin{}
	}
	return s, t
}
func lookup(t *testing.T, p Plan, key string) Entry {
	t.Helper()
	for _, e := range p.Entries {
		if e.Key == key {
			return e
		}
	}
	t.Fatal("missing sanitized key")
	return Entry{}
}
func TestScalarDecisions(t *testing.T) {
	tests := []struct {
		k, old  string
		current Current
		want    Decision
	}{
		{"tempDir", "`invalid`", Current{Origin: Unset, Supported: true}, Review},
		{"jobRetentionDays", "90", Current{Origin: Unset, Supported: true}, Recover},
		{"jobRetentionDays", "0", Current{Origin: Stored, Value: json.RawMessage("0")}, Equivalent},
		{"jobRetentionDays", "-1", Current{Origin: Unset, Supported: true}, Unsupported},
		{"taskEventRetentionDays", "10", Current{Origin: Unset, Supported: true}, Unsupported},
		{"logBufferSize", "500", Current{Origin: Stored, Value: json.RawMessage("2000")}, Keep},
		{"logBufferSize", "200", Current{Origin: Unset, Supported: true}, Unsupported},
		{"localMediaRoot", `"/media"`, Current{Origin: Deployment, Value: json.RawMessage(`"/media"`)}, Equivalent},
		{"localMediaRoot", `"/media"`, Current{Origin: Deployment, Value: json.RawMessage(`"/custom"`)}, Keep},
		{"tmdbAPIBaseURL", `"https://private.invalid/key?auth=SENSITIVE"`, Current{Origin: Unset, Supported: true}, Credential},
		{"redirectBaseURL", `"https://private.invalid"`, Current{Origin: Cleared}, KeepClear},
		{"tmdbUseProxy", "false", Current{Origin: Unset, Supported: true}, Recover},
		{"tmdbUseProxy", "null", Current{Origin: Unset, Supported: true}, Review},
		{"tmdbUseProxy", "false", Current{Origin: Stored, Value: json.RawMessage("false")}, Equivalent},
		{"tmdbUseProxy", "false", Current{Origin: Invalid}, Review},
		{"enableTgNotify", "true", Current{Origin: Unset, Supported: true}, Activation},
		{"enableTgIntake", "true", Current{Origin: Unset, Supported: false}, Activation},
		{"organizeDedupeRule", `"replace_higher"`, Current{Origin: Unset, Supported: true}, Unsupported},
		{"resourcePrewarmScope", `"enabled"`, Current{Origin: Unset, Supported: true}, Unsupported},
		{"resourcePrewarmScope", `"missing"`, Current{Origin: Unset, Supported: false}, Unsupported},
		{"targetDir", `"/incoming/../media"`, Current{Origin: Unset, Supported: true}, Review},
		{"httpProxy", `"http://u:p@local.invalid/"`, Current{Origin: Unset, Supported: true}, Credential},
	}
	for _, tt := range tests {
		t.Run(tt.k+"/"+string(tt.want), func(t *testing.T) {
			s, target := baseline()
			b := tt.old
			if b == "`invalid`" {
				b = "123"
			}
			s.Config[tt.k] = json.RawMessage(b)
			target.Fields[tt.k] = tt.current
			p, err := Preview(s, target)
			if err != nil {
				t.Fatal(err)
			}
			if got := lookup(t, p, tt.k).Decision; got != tt.want {
				t.Fatalf("%s != %s", got, tt.want)
			}
			cs, err := Resolve(s, target, p.Binding, []string{tt.k})
			if (err == nil) != (tt.want == Recover) {
				t.Fatal("bad eligibility")
			}
			if tt.want == Recover && len(cs) != 1 {
				t.Fatal("missing candidate")
			}
		})
	}
}
func TestSensitiveCurrentNoValueLeaks(t *testing.T) {
	s, target := baseline()
	s.Config["pansouAPIAddress"] = json.RawMessage(`"https://PRIVATE-HOST.invalid/PRIVATE-PATH"`)
	s.Config["assetDelivery"] = json.RawMessage(`{"old_endpoint":"PRIVATE-HOST"}`)
	s.CredentialPresence["pansou.api_token"] = true
	s.CredentialPresence["telegram.bot.token"] = true
	target.Fields["tgBotToken"] = Current{Origin: Stored}
	target.Fields["pan115Cookie"] = Current{Origin: Stored}
	s.Channels = []Channel{{ID: "SENSITIVE-id", Peer: "123", Title: "PRIVATE-TITLE", Kind: "private", Enabled: true, Trust: 42}}
	p, e := Preview(s, target)
	if e != nil {
		t.Fatal(e)
	}
	if lookup(t, p, "pansouToken").Decision != Credential || lookup(t, p, "tgBotToken").Decision != Keep || lookup(t, p, "pan115Cookie").Decision != Keep {
		t.Fatal("secret protection")
	}
	b, e := json.Marshal(p)
	if e != nil {
		t.Fatal(e)
	}
	for _, out := range []string{string(b), fmt.Sprintf("%+v", p), fmt.Sprintf("%#v", s)} {
		for _, marker := range []string{"SENSITIVE", "PRIVATE", "https://"} {
			if strings.Contains(out, marker) {
				t.Fatal("leak")
			}
		}
	}
	c, e := Resolve(s, target, p.Binding, []string{"pansouAPIAddress"})
	if e != nil {
		t.Fatal(e)
	}
	if _, e := json.Marshal(c); e == nil {
		t.Fatal("raw executor type serializable")
	}
}
func TestFrozenCollectionsAndUnknowns(t *testing.T) {
	s, target := baseline()
	for i := 0; i < 19; i++ {
		s.Channels = append(s.Channels, Channel{ID: fmt.Sprintf("ch%d", i), Peer: fmt.Sprint(i + 1), Kind: "private", Trust: 50, Enabled: i < 17})
	}
	for i := 0; i < 5; i++ {
		s.Feeds = append(s.Feeds, Feed{ID: fmt.Sprintf("f%d", i), Kind: "rss", Enabled: true, HasPrivateReference: true})
	}
	for _, x := range []Schedule{{"subscription.reconcile", "*/15 * * * *", true}, {"resource.refresh", "0 */6 * * *", true}, {"temp.organize", "0 4 * * *", true}} {
		s.Schedules = append(s.Schedules, x)
	}
	s.Inventories = []Inventory{{"r1", 900, true}}
	p, e := Preview(s, target)
	if e != nil {
		t.Fatal(e)
	}
	var drafts, enabled int
	for _, x := range p.Entries {
		if x.Decision != DisabledDraft {
			continue
		}
		drafts++
		if *x.WasEnabled {
			enabled++
		}
		cs, err := Resolve(s, target, p.Binding, []string{x.Key})
		if err != nil || cs[0].Draft == nil || len(cs[0].Value) != 0 {
			t.Fatal("live payload generated")
		}
	}
	if drafts != 28 || enabled != 26 {
		t.Fatalf("%d drafts, %d historically enabled", drafts, enabled)
	}
	target.Collections["external_sources"]["f1"] = Cleared
	target.Collections["telegram_channels"]["ch0"] = Stored
	target.PeerIDs = map[string]bool{"2": true}
	target.ScheduleZone = "UTC"
	target.BoundRoots = nil
	p, e = Preview(s, target)
	if e != nil {
		t.Fatal(e)
	}
	for _, tt := range []struct {
		kind, id string
		decision Decision
	}{{"external_sources", "f1", KeepClear}, {"telegram_channels", "ch0", Keep}, {"telegram_channels", "ch1", Keep}, {"operation_schedule", "temp.organize", Review}, {"inventory_schedule", "r1", Rebind}} {
		if lookup(t, p, tt.kind+":"+hash([]byte(tt.id))).Decision != tt.decision {
			t.Fatal("collection conflict was eligible")
		}
	}
	s.Feeds = append(s.Feeds, s.Feeds[0])
	if _, e := Preview(s, target); !errors.Is(e, ErrInput) {
		t.Fatal("duplicate IDs accepted")
	}
}
func TestEvidenceCASSelectionAndCoverage(t *testing.T) {
	s, target := baseline()
	s.Config["logBufferSize"] = json.RawMessage("500")
	p, e := Preview(s, target)
	if e != nil {
		t.Fatal(e)
	}
	for _, keys := range [][]string{nil, {"logBufferSize", "logBufferSize"}, {"logBufferSize", "bogus"}, {"telegramAPIHash"}} {
		if v, e := Resolve(s, target, p.Binding, keys); !errors.Is(e, ErrSelection) || v != nil {
			t.Fatal("unapproved/partial selection")
		}
	}
	for _, mut := range []func(*Source, *Target){func(_ *Source, t *Target) { t.Revision++ }, func(_ *Source, t *Target) { t.Instance = hash([]byte("other")) }, func(s *Source, _ *Target) { s.Evidence.Cutoff = s.Evidence.Cutoff.Add(time.Second) }, func(s *Source, _ *Target) { s.Config["logBufferSize"] = json.RawMessage("2000") }, func(_ *Source, t *Target) { t.Collections["external_sources"]["race"] = Stored }} {
		s, tgt := baseline()
		s.Config["logBufferSize"] = json.RawMessage("500")
		mut(&s, &tgt)
		if _, e := Resolve(s, tgt, p.Binding, []string{"logBufferSize"}); !errors.Is(e, ErrChanged) {
			t.Fatal("accepted stale snapshot")
		}
	}
	delete(target.Fields, "tempDir")
	if _, e := Preview(s, target); !errors.Is(e, ErrTarget) {
		t.Fatal("unknown target treated as unset")
	}
	s, target = baseline()
	delete(target.Collections, "telegram_channels")
	if _, e := Preview(s, target); !errors.Is(e, ErrTarget) {
		t.Fatal("unknown collection")
	}
	s, target = baseline()
	s.Evidence.ConfigSHA256 = "wrong"
	if _, e := Preview(s, target); !errors.Is(e, ErrEvidence) {
		t.Fatal("missing evidence")
	}
}

func TestUnrecognizedScheduleCannotBecomeDraft(t *testing.T) {
	for _, tc := range []struct {
		id, cron, zone string
		decision       Decision
	}{
		{"temp.organize", "0 2 * * *", "Asia/Shanghai", Unsupported},
		{"unknown.operation", "40 4 * * *", "Asia/Shanghai", Unsupported},
		{"resource.refresh", "15 */12 * * *", "Local", Review},
		{"subscription.reconcile", "*/30 * * * *", "", Review},
	} {
		s, target := baseline()
		s.ScheduleZone = tc.zone
		s.Schedules = []Schedule{{tc.id, tc.cron, true}}
		p, e := Preview(s, target)
		if e != nil {
			t.Fatal(e)
		}
		key := "operation_schedule:" + hash([]byte(tc.id))
		if lookup(t, p, key).Decision != tc.decision {
			t.Fatal("not blocked", tc)
		}
		if _, e = Resolve(s, target, p.Binding, []string{key}); !errors.Is(e, ErrSelection) {
			t.Fatal("unknown schedule became selectable", tc)
		}
	}
}
