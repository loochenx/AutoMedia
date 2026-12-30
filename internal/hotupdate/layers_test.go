package hotupdate

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"testing"
)

func testTar(t *testing.T, name string, kind byte, content string) []byte {
	t.Helper()
	var b bytes.Buffer
	z := gzip.NewWriter(&b)
	w := tar.NewWriter(z)
	if err := w.WriteHeader(&tar.Header{Name: name, Typeflag: kind, Size: int64(len(content))}); err != nil {
		t.Fatal(err)
	}
	if _, err := io.WriteString(w, content); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	return b.Bytes()
}
func TestRejectUnsafeOrIncompleteLayer(t *testing.T) {
	for _, tc := range []struct {
		name string
		kind byte
		data string
		web  bool
	}{
		{"app/WebFrontend/dist/../../../outside", tar.TypeReg, "unexpected", true},
		{"app/WebFrontend/dist/link", tar.TypeSymlink, "", true},
		{"app/WebFrontend/dist/index.html", tar.TypeReg, `<div id="root"></div><script src="/assets/missing.js"></script>`, true},
		{"usr/local/bin/automedia", tar.TypeLink, "", false},
		{"usr/local/bin/other", tar.TypeReg, "bad", false},
	} {
		dir := t.TempDir()
		if err := extract(bytes.NewReader(testTar(t, tc.name, tc.kind, tc.data)), dir, tc.web); err == nil {
			t.Fatalf("accepted %q", tc.name)
		}
		if _, err := os.Stat(filepath.Join(dir, "outside")); !os.IsNotExist(err) {
			t.Fatal("escaped web root")
		}
	}
}

type fakeBlob []byte

func (b fakeBlob) RoundTrip(*http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: 200, Body: io.NopCloser(bytes.NewReader(b))}, nil
}
func TestCorruptDownloadNeverExtracted(t *testing.T) {
	blob := testTar(t, "usr/local/bin/automedia", tar.TypeReg, "binary")
	r := registry{client: &http.Client{Transport: fakeBlob(blob)}}
	dir := t.TempDir()
	d := descriptor{"sha256:" + sum([]byte("different")), int64(len(blob))}
	if err := r.stage(t.Context(), dir, d, false); err == nil {
		t.Fatal("accepted wrong digest")
	}
	if entries, _ := os.ReadDir(dir); len(entries) != 0 {
		t.Fatal("corrupt file left behind")
	}
}
