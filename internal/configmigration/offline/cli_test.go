package offline

import (
	"automedia/internal/configmigration"
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

func TestRehearseCLIRequiresReviewedExplicitSelection(t *testing.T) {
	if testing.Short() {
		t.Skip("offline command integration")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	bin := filepath.Join(t.TempDir(), "rehearse")
	build := exec.CommandContext(ctx, "go", "build", "-o", bin, "../../../cmd/automedia-rehearse-config")
	build.Env = append(os.Environ(), "GOPROXY=off", "GOSUMDB=off", "GOTOOLCHAIN=local")
	if b, e := build.CombinedOutput(); e != nil {
		t.Fatalf("build isolated CLI: %s", b)
	}
	in, m := fixture(t)
	args := []string{"--manifest", in.Manifest, "--manifest-sha256", in.ManifestSHA256, "--v6-db", in.V6DB, "--v7-db", in.V7DB, "--config", in.Config, "--credential-index", in.CredentialIndex, "--target-instance", in.V7Instance}
	out, e := exec.CommandContext(ctx, bin, args...).Output()
	if e != nil {
		t.Fatal("preview failed:", e)
	}
	var p configmigration.Plan
	if json.Unmarshal(out, &p) != nil || p.Counts[configmigration.Recover] != 1 {
		t.Fatal("invalid preview response")
	}
	approval := append(append([]string(nil), args...), "--approve-plan", p.Binding.PlanID, "--expected-revision", strconv.FormatInt(m.V7Revision, 10))
	if exec.CommandContext(ctx, bin, approval...).Run() == nil {
		t.Fatal("accepted no selected items")
	}
	out, e = exec.CommandContext(ctx, bin, append(approval, "--select", "logBufferSize")...).Output()
	if e != nil {
		t.Fatal("apply to new copy failed:", e)
	}
	var result struct {
		Receipt        Receipt
		NewOfflineCopy string
	}
	if json.Unmarshal(out, &result) != nil || result.Receipt.Scalars != 1 || result.Receipt.Drafts != 0 || result.NewOfflineCopy == "" || result.NewOfflineCopy == in.V7DB || filepath.Base(result.NewOfflineCopy) != "core.rehearsal.db" {
		t.Fatal("unexpected copy result")
	}
	if result.Receipt.After != m.V7Revision+1 || m.V7DatabaseSHA256 != sum(bytesFile(t, in.V7DB)) {
		t.Fatal("revision/source changed")
	}
	t.Cleanup(func() { _ = os.RemoveAll(filepath.Dir(result.NewOfflineCopy)) })
}
