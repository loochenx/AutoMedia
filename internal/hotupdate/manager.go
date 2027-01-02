package hotupdate

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"

	"golang.org/x/mod/semver"
)

// Root lives in the container's private writable layer, never on /data or
// /media. Replacing the base image deliberately discards any overlays.
const Root = "/var/lib/automedia-updates"
const SwitchExit = 75

type Release struct {
	Version, Backend, Web, PreviousWeb, Executable, BinaryVersion string
}

type Manager struct {
	root, abi   string
	BaseVersion string
	Transport   http.RoundTripper
	active      atomic.Pointer[Release]
	Switch      chan struct{}
	switching   atomic.Bool
}

func Open(root, base, abi, backend string, trial bool) (*Manager, error) {
	if err := os.MkdirAll(root, 0700); err != nil {
		return nil, err
	}
	m := &Manager{root: root, abi: abi, BaseVersion: base, Switch: make(chan struct{}, 1)}
	r := Release{Version: base, BinaryVersion: base, Backend: backend}
	name := "active.json"
	if trial {
		name = "pending.json"
	}
	raw, err := os.ReadFile(filepath.Join(root, name))
	if err == nil {
		if json.Unmarshal(raw, &r) != nil || !validHash(r.Backend) || !semver.IsValid(r.Version) || !semver.IsValid(r.BinaryVersion) || r.Web == "" {
			return nil, ErrInvalid
		}
		for _, dir := range []string{r.Web, r.PreviousWeb, r.Executable} {
			if dir != "" && (!strings.HasPrefix(dir, "release-") || filepath.Base(dir) != dir || !filepath.IsLocal(dir)) {
				return nil, ErrInvalid
			}
		}
		if err := validateWeb(filepath.Join(root, r.Web, "web")); err != nil {
			return nil, err
		}
	} else if trial || !os.IsNotExist(err) {
		return nil, err
	}
	m.active.Store(&r)
	return m, nil
}

func (m *Manager) Current() Release { return *m.active.Load() }
func (m *Manager) Switching() bool  { return m.switching.Load() }
func (m *Manager) Binary(base string) string {
	if dir := m.Current().Executable; dir != "" {
		return filepath.Join(m.root, dir, "automedia")
	}
	return base
}
func (m *Manager) WebDirs(base string) []string {
	r := m.Current()
	dirs := []string{}
	for _, dir := range []string{r.Web, r.PreviousWeb} {
		if dir != "" {
			dirs = append(dirs, filepath.Join(m.root, dir, "web"))
		}
	}
	return append(dirs, base)
}

func (m *Manager) write(name string, r Release) error {
	data, err := json.Marshal(r)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(m.root, "pointer-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), filepath.Join(m.root, name))
}

// Stage is called only after re-reading the promoted digest and rechecking
// the administrator's plan token. A pending process is never selected at boot.
func (m *Manager) Stage(ctx context.Context, p Plan) error {
	current := m.Current()
	if m.Switching() || !validHash(p.Token) || !validHash(p.Backend) || !semver.IsValid(p.Version) ||
		semver.Compare(p.Version, current.Version) <= 0 || (p.Method != "web" && p.Method != "backend") ||
		(p.Method == "web" && p.Backend != current.Backend) {
		return ErrInvalid
	}
	r, err := openRegistry(ctx, m.Transport)
	if err != nil {
		return err
	}
	dir, err := os.MkdirTemp(m.root, "release-")
	if err != nil {
		return err
	}
	keep := false
	defer func() {
		if !keep {
			os.RemoveAll(dir)
		}
	}()
	if err = r.stage(ctx, dir, p.web, true); err != nil {
		return err
	}
	next := current
	next.Web = filepath.Base(dir)
	next.PreviousWeb = current.Web
	next.Version = p.Version
	next.Backend = p.Backend
	if p.Method == "backend" {
		if err = r.stage(ctx, dir, p.binary, false); err != nil {
			return err
		}
		next.Executable = next.Web
		next.BinaryVersion = p.Version
		if err = ctx.Err(); err != nil {
			return err
		}
		if err = m.write("pending.json", next); err != nil {
			return err
		}
		m.switching.Store(true)
	} else {
		if err = ctx.Err(); err != nil {
			return err
		}
		if err = m.write("active.json", next); err != nil {
			return err
		}
		m.active.Store(&next)
		m.cleanup(next)
	}
	keep = true
	return nil
}

func (m *Manager) cleanup(r Release) {
	entries, _ := os.ReadDir(m.root)
	for _, e := range entries {
		n := e.Name()
		if e.IsDir() && strings.HasPrefix(n, "release-") && n != r.Web && n != r.PreviousWeb && n != r.Executable {
			_ = os.RemoveAll(filepath.Join(m.root, n))
		}
	}
}

// Commit only after readiness has been independently verified by the parent.
func (m *Manager) Commit() error {
	if err := os.Rename(filepath.Join(m.root, "pending.json"), filepath.Join(m.root, "active.json")); err != nil {
		return err
	}
	return nil
}

// RollbackActivation restores the previous pointer before any candidate
// request or scheduled job is admitted. Neither layer has been removed yet.
func (m *Manager) RollbackActivation(previous Release) error {
	if previous.Web == "" {
		if err := os.Remove(filepath.Join(m.root, "active.json")); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	} else if err := m.write("active.json", previous); err != nil {
		return err
	}
	m.active.Store(&previous)
	return nil
}

func (m *Manager) FinalizeActivation() { m.cleanup(m.Current()) }

func (m *Manager) Failed() bool {
	_, err := os.Stat(filepath.Join(m.root, "failed"))
	return err == nil
}

func (m *Manager) RecordFailure() {
	_ = os.WriteFile(filepath.Join(m.root, "failed"), []byte("candidate failed"), 0600)
}
func (m *Manager) ClearFailure() error {
	err := os.Remove(filepath.Join(m.root, "failed"))
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	return err
}
