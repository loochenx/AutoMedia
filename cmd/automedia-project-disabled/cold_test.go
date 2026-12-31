package main

import (
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type coldFixture struct {
	t         *testing.T
	dir, path string
	host      []byte
	p         projection
	state     containerData
}

func newColdFixture(t *testing.T) *coldFixture {
	t.Helper()
	dir, e := filepath.EvalSymlinks(t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	if e = os.Chmod(dir, 0700); e != nil {
		t.Fatal(e)
	}
	ctx := context.Background()
	ds, e := db.OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	e = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `INSERT INTO app_config VALUES('runtime_settings','v7','{"telegramAPIId":"123","telegramAPIHash":"FAKE-APP-HASH"}','fixture')`)
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	s := settings.New(ds.Core)
	st, e := s.Bootstrap(ctx, nil)
	if e != nil {
		t.Fatal(e)
	}
	_, e = s.Apply(ctx, st.Revision, []settings.Change{{Key: "observeSubscriptionAiring", Value: json.RawMessage("true")}})
	if e != nil {
		t.Fatal(e)
	}
	e = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `INSERT INTO app_config VALUES('telegram_session','mtproto',?,'fixture')`, fakeSession())
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	if e = ds.Close(ctx); e != nil {
		t.Fatal(e)
	}
	path := filepath.Join(dir, "core.db")
	f := &coldFixture{t: t, dir: dir, path: path, host: []byte("mock-host-id"), p: exampleProj(), state: containerData{ID: strings.Repeat("f", 64), Name: "/automedia", Status: "exited", Mounts: []mountedData{{Type: "bind", Source: dir, Destination: "/data", RW: true}}}}
	var scope map[string]any
	json.Unmarshal(f.p.Scope, &scope)
	scope["targetInstance"] = volumeAnchor(f.host, dir)
	f.p.Scope, _ = json.Marshal(scope)
	if _, e := fileProofFor(path, io.Discard); e != nil {
		t.Fatal("fixture not cold", e)
	}
	return f
}

func (f *coldFixture) call(p projection, build bool, path string) (map[string]any, error) {
	f.t.Helper()
	var out bytes.Buffer
	e := coldBuild(context.Background(), path, "automedia", p, build, func(context.Context, string) (containerData, error) { return f.state, nil }, f.host, &out)
	if strings.Contains(out.String(), "FAKE-APP-HASH") || strings.Contains(out.String(), fakeSession()) {
		f.t.Fatal("secret in tool output")
	}
	var r map[string]any
	json.Unmarshal(out.Bytes(), &r)
	return r, e
}
func (f *coldFixture) preview() projection {
	f.t.Helper()
	p := f.p
	out, e := f.call(p, false, f.path)
	if e != nil {
		f.t.Fatal("preview", e)
	}
	p.Approval = out["ticket"].(string)
	return p
}
func (f *coldFixture) mustNotBuild(p projection, path string) {
	f.t.Helper()
	if _, e := f.call(p, true, path); e == nil {
		f.t.Fatal("guard allowed build")
	}
	if found, e := filepath.Glob(filepath.Join(f.dir, ".am-disabled-install-*")); e != nil || len(found) != 0 {
		f.t.Fatal("rejected candidate retained")
	}
}
func dbFile(t *testing.T, p string, write bool) *sql.DB {
	t.Helper()
	q := "mode=ro&immutable=1&_pragma=trusted_schema(0)&_pragma=query_only(1)"
	if write {
		q = "mode=rw&_pragma=trusted_schema(0)&_pragma=foreign_keys(1)"
	}
	u := url.URL{Scheme: "file", Path: p, RawQuery: q}
	d, e := sql.Open("sqlite", u.String())
	if e != nil {
		t.Fatal(e)
	}
	d.SetMaxOpenConns(1)
	return d
}

