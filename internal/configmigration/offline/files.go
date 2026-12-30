// Package offline rehearses selected recovery on a newly created private
// copy. There is intentionally NO API to open an existing writable target.
package offline

import (
	"automedia/internal/configmigration"

	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"

	"errors"
	"io"
	_ "modernc.org/sqlite"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
)

var ErrGuard = errors.New("离线恢复证据或隔离条件不满足，未改动原库")
var ErrApproval = errors.New("缺少精确的预览与所选项目确认")
var validDigest = regexp.MustCompile("^[0-9a-f]{64}$")
var groupNames = []string{"telegram_channels", "external_sources", "operation_schedule", "inventory_schedule"}

func sum(b []byte) string { d := sha256.Sum256(b); return hex.EncodeToString(d[:]) }

// Manifest is operator-prepared and SHA-pinned out of band. VerifiedCollections
// may be true only with proof of both present records AND historical deletions.
// Without that proof, preview may stage safe scalars but never recreates rows.
type Manifest struct {
	Format                       string
	CredentialIndexFileSHA256    string
	V6                           configmigration.Evidence
	V7Instance, V7DatabaseSHA256 string
	V7Revision                   int64
	V6Zone, V7Zone               string
	VerifiedCollections          map[string]bool
	Tombstones                   map[string][]string
	VerifiedRoots                []string
}
type Inputs struct {
	Manifest, ManifestSHA256, V7Instance string
	V6DB, V7DB, Config, CredentialIndex  string
}
type Copy struct {
	dir, path string
	sql       *sql.DB
	source    configmigration.Source
	manifest  Manifest
	pinned    string
	mu        sync.Mutex
	committed map[string]committedProof
}

// Open a directory handle as well as the input file: sidecar checks must
// address the same directory even if the textual path is renamed.
type pinnedInput struct {
	root       *os.Root
	file       *os.File
	path, name string
	info       os.FileInfo
	stamp      fileStamp
	database   bool
}

