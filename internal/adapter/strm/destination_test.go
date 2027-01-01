package strm

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func TestNewDestinationConcurrentNoReplacement(t *testing.T) {
	root := t.TempDir()
	target := filepath.Join(root, "series", "ep.strm")
	const n = 16
	type result struct {
		content, digest string
		err             error
	}
	out := make(chan result, n)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			content := fmt.Sprintf("fixture-%d", i)
			d, err := WriteNewWithDigest(root, target, content)
			out <- result{content, d, err}
		}(i)
	}
	close(start)
	wg.Wait()
	close(out)
	winners := 0
	var expected string
	for r := range out {
		if r.err == nil {
			winners++
			expected = r.content + "\n"
			if r.digest != fmt.Sprintf("%x", sha256.Sum256([]byte(expected))) {
				t.Fatal("incorrect digest")
			}
		} else if !errors.Is(r.err, ErrDestinationConflict) {
			t.Fatal(r.err)
		}
	}
	if winners != 1 {
		t.Fatalf("expected one successful publisher, got %d", winners)
	}
	content, err := os.ReadFile(target)
	if err != nil || string(content) != expected {
		t.Fatal("winner was overwritten", err, string(content))
	}
	entries, err := os.ReadDir(filepath.Dir(target))
	if err != nil || len(entries) != 1 {
		t.Fatalf("unexpected temp residue %v %v", entries, err)
	}
}

func TestDestinationProtectsUserFileAndSymlinkPaths(t *testing.T) {
	root, outside := t.TempDir(), t.TempDir()
	victim := filepath.Join(outside, "victim.strm")
	if err := os.WriteFile(victim, []byte("private"), 0600); err != nil {
		t.Fatal(err)
	}
	regular := filepath.Join(root, "registered-or-not.strm")
	if err := os.WriteFile(regular, []byte("private"), 0600); err != nil {
		t.Fatal(err)
	}
	for dest, src := range map[string]string{"alias-dir": outside, "alias.strm": victim, "dangling.strm": filepath.Join(outside, "missing.strm")} {
		if err := os.Symlink(src, filepath.Join(root, dest)); err != nil {
			t.Fatal(err)
		}
	}
	for _, target := range []string{regular, filepath.Join(root, "alias-dir", "new.strm"), filepath.Join(root, "alias-dir", "victim.strm"), filepath.Join(root, "alias.strm"), filepath.Join(root, "dangling.strm"), filepath.Join(outside, "new.strm")} {
		if err := CheckDestination(root, target); !errors.Is(err, ErrDestinationConflict) {
			t.Fatalf("preflight permitted %s: %v", target, err)
		}
		if d, err := WriteNewWithDigest(root, target, "overwrite"); !errors.Is(err, ErrDestinationConflict) || d != "" {
			t.Fatalf("delivery permitted %s %s %v", target, d, err)
		}
	}
	for _, path := range []string{regular, victim} {
		if data, err := os.ReadFile(path); err != nil || string(data) != "private" {
			t.Fatalf("user file overwritten %s: %q %v", path, data, err)
		}
	}
	for _, path := range []string{filepath.Join(outside, "new.strm"), filepath.Join(outside, "missing.strm")} {
		if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("escaped root %s: %v", path, err)
		}
	}
	missingRoot := filepath.Join(root, "detached")
	if d, err := WriteNewWithDigest(missingRoot, filepath.Join(missingRoot, "new.strm"), "fixture"); !errors.Is(err, ErrDestinationConflict) || d != "" {
		t.Fatal("detached root recreated", d, err)
	}
	if _, err := os.Lstat(missingRoot); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("detached root recreated")
	}
}

func TestPinnedRootRejectsSameNameReplacementAndLatches(t *testing.T) {
	parent := t.TempDir()
	root := filepath.Join(parent, "library")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	p, err := OpenPinnedRoot(root)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	target := filepath.Join(root, "episode.strm")
	if err := p.CheckDestination(target); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(root, root+".previous"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	if err := p.CheckDestination(target); !errors.Is(err, ErrRootChanged) {
		t.Fatal("replacement accepted", err)
	}
	if d, err := p.WriteNewWithDigest(target, "fixture"); d != "" || !errors.Is(err, ErrRootChanged) {
		t.Fatal("write retargeted", d, err)
	}
	for _, path := range []string{target, filepath.Join(root+".previous", "episode.strm")} {
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatal("published into changed root", path, err)
		}
	}
	if err := os.Rename(root, root+".replacement"); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(root+".previous", root); err != nil {
		t.Fatal(err)
	}
	if err := p.CheckIdentity(); !errors.Is(err, ErrRootChanged) {
		t.Fatal("observed loss was cleared", err)
	}
	// Only a new, independently admitted operation may pin a restored root.
	newP, err := OpenPinnedRoot(root)
	if err != nil {
		t.Fatal(err)
	}
	defer newP.Close()
	if d, err := newP.WriteNewWithDigest(target, "fixture"); d == "" || err != nil {
		t.Fatal("stable independent root", d, err)
	}
}
