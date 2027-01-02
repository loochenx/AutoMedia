package proxy

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
)

type stubProvider struct {
	calls atomic.Int32
}

func (s *stubProvider) Name() string                                      { return "stub" }
func (s *stubProvider) EnsureDir(context.Context, string) (string, error) { return "", nil }
func (s *stubProvider) ListRecursive(context.Context, string) ([]storage.RemoteFile, error) {
	return nil, nil
}
func (s *stubProvider) MoveAndRename(context.Context, string, string, string) error { return nil }
func (s *stubProvider) DeleteDir(context.Context, string) error                     { return nil }
func (s *stubProvider) DirectLink(_ context.Context, fileID string) (string, error) {
	s.calls.Add(1)
	return "/stream/" + fileID, nil
}

func TestPlaybackProxyCachesDirectLinksWith302(t *testing.T) {
	sp := &stubProvider{}
	coord := pan115.NewCoordinator(0, nil)
	px := NewPlaybackProxy(sp, coord, 5*time.Minute)

	for i := 0; i < 3; i++ {
		req := httptest.NewRequest(http.MethodGet, "/proxy/play/file-123", nil)
		req.Header.Set("User-Agent", "fixture")
		rec := httptest.NewRecorder()
		px.ServeHTTP(rec, req)
		if rec.Code != http.StatusFound {
			t.Fatalf("expected 302, got %d", rec.Code)
		}
		if loc := rec.Header().Get("Location"); loc != "/stream/file-123" {
			t.Fatalf("unexpected Location: %s", loc)
		}
	}
	if sp.calls.Load() != 1 {
		t.Fatalf("expected 1 upstream DirectLink call due to cache, got %d", sp.calls.Load())
	}
}

func TestV6SignedRedirectCompatibility(t *testing.T) {
	tmpDir := t.TempDir()
	keyPath := filepath.Join(tmpDir, "strm-sign.key")
	key := []byte("0123456789abcdef0123456789abcdef") // 32 bytes
	if err := os.WriteFile(keyPath, key, 0o600); err != nil {
		t.Fatalf("write key: %v", err)
	}

	cloudPath := "/Media/仙逆/S01E01.mkv"
	pickcode := "abc123pick"
	driveID := "default"
	sig := SignRedirect(cloudPath, pickcode, driveID, key)
	// Exact reference vector computed by v6.8 Python app/contracts/strm.py:redirect_signature
	const wantPyV6Sig = "4tEXcPjJ54duDBfPf6Ke-jKTRupJ3MVLpqqJaKJfPlE"
	if sig != wantPyV6Sig {
		t.Fatalf("SignRedirect = %q, want v6.8 Python vector %q", sig, wantPyV6Sig)
	}

	if !VerifyRedirectSignature(cloudPath, pickcode, driveID, sig, key) {
		t.Fatalf("expected valid signature")
	}
	if VerifyRedirectSignature(cloudPath, pickcode, "other-drive", sig, key) {
		t.Fatalf("expected mismatch on driveId")
	}
	if VerifyRedirectSignature(cloudPath, pickcode, driveID, "非ASCII", key) {
		t.Fatalf("expected false on non-ASCII signature")
	}

	built, err := BuildSTRMURL("https://media.example.test:11580", cloudPath, pickcode, driveID, key)
	if err != nil {
		t.Fatalf("BuildSTRMURL: %v", err)
	}
	pPath, pCode, pDrive, pSig, ok := ParseRedirectURL(built)
	if !ok || pPath != cloudPath || pCode != pickcode || pDrive != driveID || pSig != sig {
		t.Fatalf("ParseRedirectURL mismatch: ok=%v path=%q pickcode=%q drive=%q sig=%q", ok, pPath, pCode, pDrive, pSig)
	}

	sp := &stubProvider{}
	coord := pan115.NewCoordinator(0, nil)
	px := NewPlaybackProxy(sp, coord, 5*time.Minute)

	q := url.Values{}
	q.Set("path", cloudPath)
	q.Set("pickcode", pickcode)
	q.Set("driveId", driveID)
	q.Set("sig", sig)
	reqURL := "/redirect?" + q.Encode()

	// 1. Missing key -> 503
	rec := httptest.NewRecorder()
	px.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, reqURL, nil))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when signing key unavailable, got %d", rec.Code)
	}

	// 2. Attach key + shadow mode -> 503
	px.SetSigningKeyPath(keyPath)
	px.SetShadowMode(true)
	rec = httptest.NewRecorder()
	px.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, reqURL, nil))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 in shadow mode, got %d", rec.Code)
	}

	// 3. Production mode + bad signature -> 403
	px.SetShadowMode(false)
	badQ := url.Values{}
	badQ.Set("path", cloudPath)
	badQ.Set("pickcode", pickcode)
	badQ.Set("driveId", driveID)
	badQ.Set("sig", "tampered_sig")
	rec = httptest.NewRecorder()
	px.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/redirect?"+badQ.Encode(), nil))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for invalid sig, got %d", rec.Code)
	}

	// 4. Valid GET & HEAD -> 302 Found + cached single DirectLink call
	for _, method := range []string{http.MethodHead, http.MethodGet} {
		rec = httptest.NewRecorder()
		req := httptest.NewRequest(method, reqURL, nil)
		req.Header.Set("User-Agent", "fixture")
		px.ServeHTTP(rec, req)
		if rec.Code != http.StatusFound {
			t.Fatalf("%s /redirect status = %d, want 302 (body=%s)", method, rec.Code, rec.Body.String())
		}
		if loc := rec.Header().Get("Location"); loc != "/stream/"+pickcode {
			t.Fatalf("%s /redirect Location = %q, want /stream/%s", method, loc, pickcode)
		}
		if cc := rec.Header().Get("Cache-Control"); cc != "no-store" {
			t.Fatalf("%s /redirect Cache-Control = %q, want no-store", method, cc)
		}
	}
	if sp.calls.Load() != 1 {
		t.Fatalf("expected 1 DirectLink call across HEAD+GET, got %d", sp.calls.Load())
	}
}

