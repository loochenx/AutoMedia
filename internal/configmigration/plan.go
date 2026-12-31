package configmigration

import (
	"encoding/json"
	"sort"
	"strconv"
	"strings"
	"time"
)

var collectionNames = []string{"telegram_channels", "external_sources", "operation_schedule", "inventory_schedule"}
var tables = map[string]string{"telegram_channels": "telegram_channel", "external_sources": "external_source", "operation_schedule": "automation_schedule", "inventory_schedule": "asset_scan_schedule"}

func Preview(s Source, t Target) (Plan, error) {
	if !s.Evidence.valid() || s.Config == nil || s.CredentialPresence == nil {
		return Plan{}, ErrEvidence
	}
	if !digest.MatchString(t.Instance) || t.Revision < 0 || !t.Complete || t.PeerIDs == nil && !t.UncertainCollections["telegram_channels"] {
		return Plan{}, ErrTarget
	}
	if s.OtherConfigFields < 0 || s.OtherConfigFields > maxRows {
		return Plan{}, ErrInput
	}
	for k := range s.Config {
		if !AllowedConfigKey(k) {
			return Plan{}, ErrInput
		}
	}
	for k := range s.CredentialPresence {
		if !AllowedCredentialRef(k) {
			return Plan{}, ErrInput
		}
	}
	for _, f := range scalarSpecs {
		if (f.kind == "private" || f.kind == "private-setting") && len(t.Fields[f.key].Value) != 0 {
			return Plan{}, ErrTarget
		}
	}
	for _, k := range protectedFields {
		if len(t.Fields[k].Value) != 0 {
			return Plan{}, ErrTarget
		}
	}
	for _, name := range collectionNames {
		m, ok := t.Collections[name]
		if !ok || m == nil {
			return Plan{}, ErrTarget
		}
		for _, o := range m {
			if o != Stored && o != Cleared && o != Invalid && o != Deployment {
				return Plan{}, ErrTarget
			}
		}
	}
	p := Plan{candidates: map[string]Candidate{}}
	for _, f := range scalarSpecs {
		if err := scalar(s, t, &p, f); err != nil {
			return Plan{}, err
		}
	}
	// Do not touch provider identity: a cookie seen in a v6 database proves
	// neither the remote account nor a safe binding to the current 115 session.
	for _, k := range protectedFields {
		c, ok := t.Fields[k]
		if !ok || !validOrigin(c.Origin) {
			return Plan{}, ErrTarget
		}
		d, r := Protected, "provider_identity_must_be_bound_separately"
		if c.Origin == Stored || c.Origin == Deployment {
			d, r = Keep, "current_binding_protected"
		} else if c.Origin == Cleared {
			d, r = KeepClear, "explicit_clear_wins"
		} else if c.Origin == Invalid {
			d, r = Review, "target_unreadable"
		}
		p.Entries = append(p.Entries, Entry{Key: k, Evidence: "identity_policy", Decision: d, Reason: r, Current: c.Origin})
	}
	for _, k := range oldUnsupported {
		if _, ok := s.Config[k]; ok {
			p.Entries = append(p.Entries, Entry{Key: k, Evidence: "config.json", Decision: Unsupported, Reason: "no_lossless_dedicated_mapping"})
		}
	}
	if err := collections(s, t, &p); err != nil {
		return Plan{}, err
	}
	sort.Slice(p.Entries, func(i, j int) bool { return p.Entries[i].Key < p.Entries[j].Key })
	p.Counts = make(map[Decision]int)
	for _, entry := range p.Entries {
		p.Counts[entry.Decision]++
	}
	p.OtherConfigFields = s.OtherConfigFields
	// Binding commits to the exact supplied snapshot projection AND source file
	// evidence/target revision. It is a freshness check, NOT an authorization.
	// Values/labels are never printed. Reordering raw source rows invalidates a
	// preview safely; the frozen reader orders by stable key.
	data, err := json.Marshal(struct {
		Schema int
		S      Source
		T      Target
	}{1, s, t})
	if err != nil {
		return Plan{}, ErrInput
	}
	p.Binding = Binding{SourceConfigSHA256: s.Evidence.ConfigSHA256, SourceDatabaseSHA256: s.Evidence.DatabaseSHA256, SourceInstance: s.Evidence.SourceInstance, TargetInstance: t.Instance, PlanID: hash(data), TargetRevision: t.Revision, SourceCutoff: s.Evidence.Cutoff.UTC()}
	return p, nil
}
func collections(s Source, t Target, p *Plan) error {
	seen := map[string]bool{}
	add := func(kind, id string, enabled bool, d Decision, r string, draft Draft) error {
		// A malformed/duplicate primary key means no proven stable target. Never
		// silently re-key, merge rows, or return an input-controlled identifier.
		if !stableID.MatchString(id) {
			return ErrInput
		}
		key := kind + ":" + hash([]byte(id))
		if seen[key] {
			return ErrInput
		}
		seen[key] = true
		o := t.Collections[kind][id]
		if o == "" {
			o = Unset
		}
		switch {
		case o == Cleared:
			d, r = KeepClear, "target_tombstone"
		case o == Stored || o == Deployment:
			d, r = Keep, "target_record_exists"
		case o == Invalid || t.UncertainCollections[kind]:
			d, r = Review, "target_collection_unverified"
		}
		p.Entries = append(p.Entries, Entry{Key: key, Evidence: tables[kind], Decision: d, Reason: r, Current: o, WasEnabled: &enabled})
		if d == DisabledDraft {
			draft.Kind, draft.SourceID = kind, id
			p.candidates[key] = Candidate{Key: key, Draft: &draft}
		}
		return nil
	}
	peers := map[string]int{}
	for _, v := range s.Channels {
		peers[v.Peer]++
	}
	for _, v := range s.Channels {
		d, r := DisabledDraft, "bind_current_telegram_account"
		n, err := strconv.ParseInt(v.Peer, 10, 64)
		if err != nil || n < 1 || strconv.FormatInt(n, 10) != v.Peer || peers[v.Peer] != 1 || v.Trust < 0 || v.Trust > 100 || (v.Kind != "public" && v.Kind != "private") {
			d, r = Review, "channel_identity_or_settings_unproven"
		}
		if t.PeerIDs[v.Peer] {
			d, r = Keep, "peer_already_present"
		}
		if err := add("telegram_channels", v.ID, v.Enabled, d, r, Draft{Peer: v.Peer, Label: v.Title, Username: v.Username, Category: v.Category, SourceKind: v.Kind, Trust: v.Trust}); err != nil {
			return err
		}
	}
	for _, v := range s.Feeds {
		d, r := DisabledDraft, "rebind_private_feed_endpoint"
		// SQL stores only a display host. A new UUID in the same installation
		// might denote the same private endpoint; never compare host or titles.
		for id, origin := range t.Collections["external_sources"] {
			if id != v.ID && (origin == Stored || origin == Deployment || origin == Invalid) {
				d, r = Review, "current_feed_identity_unproven"
				break
			}
		}
		if v.Kind != "rss" && v.Kind != "torznab" {
			d, r = Unsupported, "unsupported_feed_type"
		} else if !v.HasPrivateReference {
			d, r = Credential, "no_verified_feed_credential_reference"
		}
		if err := add("external_sources", v.ID, v.Enabled, d, r, Draft{Label: v.Name, SourceKind: v.Kind}); err != nil {
			return err
		}
	}
	// The two defaults are NOT equivalent. Preserve known historical cron and
	// its source zone as inert evidence without translating into the v7 schedule.
	defaults := map[string][2]string{
		"subscription.reconcile": {"*/30 * * * *", "*/15 * * * *"},
		"resource.refresh":       {"15 */12 * * *", "0 */6 * * *"},
		"temp.organize":          {"40 4 * * *", "0 4 * * *"},
	}
	for _, v := range s.Schedules {
		d, r := DisabledDraft, "check_schedule_before_separate_activation"
		pair, ok := defaults[v.ID]
		switch {
		case !ok || (v.Cron != pair[0] && v.Cron != pair[1]):
			d, r = Unsupported, "schedule_semantics_not_proven"
		case s.ScheduleZone == "" || !safeZone(s.ScheduleZone):
			d, r = Review, "schedule_timezone_not_proven"
		case v.Cron == pair[0]:
			r = "preserve_legacy_schedule_for_manual_review"
		case s.ScheduleZone != t.ScheduleZone:
			d, r = Review, "schedule_timezone_not_proven"
		}
		if err := add("operation_schedule", v.ID, v.Enabled, d, r, Draft{Cron: v.Cron, Zone: s.ScheduleZone, LegacyScheduleNeedsReview: v.Cron == pair[0]}); err != nil {
			return err
		}
	}
	for _, v := range s.Inventories {
		d, r := DisabledDraft, "separate_scan_activation"
		if v.EverySeconds != 900 {
			d, r = Unsupported, "inventory_interval_not_supported"
		} else if !t.BoundRoots[v.RootID] {
			d, r = Rebind, "inventory_root_not_proven"
		}
		if err := add("inventory_schedule", v.RootID, v.Enabled, d, r, Draft{EverySeconds: v.EverySeconds}); err != nil {
			return err
		}
	}
	return nil
}

// AllowedConfigKey deliberately excludes lifecycle data (console/sessions,
// signing keys), credentials, computed defaults and unknown extensions.
func AllowedConfigKey(key string) bool {
	for _, f := range scalarSpecs {
		if f.key == key && f.kind != "private" {
			return true
		}
	}
	for _, k := range oldUnsupported {
		if k == key {
			return true
		}
	}
	return false
}
func AllowedCredentialRef(key string) bool {
	for _, f := range scalarSpecs {
		for _, ref := range f.refs {
			if key == ref {
				return true
			}
		}
	}
	return false
}
func safeZone(z string) bool {
	if z == "" {
		return true
	}
	if len(z) > 64 || z == "Local" || strings.HasPrefix(z, "/") || strings.Contains(z, "..") {
		return false
	}
	_, err := time.LoadLocation(z)
	return err == nil
}
