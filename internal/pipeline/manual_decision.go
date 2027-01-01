package pipeline

import (
	"context"
	"encoding/json"
	"strings"

	"automedia/internal/adapter/storage"
)

// ManualDecision is created only by the authenticated, consumed review plan.
// Never constructed by parsers, automatic subscriptions, share receive or wash.
type ManualDecision struct {
	EpisodeID string
	Validate  func(context.Context) error
}

func IsManualVideoLeaf(f storage.RemoteFile) bool {
	return f.Provider == "pan115" && !f.IsDir && isVideoFileName(f.Name) &&
		!strings.ContainsAny(f.Name, "/\\\x00") && strings.TrimSpace(f.RemoteID) != "" &&
		strings.TrimSpace(f.ParentID) != "" && f.SizeBytes > 0 && strings.TrimSpace(f.ProviderMeta["pickcode"]) != ""
}

func sameManualFile(a, b storage.RemoteFile) bool {
	x, e := json.Marshal(a)
	y, e2 := json.Marshal(b)
	return e == nil && e2 == nil && string(x) == string(y)
}

func (req BatchExecutionRequest) decidedCoordinate(ctx context.Context, f storage.RemoteFile) (string, bool) {
	d := req.ManualDecision
	if req.Mode != storage.AcquireLocalAdopt || d == nil || d.Validate == nil || len(req.SelectedFiles) != 1 || len(req.Targets) != 1 || !IsManualVideoLeaf(f) {
		return "", false
	}
	exp, ok := req.SelectedFiles[d.EpisodeID]
	t, found := req.Targets[d.EpisodeID]
	if !ok || !found || t.CanonicalEpisodeID != d.EpisodeID || t.ReplaceRemoteID != "" || !sameManualFile(exp, f) || d.Validate(ctx) != nil {
		return "", false
	}
	return d.EpisodeID, true
}
