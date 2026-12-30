package hotupdate

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// Verify the entire compressed blob before opening the archive. Never extract
// links, whiteouts, device files, parent paths or arbitrary executable names.
func (r *registry) stage(ctx context.Context, dir string, d descriptor, web bool) error {
	if !validDigest(d.Digest) || d.Size <= 0 || d.Size > 128<<20 {
		return ErrInvalid
	}
	body, err := r.get(ctx, repository+"blobs/"+d.Digest, d.Size)
	if err != nil {
		return err
	}
	defer body.Close()
	f, err := os.CreateTemp(dir, "blob-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(io.MultiWriter(f, h), io.LimitReader(body, d.Size+1))
	if err != nil || n != d.Size || "sha256:"+hex.EncodeToString(h.Sum(nil)) != d.Digest {
		return ErrInvalid
	}
	if _, err = f.Seek(0, io.SeekStart); err != nil {
		return err
	}
	return extract(f, dir, web)
}

func extract(src io.Reader, dir string, web bool) error {
	gz, err := gzip.NewReader(src)
	if err != nil {
		return err
	}
	defer gz.Close()
	tr := tar.NewReader(io.LimitReader(gz, 256<<20))
	found := false
	for i := 0; i < 8192; i++ {
		h, err := tr.Next()
		if err == io.EOF && found {
			if web {
				return validateWeb(filepath.Join(dir, "web"))
			}
			return nil
		}
		if err != nil {
			return ErrInvalid
		}
		if h.Typeflag == tar.TypeDir {
			continue
		}
		if h.Typeflag != tar.TypeReg || !filepath.IsLocal(h.Name) || filepath.Clean(h.Name) != h.Name {
			return ErrInvalid
		}
		name := h.Name
		mode := os.FileMode(0600)
		if web {
			const prefix = "app/WebFrontend/dist/"
			if !strings.HasPrefix(name, prefix) {
				return ErrInvalid
			}
			name = strings.TrimPrefix(name, prefix)
			if !filepath.IsLocal(name) || strings.HasPrefix(name, ".") || strings.Contains(name, "/.") {
				return ErrInvalid
			}
			if name == "index.html" && h.Size > 0 {
				found = true
			}
			name = filepath.Join("web", name)
		} else {
			if name == "usr/local/bin/automedia-migrate" {
				continue
			}
			if name != "usr/local/bin/automedia" || h.Size == 0 {
				return ErrInvalid
			}
			name = "automedia"
			mode = 0700
			found = true
		}
		dst := filepath.Join(dir, name)
		if err = os.MkdirAll(filepath.Dir(dst), 0700); err != nil {
			return err
		}
		f, err := os.OpenFile(dst, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
		if err != nil {
			return err
		}
		n, copyErr := io.Copy(f, tr)
		if err = f.Close(); err != nil {
			return err
		}
		if copyErr != nil || n != h.Size {
			return ErrInvalid
		}
	}
	return ErrInvalid
}

var entryAsset = regexp.MustCompile(`(?:src|href)="(/assets/[^"]+)"`)

func validateWeb(dir string) error {
	f, err := os.Open(filepath.Join(dir, "index.html"))
	if err != nil {
		return err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 1<<20))
	if err != nil || !bytes.Contains(data, []byte(`id="root"`)) {
		return ErrInvalid
	}
	hasJS := false
	for _, match := range entryAsset.FindAllSubmatch(data, -1) {
		name := string(match[1][1:])
		if !filepath.IsLocal(name) || name != filepath.Clean(name) {
			return ErrInvalid
		}
		fi, err := os.Stat(filepath.Join(dir, name))
		if err != nil || !fi.Mode().IsRegular() || fi.Size() == 0 {
			return ErrInvalid
		}
		if strings.HasSuffix(name, ".js") {
			hasJS = true
		}
	}
	if !hasJS {
		return ErrInvalid
	}
	return nil
}
