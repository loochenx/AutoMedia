// Package configmigration previews restoration of v6.8 settings. It never writes
// to the DB/filesystem, activates jobs, or talks to a provider.
package configmigration

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"
)

var (
	ErrEvidence  = errors.New("配置备份证据不完整，未生成预览")
	ErrTarget    = errors.New("目标配置快照不完整，未生成预览")
	ErrInput     = errors.New("配置预览输入无效")
	ErrChanged   = errors.New("预览已过期，请重新核对")
	ErrSelection = errors.New("选择的项目不可恢复")
)

// Digest fields identify the immutable source files or the trusted presence-only
// credential index. An upstream reader must verify actual file digests, WAL-free
// cold backup consistency and instance ownership, not accept browser assertions.
type Evidence struct {
	SourceInstance                                      string
	Cutoff                                              time.Time
	ConfigSHA256, DatabaseSHA256, CredentialIndexSHA256 string
}
type Channel struct {
	ID, Peer, Title, Username, Kind, Category string
	Trust                                     int
	Enabled                                   bool
}
type Feed struct {
	ID, Name, Kind                                                  string
	Enabled, HasPrivateReference, TokenConfigured, EnclosureEnabled bool
}
type Schedule struct {
	ID, Cron string
	Enabled  bool
}
type Inventory struct {
	RootID       string
	EverySeconds int
	Enabled      bool
}

// Private keys: presence only. Never decode a secret value, URL bundle,
// current session, admin hash, or signing key into this type.
type Source struct {
	Evidence           Evidence
	Config             map[string]json.RawMessage
	CredentialPresence map[string]bool
	Channels           []Channel
	Feeds              []Feed
	Schedules          []Schedule
	Inventories        []Inventory
	ScheduleZone       string
	OtherConfigFields  int
}
type Origin string

const (
	Unset      Origin = "unset"
	Stored     Origin = "stored"
	Cleared    Origin = "cleared"
	Deployment Origin = "deployment"
	Invalid    Origin = "invalid"
)

type Current struct {
	Origin    Origin
	Value     json.RawMessage
	Supported bool
}

// Collections must include the identities of every live/deleted record; if
// deletions cannot be proven, the target is incomplete and planning fails.
type Target struct {
	Instance string
	Revision int64
	Complete bool
	Fields   map[string]Current
	// maps kind -> stable database key -> current origin. Missing keys mean absent.
	Collections map[string]map[string]Origin
	// Existing logical peer/feed identities with a different stable ID block
	// draft recreation. The adapter may conservatively deny whole groups.
	PeerIDs              map[string]bool
	UncertainCollections map[string]bool
	BoundRoots           map[string]bool
	ScheduleZone         string
}
type Decision string

const (
	Missing       Decision = "absent_in_backup"
	Recover       Decision = "can_restore"
	Equivalent    Decision = "already_matches"
	Keep          Decision = "keep_current"
	KeepClear     Decision = "keep_explicit_clear"
	Unsupported   Decision = "unsupported"
	Credential    Decision = "needs_credential"
	DisabledDraft Decision = "disabled_draft"
	Rebind        Decision = "needs_binding"
	Activation    Decision = "separate_activation"
	Review        Decision = "review"
)

const Protected Decision = "out_of_scope"

type Entry struct {
	Key      string   `json:"key"`
	Evidence string   `json:"evidence"`
	Decision Decision `json:"decision"`
	Reason   string   `json:"reason"`
	Current  Origin   `json:"current"`
	// For collections only; never an invitation to activate a source.
	WasEnabled *bool `json:"wasEnabled,omitempty"`
}
type Binding struct {
	SourceConfigSHA256   string    `json:"sourceConfigDigest"`
	SourceDatabaseSHA256 string    `json:"sourceDatabaseDigest"`
	SourceInstance       string    `json:"sourceInstance"`
	TargetInstance       string    `json:"targetInstance"`
	PlanID               string    `json:"planId"`
	TargetRevision       int64     `json:"targetRevision"`
	SourceCutoff         time.Time `json:"sourceCutoff"`
}
type Plan struct {
	Binding           Binding          `json:"binding"`
	Counts            map[Decision]int `json:"counts"`
	OtherConfigFields int              `json:"unmappedConfigFields"`
	Entries           []Entry          `json:"entries"`
	candidates        map[string]Candidate
}

// A Draft is a reference to a source row, NOT a runnable channel/feed/schedule.
// W2 must store it separately from live workers, and revalidate before binding.
type Draft struct {
	Kind, SourceID string
	// No Enabled, owner, access hash, cursor, raw URL/token, last/next runtime,
	// or executable payload exists in this type. These are inert metadata only.
	Peer, Label, Username, Category, SourceKind, Cron, Zone string
	Trust, EverySeconds                                     int
	LegacyScheduleNeedsReview                               bool // evidence only; not an executable v7 rule
}

func (Draft) MarshalJSON() ([]byte, error) { return nil, ErrSelection }
func (Draft) Format(f fmt.State, _ rune)   { fmt.Fprint(f, "(private disabled draft)") }

// Candidate is private to the trusted executor; JSON responses must use Plan.
type Candidate struct {
	Key   string
	Value json.RawMessage
	Draft *Draft
}

func (Candidate) MarshalJSON() ([]byte, error) { return nil, ErrSelection }
func (Candidate) Format(f fmt.State, _ rune)   { fmt.Fprint(f, "(private recovery candidate)") }
func (Source) Format(f fmt.State, _ rune)      { fmt.Fprint(f, "(private source projection)") }
func (Target) Format(f fmt.State, _ rune)      { fmt.Fprint(f, "(private target projection)") }
func (Candidate) GoString() string             { return "(private recovery candidate)" }

// Resolve re-builds on the current trusted snapshots. Callers must also check
// revisions/collection facts again inside the future write transaction. This
// library cannot update any data. No partial selections on failure.
func Resolve(s Source, t Target, b Binding, keys []string) ([]Candidate, error) {
	p, e := Preview(s, t)
	if e != nil {
		return nil, e
	}
	return p.resolve(b, keys)
}
func (p Plan) resolve(b Binding, keys []string) ([]Candidate, error) {
	b.SourceCutoff = b.SourceCutoff.UTC()
	if p.Binding != b {
		return nil, ErrChanged
	}
	if len(keys) == 0 {
		return nil, ErrSelection
	}
	seen := map[string]bool{}
	out := make([]Candidate, 0, len(keys))
	for _, k := range keys {
		c, ok := p.candidates[k]
		if !ok || seen[k] {
			return nil, ErrSelection
		}
		seen[k] = true
		out = append(out, c)
	}
	return out, nil
}

var digest = regexp.MustCompile("^[0-9a-f]{64}$")
var stableID = regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")

func hash(b []byte) string { d := sha256.Sum256(b); return hex.EncodeToString(d[:]) }
func (e Evidence) valid() bool {
	return digest.MatchString(e.SourceInstance) && !e.Cutoff.IsZero() && digest.MatchString(e.ConfigSHA256) && digest.MatchString(e.DatabaseSHA256) && digest.MatchString(e.CredentialIndexSHA256)
}

func (p Plan) Format(w fmt.State, _ rune) {
	fmt.Fprintf(w, "(redacted configuration preview: %d entries)", len(p.Entries))
}
