package configmigration

import (
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"context"
	"encoding/json"
	"errors"
	"testing"
)

func TestReadOnlyRegistryBinding(t *testing.T) {
	ctx := context.Background()
	ds, e := db.OpenDualStore(ctx, t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	st := settings.New(ds.Core)
	s, w := baseline()
	snap, e := st.Bootstrap(ctx, func(k string) (string, bool) {
		v, ok := map[string]string{"AUTOMEDIA_CLOUD_TEMP_ROOT": "/existing", "AUTOMEDIA_PANSOU_TOKEN": "mock-token"}[k]
		return v, ok
	})
	if e != nil {
		t.Fatal(e)
	}
	snap, e = st.Apply(ctx, snap.Revision, []settings.Change{{Key: "redirectBaseURL", Clear: true}})
	if e != nil {
		t.Fatal(e)
	}
	s.Config = map[string]json.RawMessage{"tempDir": json.RawMessage(`"/existing"`), "targetDir": json.RawMessage(`"/existing/nested"`), "redirectBaseURL": json.RawMessage(`"https://old.invalid"`), "pansouAPIAddress": json.RawMessage(`"https://different.invalid"`), "jobRetentionDays": json.RawMessage("90"), "logBufferSize": json.RawMessage("5000")}
	s.Feeds = []Feed{{ID: "old", Kind: "rss", HasPrivateReference: true, Enabled: true}}
	p, e := RegistryPreview(s, snap, w)
	if e != nil {
		t.Fatal(e)
	}
	for k, want := range map[string]Decision{"tempDir": Equivalent, "targetDir": Review, "redirectBaseURL": KeepClear, "pansouAPIAddress": Review, "jobRetentionDays": Unsupported, "logBufferSize": Recover} {
		if got := lookup(t, p, k).Decision; got != want {
			t.Fatalf("%s: %s not %s", k, got, want)
		}
	}
	if lookup(t, p, "tempDir").Current != Deployment {
		t.Fatal("lost actual env origin")
	}
	ch, dr, e := ResolveRegistry(s, snap, w, p.Binding, []string{"logBufferSize", "external_sources:" + hash([]byte("old"))})
	if e != nil || len(ch) != 1 || ch[0].Key != "logBufferSize" || len(dr) != 1 || dr[0].SourceID != "old" || dr[0].SourceKind != "rss" {
		t.Fatal("selection not resolved")
	}
	post, e := st.Read(ctx)
	if e != nil || post.Revision != snap.Revision || post.State("logBufferSize") != "unset" {
		t.Fatal("preview mutated registry")
	}
	tgt, e := registryTarget(snap, w)
	if e != nil {
		t.Fatal(e)
	}
	offline, e := Preview(s, tgt)
	if e != nil {
		t.Fatal(e)
	}
	if _, _, e := ResolveRegistry(s, snap, w, offline.Binding, []string{"logBufferSize"}); !errors.Is(e, ErrChanged) {
		t.Fatal("trusted offline ticket")
	}
	if _, _, e := ResolveRegistry(s, snap, w, p.Binding, []string{"targetDir"}); !errors.Is(e, ErrSelection) {
		t.Fatal("accepted conflicting root")
	}
	changed, e := st.Apply(ctx, snap.Revision, []settings.Change{{Key: "logBufferSize", Value: json.RawMessage("2000")}})
	if e != nil {
		t.Fatal(e)
	}
	if _, _, e := ResolveRegistry(s, changed, w, p.Binding, []string{"logBufferSize"}); !errors.Is(e, ErrChanged) {
		t.Fatal("accepted stale registry")
	}
}
func TestSelectedScalarCrossFieldValidation(t *testing.T) {
	ctx := context.Background()
	ds, e := db.OpenDualStore(ctx, t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	snap, e := settings.New(ds.Core).Bootstrap(ctx, func(string) (string, bool) { return "", false })
	if e != nil {
		t.Fatal(e)
	}
	s, w := baseline()
	s.Config = map[string]json.RawMessage{"tempDir": json.RawMessage(`"/shared"`), "targetDir": json.RawMessage(`"/shared/nested"`)}
	p, e := RegistryPreview(s, snap, w)
	if e != nil {
		t.Fatal(e)
	}
	if lookup(t, p, "tempDir").Decision != Recover || lookup(t, p, "targetDir").Decision != Recover {
		t.Fatal("unexpected individual eligibility")
	}
	if ch, dr, e := ResolveRegistry(s, snap, w, p.Binding, []string{"tempDir", "targetDir"}); !errors.Is(e, ErrSelection) || ch != nil || dr != nil {
		t.Fatal("accepted combined conflict / partial plan")
	}
}
