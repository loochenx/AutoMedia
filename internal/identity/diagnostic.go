package identity

import (
	"encoding/json"
	"time"
)

// DiagnosticBundle is a sanitized single-work JSON snapshot that can be dropped
// straight into Go Golden Fixture tests to reproduce any matching issue in seconds.
type DiagnosticBundle struct {
	ExportedAt string          `json:"exported_at"`
	Work       WorkContext     `json:"work"`
	Inputs     []ResolveInput  `json:"inputs"`
	Results    []ResolveResult `json:"results"`
}

func ExportDiagnosticBundle(ctx WorkContext, inputs []ResolveInput) DiagnosticBundle {
	if inputs == nil {
		inputs = make([]ResolveInput, 0)
	}
	results := make([]ResolveResult, 0, len(inputs))
	for _, in := range inputs {
		results = append(results, ResolveDeterministically(ctx, in))
	}
	return DiagnosticBundle{
		ExportedAt: time.Now().UTC().Format(time.RFC3339),
		Work:       ctx,
		Inputs:     inputs,
		Results:    results,
	}
}

func (b DiagnosticBundle) MarshalIndented() ([]byte, error) {
	return json.MarshalIndent(b, "", "  ")
}

// DryRunAction previews a single file resolution without mutating cloud or local storage.
type DryRunAction struct {
	RawFilename        string `json:"raw_filename"`
	Matched            bool   `json:"matched"`
	CanonicalEpisodeID string `json:"canonical_episode_id,omitempty"`
	WillMove           bool   `json:"will_move"`
	Reason             string `json:"reason"`
}

// DryRunOrganize simulates selective extraction against wantedEpisodes in pure memory.
func DryRunOrganize(ctx WorkContext, sourceOrigin string, filenames []string, wantedEpisodes map[string]bool) []DryRunAction {
	actions := make([]DryRunAction, 0, len(filenames))
	for _, name := range filenames {
		res := ResolveDeterministically(ctx, ResolveInput{
			SourceOrigin: sourceOrigin,
			RawText:      name,
		})
		if !res.Matched {
			actions = append(actions, DryRunAction{
				RawFilename: name,
				Matched:     false,
				WillMove:    false,
				Reason:      res.Reason,
			})
			continue
		}
		wanted := wantedEpisodes[res.CanonicalEpisodeID]
		reason := "selected_for_move"
		if !wanted {
			reason = "skipped_not_wanted"
		}
		actions = append(actions, DryRunAction{
			RawFilename:        name,
			Matched:            true,
			CanonicalEpisodeID: res.CanonicalEpisodeID,
			WillMove:           wanted,
			Reason:             reason,
		})
	}
	return actions
}