func TestColdBuildAndOperatorRollback(t *testing.T) {
	f := newColdFixture(t)
	p := f.preview()
	before, e := fileProofFor(f.path, io.Discard)
	if e != nil {
		t.Fatal(e)
	}
	result, e := f.call(p, true, f.path)
	if e != nil {
		t.Fatal("build", e)
	}
	if result["outputRetained"] != true || result["productionWrite"] != false || result["recreatedDisabled"] != float64(28) || result["replayWrites"] != float64(0) {
		t.Fatal("build incomplete")
	}
	staged := result["candidatePath"].(string)
	candidate, e := fileProofFor(staged, io.Discard)
	if e != nil || candidate.Digest != result["candidateSHA"] || candidate.Dev != before.Dev {
		t.Fatal("candidate proof mismatch")
	}
	input, e := fileProofFor(f.path, io.Discard)
	if e != nil || input != before {
		t.Fatal("input changed")
	}
	// Test the operator's separate offline swap and rollback using only the
	// synthetic filesystem. The build function itself does neither operation.
	backup := filepath.Join(f.dir, "rollback.db")
	b, e := os.OpenFile(backup, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if e != nil {
		t.Fatal(e)
	}
	_, e = fileProofFor(f.path, b)
	if e != nil {
		t.Fatal(e)
	}
	if e = b.Sync(); e != nil {
		t.Fatal(e)
	}
	b.Close()
	oldCopy, e := fileProofFor(backup, io.Discard)
	if e != nil || oldCopy.Digest != before.Digest || oldCopy.Ino == before.Ino {
		t.Fatal("incorrect rollback copy")
	}
	if e = os.Rename(staged, f.path); e != nil {
		t.Fatal(e)
	}
	next, e := fileProofFor(f.path, io.Discard)
	if e != nil || next.Digest != candidate.Digest {
		t.Fatal("installed copy mismatch")
	}
	d := dbFile(t, f.path, false)
	var n int
	if d.QueryRow("select count(*) from app_config where section=?", itemSec).Scan(&n) != nil || n != 28 {
		t.Fatal("records missing")
	}
	if d.QueryRow("select count(*) from app_config where section=?", rcptSec).Scan(&n) != nil || n != 1 {
		t.Fatal("receipt missing")
	}
	if d.QueryRow("select count(*) from app_config where section in ('telegram_channels','external_sources','operation_schedule','inventory_schedule')").Scan(&n) != nil || n != 0 {
		t.Fatal("native scheduling changed")
	}
	var ss string
	if d.QueryRow("select value_json from app_config where section='telegram_session' and key='mtproto'").Scan(&ss) != nil || ss != fakeSession() {
		t.Fatal("session changed")
	}
	if integrity(d) != nil {
		t.Fatal("candidate integrity")
	}
	d.Close()
	if e = os.Rename(backup, f.path); e != nil {
		t.Fatal(e)
	}
	restored, e := fileProofFor(f.path, io.Discard)
	if e != nil || restored.Digest != before.Digest {
		t.Fatal("rollback not exact")
	}
	// A replaced inode is stale, even if backed-up bytes are identical.
	os.Remove(filepath.Dir(staged))
	f.mustNotBuild(p, f.path)
}

func TestColdGuardBoundaries(t *testing.T) {
	for _, name := range []string{"same-directory-file", "symlink", "hardlink", "running", "wrong-mount", "nonempty-sidecar", "wrong-approval", "old-snapshot", "collision", "whitespace-session", "invalid-session"} {
		t.Run(name, func(t *testing.T) {
			f := newColdFixture(t)
			p := f.preview()
			path := f.path
			switch name {
			case "same-directory-file":
				other := filepath.Join(f.dir, "old-copy.db")
				b, e := os.OpenFile(other, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
				if e != nil {
					t.Fatal(e)
				}
				if _, e = fileProofFor(f.path, b); e != nil {
					t.Fatal(e)
				}
				b.Close()
				path = other
			case "symlink":
				backup := filepath.Join(f.dir, "old.db")
				if e := os.Rename(f.path, backup); e != nil {
					t.Fatal(e)
				}
				if e := os.Symlink(backup, f.path); e != nil {
					t.Fatal(e)
				}
			case "hardlink":
				if e := os.Link(f.path, filepath.Join(f.dir, "alias.db")); e != nil {
					t.Fatal(e)
				}
			case "running":
				f.state.Running = true
				f.state.Status = "running"
				f.state.PID = 100
			case "wrong-mount":
				f.state.Mounts[0].Source = filepath.Dir(f.dir)
			case "nonempty-sidecar":
				if e := os.WriteFile(f.path+"-wal", []byte{}, 0600); e != nil {
					t.Fatal(e)
				}
			case "wrong-approval":
				p.Approval = strings.Repeat("c", 64)
			case "old-snapshot", "collision", "whitespace-session", "invalid-session":
				d := dbFile(t, f.path, true)
				q := `INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('fake-sub','before','fake-tv',1,1,'2020-01-01',1)`
				args := []any{}
				if name == "collision" {
					q = `INSERT INTO app_config VALUES('external_sources','known-current','{}','fixture')`
				}
				if name == "whitespace-session" || name == "invalid-session" {
					q = `UPDATE app_config SET value_json=? WHERE section='telegram_session' AND key='mtproto'`
					v := "  "
					if name == "invalid-session" {
						v = "bm90LWpzb24="
					}
					args = []any{v}
				}
				if _, e := d.Exec(q, args...); e != nil {
					d.Close()
					t.Fatal(e)
				}
				if e := d.Close(); e != nil {
					t.Fatal(e)
				}
				if name == "whitespace-session" || name == "invalid-session" {
					if _, e := f.call(f.p, false, path); e == nil {
						t.Fatal("invalid session received fresh preview")
					}
				}
			}
			f.mustNotBuild(p, path)
		})
	}
}

func TestOnlineTicketCannotBuildColdCandidate(t *testing.T) {
	f := newColdFixture(t)
	var out bytes.Buffer
	if e := targetProjection(context.Background(), f.path, f.p, &out); e != nil {
		t.Fatal(e)
	}
	var r map[string]any
	if json.Unmarshal(out.Bytes(), &r) != nil {
		t.Fatal("invalid online report")
	}
	p := f.p
	p.Approval = r["ticket"].(string)
	f.mustNotBuild(p, f.path)
}

func TestColdReplayPreservesRenamedItem(t *testing.T) {
	f := newColdFixture(t)
	p := f.preview()
	result, e := f.call(p, true, f.path)
	if e != nil {
		t.Fatal(e)
	}
	staged := result["candidatePath"].(string)
	if e = os.Rename(staged, f.path); e != nil {
		t.Fatal(e)
	}
	os.Remove(filepath.Dir(staged))
	d := dbFile(t, f.path, true)
	var key string
	if d.QueryRow("select key from app_config where section=? order by key limit 1", itemSec).Scan(&key) != nil {
		t.Fatal("item missing")
	}
	if _, e = d.Exec("update app_config set value_json=json_set(value_json,'$.title','本地改名','$.editVersion',2) where section=? and key=?", itemSec, key); e != nil {
		t.Fatal(e)
	}
	d.Close()
	result, e = f.call(p, true, f.path)
	if e != nil || result["alreadyInstalled"] != true || result["outputRetained"] != false || result["recreatedDisabled"] != float64(0) {
		t.Fatal("replay not safe", e)
	}
	d = dbFile(t, f.path, false)
	defer d.Close()
	var title string
	if d.QueryRow("select json_extract(value_json,'$.title') from app_config where section=? and key=?", itemSec, key).Scan(&title) != nil || title != "本地改名" {
		t.Fatal("rename lost")
	}
}

// Exercise fnOS's observed create behavior without depending on the CI FS.
func TestNewStagePermissions(t *testing.T) {
	for _, v := range []struct {
		name                 string
		mode                 os.FileMode
		content, link, allow bool
	}{
		{"ordinary", 0600, false, false, true}, {"owner-execute", 0700, false, false, true},
		{"group-readable", 0640, false, false, false}, {"no-restoring-write", 0400, false, false, false},
		{"existing-bytes", 0700, true, false, false}, {"hardlink", 0700, false, true, false},
	} {
		t.Run(v.name, func(t *testing.T) {
			p := filepath.Join(t.TempDir(), "stage")
			f, err := os.OpenFile(p, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
			if err != nil {
				t.Fatal(err)
			}
			defer f.Close()
			if err = f.Chmod(v.mode); err != nil {
				t.Fatal(err)
			}
			if v.content {
				if _, err = f.WriteString("private"); err != nil {
					t.Fatal(err)
				}
			}
			if v.link {
				if err = os.Link(p, p+".link"); err != nil {
					t.Fatal(err)
				}
			}
			old, err := f.Stat()
			if err != nil {
				t.Fatal(err)
			}
			err = normalizeNewStage(f)
			if (err == nil) != v.allow {
				t.Fatalf("allowed=%v err=%v", v.allow, err)
			}
			next, err := f.Stat()
			if err != nil {
				t.Fatal(err)
			}
			want := v.mode
			if v.allow {
				want = 0600
			}
			if next.Mode() != want || !os.SameFile(old, next) || old.Size() != next.Size() {
				t.Fatal("mode, identity, or size")
			}
		})
	}
}
