// A cold build writes a new copy, not the live /data/core.db. The operator
// separately owns the decision to install it after review.
package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
)

type mountedData struct {
	Type, Source, Destination string
	RW                        bool
}
type containerData struct {
	ID, Name, Status            string
	Running, Paused, Restarting bool
	PID                         int
	Mounts                      []mountedData
}
type containerInspector func(context.Context, string) (containerData, error)

func inspectDocker(ctx context.Context, id string) (containerData, error) {
	var v containerData
	// Do not read or print container environment, logs, or provider credentials.
	if id != "automedia" && !hexDigest.MatchString(id) {
		return v, denied
	}
	const format = `{"ID":{{json .Id}},"Name":{{json .Name}},"Status":{{json .State.Status}},"Running":{{json .State.Running}},"Paused":{{json .State.Paused}},"Restarting":{{json .State.Restarting}},"PID":{{json .State.Pid}},"Mounts":{{json .Mounts}}}`
	b, e := exec.CommandContext(ctx, "docker", "inspect", "--type", "container", "--format", format, id).Output()
	if e != nil || len(b) > 256<<10 || json.Unmarshal(b, &v) != nil {
		return containerData{}, denied
	}
	if id != "automedia" && v.ID != id {
		return containerData{}, denied
	}
	return v, nil
}

func volumeAnchor(host []byte, volume string) string {
	b := append([]byte("AutoMedia-independent-inventory-v1\x00"), host...)
	return hash(append(b, []byte("v7:attached-canonical-volume:"+volume)...))
}

type mountProof struct {
	Container, VolumeAnchor string
}

func checkMount(ctx context.Context, inspector containerInspector, host []byte, container, path string, b binding, stopped bool) (mountProof, error) {
	v, e := inspector(ctx, container)
	if e != nil || !hexDigest.MatchString(v.ID) || v.Name != "/automedia" || v.Paused || v.Restarting {
		return mountProof{}, denied
	}
	if stopped && (v.Running || v.PID != 0 || v.Status != "exited") {
		return mountProof{}, denied
	}
	if !filepath.IsAbs(path) || filepath.Clean(path) != path || filepath.Base(path) != "core.db" {
		return mountProof{}, denied
	}
	canon, e := filepath.EvalSymlinks(path)
	if e != nil || canon != path {
		return mountProof{}, denied
	}
	var volume string
	for _, m := range v.Mounts {
		if m.Destination != "/data" {
			continue
		}
		if volume != "" || m.Type != "bind" || !m.RW || !filepath.IsAbs(m.Source) || filepath.Clean(m.Source) != m.Source {
			return mountProof{}, denied
		}
		volume = m.Source
	}
	if volume == "" || filepath.Join(volume, "core.db") != path || volumeAnchor(host, volume) != b.TargetInstance {
		return mountProof{}, denied
	}
	if st, e := os.Lstat(volume); e != nil || !st.IsDir() || st.Mode().Perm() != 0700 {
		return mountProof{}, denied
	}
	if st, e := os.Lstat(path); e != nil {
		return mountProof{}, denied
	} else if _, e = fileStat(st); e != nil {
		return mountProof{}, denied
	}
	return mountProof{Container: v.ID, VolumeAnchor: b.TargetInstance}, nil
}

type fileProof struct {
	Dev, Ino    uint64
	UID, GID    uint32
	Size, Mtime int64
	Digest      string
}

func fileStat(info os.FileInfo) (fileProof, error) {
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || st.Nlink != 1 {
		return fileProof{}, denied
	}
	return fileProof{Dev: uint64(st.Dev), Ino: uint64(st.Ino), UID: st.Uid, GID: st.Gid, Size: info.Size(), Mtime: info.ModTime().UnixNano()}, nil
}

