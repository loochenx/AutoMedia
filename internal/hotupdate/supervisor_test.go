//go:build !windows

package hotupdate

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestCandidateActivationRollbackAndFinalAck(t *testing.T) {
	for _, success := range []bool{false, true} {
		t.Run(map[bool]string{true: "success", false: "recovery-fails"}[success], func(t *testing.T) {
			root := t.TempDir()
			previous := Release{Version: "v1.0.0", BinaryVersion: "v1.0.0", Web: "release-previous", Executable: "release-previous"}
			candidate := Release{Version: "v1.0.1", BinaryVersion: "v1.0.1", Web: "release-next", Executable: "release-next", PreviousWeb: previous.Web}
			m := &Manager{root: root}
			m.active.Store(&candidate)
			for _, name := range []string{previous.Web, candidate.Web} {
				if e := os.Mkdir(filepath.Join(root, name), 0700); e != nil {
					t.Fatal(e)
				}
			}
			if err := m.write("active.json", previous); err != nil {
				t.Fatal(err)
			}
			if err := m.write("pending.json", candidate); err != nil {
				t.Fatal(err)
			}
			script := "#!/bin/sh\nprintf '\\001' >&3\ndd bs=1 count=1 >/dev/null 2>/dev/null\n"
			if success {
				script += "printf '\\001' >&3\ndd bs=1 count=1 >/dev/null 2>/dev/null\nexit 0\n"
			} else {
				script += "exit 1\n"
			}
			file := filepath.Join(root, candidate.Executable, "automedia")
			if e := os.WriteFile(file, []byte(script), 0700); e != nil {
				t.Fatal(e)
			}
			got, e := runChild(context.Background(), m, file, true, previous)
			if success && (e != nil || !got) {
				t.Fatalf("activation: %v %v", got, e)
			}
			if !success && (e == nil || got) {
				t.Fatalf("failed recovery accepted: %v %v", got, e)
			}
			raw, e := os.ReadFile(filepath.Join(root, "active.json"))
			if e != nil {
				t.Fatal(e)
			}
			var active Release
			if json.Unmarshal(raw, &active) != nil {
				t.Fatal("bad active pointer")
			}
			want := previous.Version
			if success {
				want = candidate.Version
			}
			if active.Version != want {
				t.Fatalf("activation pointer: %v, expected %v", active.Version, want)
			}
			if _, err := os.Stat(filepath.Join(root, previous.Executable)); err != nil {
				t.Fatalf("previous executable removed: %v", err)
			}
		})
	}
}
