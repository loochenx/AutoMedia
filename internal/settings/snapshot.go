package settings

import (
	"encoding/json"
	"fmt"
	"net/url"
)

type attribute struct {
	State  string `json:"state"`
	Source string `json:"source"`
}
type Snapshot struct {
	Revision int64 `json:"revision"`
	values   map[string]any
	attrs    map[string]attribute
	skipped  []string
}

// Runtime getters can return credentials. Never log or serve their results without redaction.
func (s Snapshot) String(k string) string {
	v, _ := s.effective(k).(string)
	if k == "embyMediaRoot" && v == "" {
		return s.String("localMediaRoot")
	}
	return v
}
func (s Snapshot) Bool(k string) bool { v, _ := s.effective(k).(bool); return v }
func (s Snapshot) Int(k string) int   { v, _ := s.effective(k).(int); return v }
func (s Snapshot) State(k string) string {
	if a, ok := s.attrs[k]; ok {
		return a.State
	}
	return "unset"
}
func (s Snapshot) Source(k string) string {
	if a, ok := s.attrs[k]; ok {
		return a.Source
	}
	return "default"
}
func (s Snapshot) BootstrapSkipped() []string { return append([]string(nil), s.skipped...) }
func (s Snapshot) effective(k string) any {
	if v, ok := s.values[k]; ok {
		return v
	}
	return fields[k].def
}

type PublicField struct {
	Value           any    `json:"value,omitempty"`
	State           string `json:"state"`
	Source          string `json:"source"`
	Configured      bool   `json:"configured"`
	Sensitive       bool   `json:"sensitive"`
	RestartRequired bool   `json:"restartRequired"`
	Supported       bool   `json:"supported"`
}

func (s Snapshot) Public() map[string]PublicField {
	m := make(map[string]PublicField, len(fields))
	for k, f := range fields {
		val := s.effective(k)
		if k == "embyMediaRoot" {
			val = s.String(k)
		}
		sensitive := f.sensitive
		if f.kind == "url" || f.kind == "play" {
			if u, e := url.Parse(s.String(k)); e != nil || u.User != nil || u.RawQuery != "" || u.ForceQuery {
				sensitive = true
			}
		}
		if sensitive {
			val = nil
		}
		m[k] = PublicField{Value: val, State: s.State(k), Source: s.Source(k), Configured: s.State(k) == "stored", Sensitive: sensitive, RestartRequired: f.restart, Supported: !f.unsupported}
	}
	return m
}
func (s Snapshot) GoString() string { return "settings.Snapshot{redacted}" }

type Change struct {
	Key   string
	Value json.RawMessage
	Clear bool
}

func (s Snapshot) Format(w fmt.State, verb rune) { fmt.Fprint(w, "settings.Snapshot{redacted}") }
func (c Change) Format(w fmt.State, verb rune)   { fmt.Fprint(w, "settings.Change{redacted}") }

// A mutation is private; accidental JSON serialization must not expose its raw value.
func (Change) MarshalJSON() ([]byte, error) { return nil, ErrInvalid }
