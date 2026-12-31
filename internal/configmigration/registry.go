package configmigration

import (
	"automedia/internal/settings"
	"encoding/json"
)

// RegistryPreview overlays ONLY a real, initialized authoritative snapshot.
// The caller supplies a separate trusted instance + collection witness. For W2
// do not publish / accept the private Envelope or treat the offline fixture
// PlanID as an authorization. Use the same core DB revision for all witnesses.
func RegistryPreview(s Source, snap settings.Snapshot, witness Target) (Plan, error) {
	t, err := registryTarget(snap, witness)
	if err != nil {
		return Plan{}, err
	}
	p, err := Preview(s, t)
	if err != nil {
		return Plan{}, err
	}
	for i := range p.Entries {
		row := &p.Entries[i]
		if row.Decision != Recover {
			continue
		}
		c := p.candidates[row.Key]
		if _, err := snap.Preview([]settings.Change{{Key: c.Key, Value: c.Value}}); err != nil {
			p.Counts[Recover]--
			p.Counts[Review]++
			row.Decision, row.Reason = Review, "registry_constraints_reject_value"
			delete(p.candidates, c.Key)
		}
	}
	// Domain-separated: a plan from the unauthenticated simulation command is
	// never a usable ticket for the trusted registry-based execution adapter.
	rows, _ := json.Marshal(p.Entries)
	p.Binding.PlanID = hash(append([]byte("registry-preview:v1:"+p.Binding.PlanID+":"), rows...))
	return p, nil
}

func registryTarget(s settings.Snapshot, t Target) (Target, error) {
	if s.Revision < 1 {
		return Target{}, ErrTarget
	}
	public := s.Public()
	t.Revision = s.Revision
	t.Fields = map[string]Current{}
	keys := append([]string(nil), protectedFields...)
	for _, f := range scalarSpecs {
		keys = append(keys, f.key)
	}
	for _, k := range keys {
		field, ok := public[k]
		if !ok {
			return Target{}, ErrTarget
		}
		o := Origin(field.State)
		if !validOrigin(o) {
			return Target{}, ErrTarget
		}
		if o == Stored && field.Source == "legacy-env" {
			o = Deployment
		}
		c := Current{Origin: o, Supported: field.Supported && !field.Sensitive}
		if (o == Stored || o == Deployment) && !field.Sensitive && field.Value != nil {
			var err error
			c.Value, err = json.Marshal(field.Value)
			if err != nil {
				return Target{}, ErrTarget
			}
		}
		// Provider identity/settings (including login end) are outside this mapper.
		for _, protected := range protectedFields {
			if protected == k {
				c.Value = nil
				break
			}
		}
		t.Fields[k] = c
	}
	for _, k := range s.BootstrapSkipped() {
		if c, ok := t.Fields[k]; ok && c.Origin == Unset {
			c.Origin = Invalid
			t.Fields[k] = c
		}
	}
	return t, nil
}

// ResolveRegistry returns validated, inert data only. A future writer MUST
// refresh witnesses under lock and use settings.ApplyTx(...,settings.SourceV6)
// rather than serializing the preview or calling this as a write endpoint.
// A draft has no Enabled, schedule runtime, token, or provider session fields.
func ResolveRegistry(s Source, snap settings.Snapshot, t Target, b Binding, keys []string) ([]settings.Change, []Draft, error) {
	p, err := RegistryPreview(s, snap, t)
	if err != nil {
		return nil, nil, err
	}
	candidates, err := p.resolve(b, keys)
	if err != nil {
		return nil, nil, err
	}
	var changes []settings.Change
	var drafts []Draft
	for _, c := range candidates {
		if c.Draft != nil {
			drafts = append(drafts, *c.Draft)
		} else {
			changes = append(changes, settings.Change{Key: c.Key, Value: c.Value})
		}
	}
	if len(changes) > 0 {
		if _, err := snap.Preview(changes); err != nil {
			return nil, nil, ErrSelection
		}
	}
	return changes, drafts, nil
}
