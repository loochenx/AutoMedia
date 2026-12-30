package offline

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestRequireIndependentRegularFrozenInputs(t *testing.T) {
	in, _ := fixture(t)
	for _, target := range []string{"v6", "v7", "manifest", "config", "index"} {
		t.Run(target, func(t *testing.T) {
			variant := in
			path := map[string]*string{"v6": &variant.V6DB, "v7": &variant.V7DB, "manifest": &variant.Manifest, "config": &variant.Config, "index": &variant.CredentialIndex}[target]
			original := *path
			alias := filepath.Join(t.TempDir(), filepath.Base(original))
			if e := os.Link(original, alias); e != nil {
				t.Fatal(e)
			}
			*path = alias
			if c, e := New(context.Background(), variant); !errors.Is(e, ErrGuard) {
				if c != nil {
					c.Close(false)
				}
				t.Fatal("shared inode accepted", e)
			}
			if e := os.Remove(alias); e != nil {
				t.Fatal(e)
			}
			if e := os.Symlink(original, alias); e != nil {
				t.Fatal(e)
			}
			if c, e := New(context.Background(), variant); !errors.Is(e, ErrGuard) {
				if c != nil {
					c.Close(false)
				}
				t.Fatal("link accepted", e)
			}
			if e := os.Remove(alias); e != nil {
				t.Fatal(e)
			}
			if e := os.Mkdir(alias, 0700); e != nil {
				t.Fatal(e)
			}
			if c, e := New(context.Background(), variant); !errors.Is(e, ErrGuard) {
				if c != nil {
					c.Close(false)
				}
				t.Fatal("directory accepted", e)
			}
		})
	}
}
func TestFrozenReadRequiresStableSourceUntilCopyCompletes(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "synthetic.frozen.db")
	put(t, path, []byte("synthetic-placeholder"))
	p, e := openPinned(path, true)
	if e != nil {
		t.Fatal(e)
	}
	defer p.close()
	alias := filepath.Join(dir, "alias")
	if e = os.Link(path, alias); e != nil {
		t.Fatal(e)
	}
	if p.stable() {
		t.Fatal("changed link count accepted")
	}
	if e = os.Remove(alias); e != nil {
		t.Fatal(e)
	}
	p2, e := openPinned(path, true)
	if e != nil {
		t.Fatal(e)
	}
	defer p2.close()
	put(t, path+"-shm", nil)
	if p2.stable() {
		t.Fatal("late sidecar accepted")
	}
	if e = os.Remove(path + "-shm"); e != nil {
		t.Fatal(e)
	}
	if e = os.Rename(path, path+".moved"); e != nil {
		t.Fatal(e)
	}
	put(t, path, []byte("synthetic-placeholder"))
	if p2.stable() {
		t.Fatal("replaced input path accepted")
	}
}

func TestReceiptReplayChecksOriginalTransactionAndCurrentEffects(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []string{"missingZero", "missingAfter", "wrongAfter", "wrongCount", "extra", "noLocalCommit", "deletedDraft", "mutatedDraft", "staleRevision", "deletedReceipt"} {
		t.Run(tc, func(t *testing.T) {
			in, m := fixture(t)
			c, e := New(ctx, in)
			if e != nil {
				t.Fatal(e)
			}
			defer c.Close(false)
			plan, e := c.Preview(ctx)
			if e != nil {
				t.Fatal(e)
			}
			id := plan.Binding.PlanID
			keys := []string{"telegram_channels:" + sum([]byte("old-ch"))}
			r, e := c.Apply(ctx, id, m.V7Revision, in.V7Instance, keys)
			if e != nil || r.Scalars != 0 || r.Drafts != 1 || r.After != m.V7Revision {
				t.Fatal(r, e)
			}
			var edit string
			switch tc {
			case "missingZero":
				edit = "json_remove(value_json,'$.scalarCount')"
			case "missingAfter":
				edit = "json_remove(value_json,'$.afterRevision')"
			case "wrongAfter":
				edit = "json_set(value_json,'$.afterRevision',999)"
			case "wrongCount":
				edit = "json_set(value_json,'$.disabledDraftCount',0)"
			case "extra":
				edit = "json_set(value_json,'$.unexpected',0)"
			case "noLocalCommit":
				clear(c.committed)
			case "deletedDraft":
				_, e = c.sql.Exec("DELETE FROM app_config WHERE section=?", draftSection)
			case "mutatedDraft":
				_, e = c.sql.Exec(`UPDATE app_config SET value_json=json_set(value_json,'$.trust',20) WHERE section=?`, draftSection)
			case "staleRevision":
				_, e = c.sql.Exec(`UPDATE app_config SET value_json=json_set(value_json,'$.revision',42) WHERE key='v7-registry-meta'`)
			case "deletedReceipt":
				_, e = c.sql.Exec("DELETE FROM app_config WHERE section=?", receiptSection)
			}
			if e != nil {
				t.Fatal(e)
			}
			if edit != "" {
				_, e = c.sql.Exec("UPDATE app_config SET value_json="+edit+" WHERE section=?", receiptSection)
				if e != nil {
					t.Fatal(e)
				}
			}
			snapshot := func() []byte {
				var s string
				if e := c.sql.QueryRow(`SELECT json_group_array(json_array(section,key,value_json,updated_at) ORDER BY section,key) FROM app_config`).Scan(&s); e != nil {
					t.Fatal(e)
				}
				return []byte(s)
			}
			before := snapshot()
			if got, e := c.Apply(ctx, id, m.V7Revision, in.V7Instance, keys); e == nil || got != (Receipt{}) {
				t.Fatal("invalid replay returned receipt", got, e)
			}
			if !bytes.Equal(before, snapshot()) {
				t.Fatal("invalid replay wrote partial data")
			}
		})
	}
}
func TestReplayVerifiesActualScalarImage(t *testing.T) {
	ctx := context.Background()
	in, m := fixture(t)
	c, e := New(ctx, in)
	if e != nil {
		t.Fatal(e)
	}
	defer c.Close(false)
	plan, e := c.Preview(ctx)
	if e != nil {
		t.Fatal(e)
	}
	only := []string{"logBufferSize"}
	if _, e := c.Apply(ctx, plan.Binding.PlanID, m.V7Revision, in.V7Instance, only); e != nil {
		t.Fatal(e)
	}
	var raw []byte
	if e = c.sql.QueryRow("SELECT value_json FROM app_config WHERE section='runtime_settings' AND key='v7'").Scan(&raw); e != nil {
		t.Fatal(e)
	}
	var m2 map[string]any
	if e = json.Unmarshal(raw, &m2); e != nil {
		t.Fatal(e)
	}
	m2["logBufferSize"] = 4000
	raw, e = json.Marshal(m2)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = c.sql.Exec("UPDATE app_config SET value_json=? WHERE section='runtime_settings' AND key='v7'", string(raw)); e != nil {
		t.Fatal(e)
	}
	if _, e = c.Apply(ctx, plan.Binding.PlanID, m.V7Revision, in.V7Instance, only); e == nil {
		t.Fatal("changed scalar accepted")
	}
}