type errStubProvider struct {
	calls atomic.Int32
	err   error
}

func (e *errStubProvider) Name() string                                      { return "err-stub" }
func (e *errStubProvider) EnsureDir(context.Context, string) (string, error) { return "", nil }
func (e *errStubProvider) ListRecursive(context.Context, string) ([]storage.RemoteFile, error) {
	return nil, nil
}
func (e *errStubProvider) MoveAndRename(context.Context, string, string, string) error { return nil }
func (e *errStubProvider) DeleteDir(context.Context, string) error                     { return nil }
func (e *errStubProvider) DirectLink(_ context.Context, fileID string) (string, error) {
	e.calls.Add(1)
	if fileID == "gone-1" {
		return "", fmt.Errorf("%w: 文件不存在", pan115.ErrFileGone)
	}
	if e.err != nil {
		return "", e.err
	}
	return "/stream/" + fileID, nil
}

func TestPlaybackProxyErrFileGoneReturns404WithoutCooldown(t *testing.T) {
	sp := &errStubProvider{}
	px := NewPlaybackProxy(sp, pan115.NewCoordinator(0, nil), 5*time.Minute)

	req1 := httptest.NewRequest(http.MethodGet, "/proxy/play/gone-1", nil)
	req1.Header.Set("User-Agent", "fixture")
	rec1 := httptest.NewRecorder()
	px.ServeHTTP(rec1, req1)
	if rec1.Code != http.StatusNotFound {
		t.Fatalf("gone file status = %d, want 404 (body=%s)", rec1.Code, rec1.Body.String())
	}

	req2 := httptest.NewRequest(http.MethodGet, "/proxy/play/alive-2", nil)
	req2.Header.Set("User-Agent", "fixture")
	rec2 := httptest.NewRecorder()
	px.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusFound || rec2.Header().Get("Location") != "/stream/alive-2" {
		t.Fatalf("subsequent alive file blocked by cooldown: status=%d loc=%q body=%s", rec2.Code, rec2.Header().Get("Location"), rec2.Body.String())
	}
	if sp.calls.Load() != 2 {
		t.Fatalf("expected 2 DirectLink calls, got %d", sp.calls.Load())
	}

	// Non-ErrFileGone error still triggers account-wide cooldown.
	sp.err = errors.New("temporary failure")
	req3 := httptest.NewRequest(http.MethodGet, "/proxy/play/err-3", nil)
	req3.Header.Set("User-Agent", "fixture")
	rec3 := httptest.NewRecorder()
	px.ServeHTTP(rec3, req3)
	if rec3.Code != http.StatusBadGateway {
		t.Fatalf("generic error status = %d, want 502", rec3.Code)
	}
	req4 := httptest.NewRequest(http.MethodGet, "/proxy/play/err-4", nil)
	req4.Header.Set("User-Agent", "fixture")
	rec4 := httptest.NewRecorder()
	px.ServeHTTP(rec4, req4)
	if rec4.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected cooldown 503 after generic error, got %d", rec4.Code)
	}
}