func openPinned(path string, database bool) (*pinnedInput, error) {
	r, e := os.OpenRoot(filepath.Dir(path))
	if e != nil {
		return nil, ErrGuard
	}
	name := filepath.Base(path)
	st, e := r.Lstat(name)
	if e != nil || !st.Mode().IsRegular() {
		r.Close()
		return nil, ErrGuard
	}
	f, e := r.OpenFile(name, guardedReadFlags, 0)
	if e != nil {
		r.Close()
		return nil, ErrGuard
	}
	stamp, e := stableStamp(f)
	p := &pinnedInput{r, f, path, name, st, stamp, database}
	if e != nil || !p.stable() {
		p.close()
		return nil, ErrGuard
	}
	return p, nil
}
func (p *pinnedInput) close() { p.file.Close(); p.root.Close() }
func (p *pinnedInput) stable() bool {
	opened, e := p.file.Stat()
	if e != nil || !opened.Mode().IsRegular() || !os.SameFile(p.info, opened) || opened.Size() != p.info.Size() || !opened.ModTime().Equal(p.info.ModTime()) {
		return false
	}
	same := func(st os.FileInfo, err error) bool {
		return err == nil && st.Mode().IsRegular() && os.SameFile(st, opened)
	}
	if !same(p.root.Lstat(p.name)) || !same(os.Lstat(p.path)) {
		return false
	}
	if p.database {
		for _, sf := range []string{"-wal", "-shm", "-journal"} {
			if _, e := p.root.Lstat(p.name + sf); !errors.Is(e, os.ErrNotExist) {
				return false
			}
		}
	}
	stamp, e := stableStamp(p.file)
	return e == nil && stamp == p.stamp
}
func readLimited(name string, max int64) ([]byte, error) {
	p, e := openPinned(name, false)
	if e != nil {
		return nil, ErrGuard
	}
	defer p.close()
	if p.info.Size() > max {
		return nil, ErrGuard
	}
	b, e := io.ReadAll(io.LimitReader(p.file, max+1))
	if e != nil || int64(len(b)) != p.info.Size() || !p.stable() {
		return nil, ErrGuard
	}
	return b, nil
}
func freeze(name, dest, dig string) error {
	if !strings.HasSuffix(filepath.Base(name), ".frozen.db") || !validDigest.MatchString(dig) {
		return ErrGuard
	}
	p, e := openPinned(name, true)
	if e != nil {
		return ErrGuard
	}
	defer p.close()
	size := p.info.Size()
	if size < 100 || size > 8<<30 {
		return ErrGuard
	}
	out, e := os.OpenFile(dest, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if e != nil {
		return ErrGuard
	}
	h := sha256.New()
	n, copyErr := io.Copy(io.MultiWriter(out, h), io.LimitReader(p.file, size+1))
	syncErr := out.Sync()
	closeErr := out.Close()
	if copyErr != nil || n != size || syncErr != nil || closeErr != nil || hex.EncodeToString(h.Sum(nil)) != dig || !p.stable() {
		return ErrGuard
	}
	return nil
}
func strict(b []byte, v any) error {
	if configmigration.DecodeProjectionObject(b, v) != nil {
		return ErrGuard
	}
	return nil
}
func openSQL(path, query string) (*sql.DB, error) {
	u := url.URL{Scheme: "file", Path: path, RawQuery: query}
	d, e := sql.Open("sqlite", u.String())
	if e != nil {
		return nil, ErrGuard
	}
	d.SetMaxOpenConns(1)
	return d, nil
}
func integrity(ctx context.Context, d *sql.DB) error {
	var s string
	if e := d.QueryRowContext(ctx, "PRAGMA quick_check").Scan(&s); e != nil || s != "ok" {
		return ErrGuard
	}
	rows, e := d.QueryContext(ctx, "PRAGMA foreign_key_check")
	if e != nil {
		return ErrGuard
	}
	defer rows.Close()
	if rows.Next() || rows.Err() != nil {
		return ErrGuard
	}
	return nil
}
func New(ctx context.Context, in Inputs) (*Copy, error) {
	if !validDigest.MatchString(in.ManifestSHA256) || !validDigest.MatchString(in.V7Instance) ||
		filepath.Base(in.Config) != "config.json" || filepath.Base(in.CredentialIndex) != "credential-presence.json" {
		return nil, ErrGuard
	}
	mb, e := readLimited(in.Manifest, 1<<20)
	if e != nil || sum(mb) != in.ManifestSHA256 {
		return nil, ErrGuard
	}
	var m Manifest
	if strict(mb, &m) != nil || m.Format != "automedia-v68-recovery-copy/1" || m.V7Instance != in.V7Instance || m.V7Revision < 1 || m.V6.DatabaseSHA256 == m.V7DatabaseSHA256 {
		return nil, ErrGuard
	}
	for g := range m.VerifiedCollections {
		if !knownKind(g) {
			return nil, ErrGuard
		}
	}
	for g := range m.Tombstones {
		if !knownKind(g) {
			return nil, ErrGuard
		}
	}
	cf, e := readLimited(in.Config, 8<<20)
	if e != nil {
		return nil, e
	}
	index, e := readLimited(in.CredentialIndex, 1<<20)
	if e != nil {
		return nil, e
	}
	var refs map[string]bool
	if sum(index) != m.CredentialIndexFileSHA256 || strict(index, &refs) != nil || refs == nil {
		return nil, ErrGuard
	}
	for k := range refs {
		if !configmigration.AllowedCredentialRef(k) {
			return nil, ErrGuard
		}
	}
	// No caller-specified output file/directory. Open() below can only point
	// inside this freshly allocated 0700 directory; inputs are never writable.
	dir, e := os.MkdirTemp("", "automedia-offline-config-*")
	if e != nil {
		return nil, ErrGuard
	}
	ok := false
	defer func() {
		if !ok {
			_ = os.RemoveAll(dir)
		}
	}()
	oldPath := filepath.Join(dir, "source.db")
	newPath := filepath.Join(dir, "core.rehearsal.db")
	if freeze(in.V6DB, oldPath, m.V6.DatabaseSHA256) != nil || freeze(in.V7DB, newPath, m.V7DatabaseSHA256) != nil {
		return nil, ErrGuard
	}
	src, e := openSQL(oldPath, "mode=ro&immutable=1&_pragma=query_only(1)&_pragma=trusted_schema(0)")
	if e != nil {
		return nil, ErrGuard
	}
	project := func() (configmigration.Source, error) {
		defer src.Close()
		if integrity(ctx, src) != nil {
			return configmigration.Source{}, ErrGuard
		}
		tx, e := src.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
		if e != nil {
			return configmigration.Source{}, ErrGuard
		}
		defer tx.Rollback()
		return configmigration.ReadSource(ctx, tx, cf, refs, m.V6, m.V6Zone)
	}
	s, e := project()
	if e != nil {
		return nil, e
	}
	if os.Remove(oldPath) != nil {
		return nil, ErrGuard
	}
	target, e := openSQL(newPath, "mode=rw&_pragma=trusted_schema(0)&_pragma=foreign_keys(1)")
	if e != nil {
		return nil, e
	}
	var kind string
	var triggerCount int
	var journal string
	if target.QueryRowContext(ctx, "SELECT type FROM sqlite_master WHERE name='app_config'").Scan(&kind) != nil || kind != "table" ||
		target.QueryRowContext(ctx, "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND lower(tbl_name)='app_config'").Scan(&triggerCount) != nil || triggerCount != 0 ||
		target.QueryRowContext(ctx, "PRAGMA journal_mode=DELETE").Scan(&journal) != nil || journal != "delete" || integrity(ctx, target) != nil {
		target.Close()
		return nil, ErrGuard
	}
	c := &Copy{dir: dir, path: newPath, sql: target, source: s, manifest: m, pinned: in.ManifestSHA256}
	ok = true
	return c, nil
}
func knownKind(k string) bool {
	for _, g := range groupNames {
		if g == k {
			return true
		}
	}
	return false
}

// Close(false) discards only this new rehearsal's private temp directory.
// Close(true) returns the newly created offline COPY; never installs it.
func (c *Copy) Close(keep bool) (string, error) {
	if c == nil {
		return "", ErrGuard
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.sql == nil {
		return "", ErrGuard
	}
	e := c.sql.Close()
	c.sql = nil
	if !keep || e != nil {
		if os.RemoveAll(c.dir) != nil {
			return "", ErrGuard
		}
		if e != nil {
			return "", ErrGuard
		}
		return "", nil
	}
	return c.path, nil
}
