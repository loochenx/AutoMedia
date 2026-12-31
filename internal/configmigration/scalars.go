package configmigration

import (
	"bytes"
	"encoding/json"
	"net/url"
	"path"
	"slices"
	"strings"
	"unicode"
)

type spec struct {
	key, kind string
	refs      []string
}

var scalarSpecs = []spec{
	{"tempDir", "path", nil}, {"targetDir", "path", nil}, {"localMediaRoot", "path", nil},
	{"redirectBaseURL", "url", nil}, {"tmdbAPIBaseURL", "url", nil}, {"tmdbUseProxy", "bool", nil},
	{"pansouAPIAddress", "url", nil}, {"httpProxy", "private-setting", nil},
	{"tmdbAPIKey", "private", []string{"tmdb.api_key"}}, {"pansouToken", "private", []string{"pansou.api_token", "pansou.token"}},
	{"tgBotToken", "private", []string{"telegram.bot.token"}}, {"tgChatId", "private", []string{"telegram.bot.chat.default"}},
	{"telegramAPIId", "private", []string{"telegram.user.api_id"}}, {"telegramAPIHash", "private", []string{"telegram.user.api_hash"}},
	{"enableTgNotify", "gate", nil}, {"enableTgIntake", "gate", nil},
	{"resourcePrewarmScope", "policy", nil}, {"organizeDedupeRule", "policy", nil},
	{"jobRetentionDays", "integer", nil}, {"taskEventRetentionDays", "integer", nil}, {"logBufferSize", "integer", nil},
}
var protectedFields = []string{"pan115Cookie", "pan115DriveId", "pan115UserAgent", "pan115LoginApp"}
var oldUnsupported = []string{"assetDelivery", "inventory", "strReplaceRules", "monitoredTgChannels", "cloudPathPickerResetVersion"}

func validOrigin(o Origin) bool {
	return o == Unset || o == Stored || o == Deployment || o == Cleared || o == Invalid
}
func safeString(s string) bool {
	return strings.TrimSpace(s) == s && len(s) > 0 && len(s) <= 4096 && strings.IndexFunc(s, unicode.IsControl) < 0
}

// Only canonical values in BOTH v6 and v7 are candidates. Explicit null or
// empty backup values never clear a working/new value. Compare before applying
// capability gates, so presentation can distinguish stored from effective.
func value(f spec, b json.RawMessage) (json.RawMessage, Decision, string) {
	if len(b) == 0 {
		return nil, Missing, "no_source_value"
	}
	if bytes.Equal(bytes.TrimSpace(b), []byte("null")) {
		return nil, Review, "source_null_not_clear"
	}
	switch f.kind {
	case "bool", "gate":
		var v bool
		if json.Unmarshal(b, &v) != nil {
			return nil, Review, "invalid_type"
		}
		raw, _ := json.Marshal(v)
		if f.kind == "gate" && v {
			return raw, Activation, "requires_separate_activation"
		}
		return raw, Recover, "compatible"
	case "integer":
		var n int
		if json.Unmarshal(b, &n) != nil {
			return nil, Review, "invalid_type"
		}
		options := map[string][]int{"jobRetentionDays": {0, 10, 30, 90, 365}, "taskEventRetentionDays": {0, 30, 90, 365}, "logBufferSize": {500, 2000, 5000, 10000}}
		if !slices.Contains(options[f.key], n) {
			return nil, Unsupported, "not_a_v68_choice"
		}
		raw, _ := json.Marshal(n)
		return raw, Recover, "compatible"
	case "private-setting":
		var s string
		if json.Unmarshal(b, &s) != nil {
			return nil, Review, "invalid_type"
		}
		if s == "" {
			return nil, Missing, "empty_source_value"
		}
		return nil, Credential, "private_endpoint_requires_local_binding"
	}
	var s string
	if json.Unmarshal(b, &s) != nil {
		return nil, Review, "invalid_type"
	}
	if s == "" {
		return nil, Missing, "empty_source_value"
	}
	if !safeString(s) {
		return nil, Review, "invalid_text"
	}
	switch f.kind {
	case "path":
		if !strings.HasPrefix(s, "/") || s == "/" || path.Clean(s) != s || strings.Contains(s, "\\") {
			return nil, Review, "invalid_path"
		}
	case "url":
		u, err := url.Parse(s)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.Opaque != "" {
			return nil, Review, "invalid_url"
		}
		if u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.ForceQuery {
			return nil, Credential, "private_endpoint_requires_local_binding"
		}
	case "policy":
		options := map[string][]string{"resourcePrewarmScope": {"subscriptions", "missing", "disabled"}, "organizeDedupeRule": {"quality", "size"}}
		if !slices.Contains(options[f.key], s) {
			return nil, Unsupported, "policy_has_no_exact_equivalent"
		}
	}
	raw, _ := json.Marshal(s)
	return raw, Recover, "compatible"
}
func scalar(s Source, t Target, p *Plan, f spec) error {
	c, ok := t.Fields[f.key]
	if !ok || !validOrigin(c.Origin) {
		return ErrTarget
	}
	e := Entry{Key: f.key, Evidence: "config.json", Current: c.Origin}
	var raw json.RawMessage
	if f.kind == "private" {
		e.Evidence = "credential_index"
		e.Decision, e.Reason = Missing, "no_source_reference"
		for _, ref := range f.refs {
			if s.CredentialPresence[ref] {
				e.Decision, e.Reason = Credential, "presence_only_no_secret_import"
				break
			}
		}
	} else {
		raw, e.Decision, e.Reason = value(f, s.Config[f.key])
	}
	if e.Decision != Missing {
		switch c.Origin {
		case Invalid:
			e.Decision, e.Reason = Review, "target_unreadable"
		case Cleared:
			e.Decision, e.Reason = KeepClear, "explicit_clear_wins"
		case Stored, Deployment:
			e.Decision, e.Reason = Keep, "current_value_protected"
			if raw != nil {
				canon, _, _ := value(f, c.Value)
				if canon != nil && bytes.Equal(canon, raw) {
					e.Decision, e.Reason = Equivalent, "same_value"
				}
			}
		case Unset:
			if e.Decision == Recover && !c.Supported {
				e.Decision, e.Reason = Unsupported, "no_active_runtime_consumer"
			}
		}
	}
	if e.Decision == Recover {
		p.candidates[f.key] = Candidate{Key: f.key, Value: raw}
	}
	p.Entries = append(p.Entries, e)
	return nil
}