// normalizeNewStage is for a just-created O_EXCL descriptor in the private
// candidate directory only. fnOS can add owner-execute to a requested 0600.
// Reject other modes, populated files and aliases before any data is copied.
func normalizeNewStage(f *os.File) error {
	info, err := f.Stat()
	if err != nil {
		return err
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || info.Size() != 0 || st.Nlink != 1 ||
		int(st.Uid) != os.Geteuid() || info.Mode() != 0600 && info.Mode() != 0700 {
		return denied
	}
	if info.Mode() == 0700 {
		if err = f.Chmod(0600); err != nil {
			return err
		}
	}
	info, err = f.Stat()
	if err != nil {
		return err
	}
	if info.Mode() != 0600 || info.Size() != 0 {
		return denied
	}
	_, err = fileStat(info)
	return err
}
func coldSidecars(path string) error {
	for _, s := range []string{"-wal", "-shm", "-journal"} {
		if _, e := os.Lstat(path + s); !os.IsNotExist(e) {
			return denied
		}
	}
	return nil
}
func fileProofFor(path string, w io.Writer) (fileProof, error) {
	a, e := filepath.EvalSymlinks(path)
	if e != nil || a != path || !filepath.IsAbs(path) || coldSidecars(path) != nil {
		return fileProof{}, denied
	}
	fs, e := os.Lstat(path)
	if e != nil {
		return fileProof{}, denied
	}
	before, e := fileStat(fs)
	if e != nil {
		return fileProof{}, e
	}
	f, e := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if e != nil {
		return fileProof{}, e
	}
	defer f.Close()
	fs, e = f.Stat()
	if e != nil {
		return fileProof{}, e
	}
	x, e := fileStat(fs)
	if e != nil || x != before {
		return fileProof{}, denied
	}
	h := sha256.New()
	if n, e := io.Copy(io.MultiWriter(h, w), f); e != nil || n != before.Size {
		return fileProof{}, denied
	}
	fs, e = f.Stat()
	if e != nil {
		return fileProof{}, e
	}
	x, e = fileStat(fs)
	ls, e2 := os.Lstat(path)
	if e2 != nil {
		return fileProof{}, denied
	}
	now, e2 := fileStat(ls)
	if e != nil || e2 != nil || x != before || now != before || coldSidecars(path) != nil {
		return fileProof{}, denied
	}
	before.Digest = hex.EncodeToString(h.Sum(nil))
	return before, nil
}

type stoppedProof struct {
	Mount    mountProof
	Original fileProof
}

func coldBuild(ctx context.Context, path, container string, p projection, build bool, inspector containerInspector, host []byte, out io.Writer) error {
	if build != (p.Approval != "") {
		return denied
	}
	_, b, e := checkRows(p)
	if e != nil {
		return e
	}
	m, e := checkMount(ctx, inspector, host, container, path, b, true)
	if e != nil {
		return e
	}
	// Exclusive, fresh same-filesystem candidate directory under the mounted
	// private volume. No caller-specified writable target or overwrite path.
	dir, e := os.MkdirTemp(filepath.Dir(path), ".am-disabled-install-")
	if e != nil {
		return e
	}
	keep := false
	defer func() {
		if !keep {
			os.RemoveAll(dir)
		}
	}()
	dest := filepath.Join(dir, "core.db.candidate")
	if st, err := os.Lstat(dir); err != nil || !st.IsDir() || st.Mode().Perm() != 0700 {
		return denied
	}
	f, e := os.OpenFile(dest, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
	if e != nil {
		return e
	}
	if e = normalizeNewStage(f); e != nil {
		f.Close()
		return e
	}
	src, e := fileProofFor(path, f)
	if e != nil {
		f.Close()
		return e
	}
	destInfo, e := f.Stat()
	if e != nil {
		f.Close()
		return e
	}
	df, e := fileStat(destInfo)
	if e != nil {
		f.Close()
		return e
	}
	if df.UID != src.UID || df.GID != src.GID {
		if e = f.Chown(int(src.UID), int(src.GID)); e != nil {
			f.Close()
			return e
		}
	}
	if e = f.Sync(); e != nil {
		f.Close()
		return e
	}
	if e = f.Close(); e != nil {
		return e
	}
	copied, e := fileProofFor(dest, io.Discard)
	if e != nil || copied.Digest != src.Digest || copied.Dev != src.Dev || copied.Ino == src.Ino || copied.UID != src.UID || copied.GID != src.GID {
		return denied
	}
	verifier := func() error {
		m2, e := checkMount(ctx, inspector, host, container, path, b, true)
		if e != nil || m2 != m {
			return denied
		}
		src2, e := fileProofFor(path, io.Discard)
		if e != nil || src2 != src {
			return denied
		}
		return nil
	}
	if e = verifier(); e != nil {
		return e
	}
	proof, _ := json.Marshal(stoppedProof{Mount: m, Original: src})
	u := url.URL{Scheme: "file", Path: dest, RawQuery: "mode=rw&_pragma=trusted_schema(0)&_pragma=foreign_keys(1)&_pragma=busy_timeout(2000)"}
	d, e := sql.Open("sqlite", u.String())
	if e != nil {
		return e
	}
	defer d.Close()
	d.SetMaxOpenConns(1)
	if e = integrity(d); e != nil {
		return e
	}
	other, e := conserved(d)
	if e != nil {
		return e
	}
	a, e := applyBound(ctx, d, p, proof)
	if e != nil {
		return e
	}
	result := map[string]any{"ticket": a.ticket, "targetRevision": a.revision, "targetSnapshotSHA": src.Digest, "targetProofDigest": hash(proof), "scopeDigest": hash(p.Scope), "targetIdentity": src, "containerId": m.Container, "volumeAnchor": m.VolumeAnchor, "productionWrite": false, "outputRetained": false, "alreadyInstalled": a.already}
	if build && !a.already {
		if !a.wrote {
			return denied
		}
		replay, e := applyBound(ctx, d, p, proof)
		if e != nil || replay.wrote || !replay.already {
			return denied
		}
		after, e := conserved(d)
		if e != nil || after != other || integrity(d) != nil {
			return denied
		}
		result["recreatedDisabled"] = 28
		result["replayWrites"] = 0
		result["unchangedOtherContents"] = true
		result["newActiveConfigurations"] = 0
		result["integrity"] = "ok"
		result["FK"] = "ok"
		// Ensure the staged database is complete by itself. A WAL file is never
		// part of an installable candidate; final close must remove every sidecar.
		var busy, pages, synced int
		if e = d.QueryRow("PRAGMA wal_checkpoint(TRUNCATE)").Scan(&busy, &pages, &synced); e != nil || busy != 0 {
			return denied
		}
	} else if a.already {
		result["recreatedDisabled"] = 0
		result["replayWrites"] = 0
	}
	if e = d.Close(); e != nil {
		return e
	}
	if e = verifier(); e != nil {
		return e
	}
	if build && !a.already {
		info, e := fileProofFor(dest, io.Discard)
		if e != nil || info.Dev != src.Dev || info.Ino == src.Ino || info.UID != src.UID || info.GID != src.GID || info.Digest == src.Digest {
			return denied
		}
		f, e := os.OpenFile(dest, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
		if e != nil {
			return e
		}
		e = f.Sync()
		f.Close()
		if e != nil {
			return e
		}
		df, e := os.Open(dir)
		if e != nil {
			return e
		}
		e = df.Sync()
		df.Close()
		if e != nil {
			return e
		}
		result["candidateSHA"] = info.Digest
		result["candidatePath"] = dest
		result["candidateIdentity"] = info
		result["scopeDigest"] = hash(p.Scope)
		result["outputRetained"] = true
	}
	if e = json.NewEncoder(out).Encode(result); e != nil {
		return e
	}
	keep = build && !a.already
	return nil
}

func actualTarget(ctx context.Context, mode, path, container string, in io.Reader, out io.Writer) error {
	p, e := readProjection(in)
	if e != nil {
		return e
	}
	_, b, e := checkRows(p)
	if e != nil {
		return e
	}
	host, e := os.ReadFile("/etc/machine-id")
	if e != nil || len(host) == 0 || len(host) > 4096 {
		return denied
	}
	if mode == "target-actual" {
		m, e := checkMount(ctx, inspectDocker, host, container, path, b, false)
		if e != nil {
			return e
		}
		var result bytes.Buffer
		if e = targetProjection(ctx, path, p, &result); e != nil {
			return e
		}
		next, e := checkMount(ctx, inspectDocker, host, container, path, b, false)
		if e != nil || next != m {
			return denied
		}
		_, e = out.Write(result.Bytes())
		return e
	}
	if mode == "cold-preview" || mode == "cold-build" {
		return coldBuild(ctx, path, container, p, mode == "cold-build", inspectDocker, host, out)
	}
	return denied
}
