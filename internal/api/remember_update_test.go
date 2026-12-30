package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/storage/db"
)

func newAuthFixture(t *testing.T, dir string) (*Server, *db.DualStore) {
	t.Helper()
	store, err := db.OpenDualStore(context.Background(), dir)
	if err != nil {
		t.Fatal(err)
	}
	s := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "test")
	s.AttachStore(store)
	return s, store
}
func authRequest(t *testing.T, s *Server, method, path string, body any, cookie *http.Cookie, csrf string) *httptest.ResponseRecorder {
	t.Helper()
	b, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(method, "/api/v1/auth/"+path, bytes.NewReader(b))
	if cookie != nil {
		r.AddCookie(cookie)
	}
	if csrf != "" {
		r.Header.Set("X-CSRF-Token", csrf)
	}
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	return w
}
func authLoginFixture(t *testing.T, s *Server, user, pass string, remember bool) (*http.Cookie, string) {
	t.Helper()
	w := authRequest(t, s, "POST", "login", map[string]any{"username": user, "password": pass, "remember": remember}, nil, "")
	var res struct{ CSRFToken string }
	if w.Code != 200 {
		t.Fatalf("login status %d", w.Code)
	}
	if err := json.Unmarshal(w.Body.Bytes(), &res); err != nil {
		t.Fatal(err)
	}
	if res.CSRFToken == "" || len(w.Result().Cookies()) != 1 {
		t.Fatal("missing login receipt")
	}
	return w.Result().Cookies()[0], res.CSRFToken
}
func verifyAuthSession(t *testing.T, s *Server, cookie *http.Cookie, csrf string, want bool) {
	t.Helper()
	w := authRequest(t, s, "GET", "session", nil, cookie, "")
	var v struct {
		Authenticated   bool
		CSRFToken       string
		FileReviewScope string
	}
	if err := json.Unmarshal(w.Body.Bytes(), &v); err != nil {
		t.Fatal(err)
	}
	if w.Code != 200 || v.Authenticated != want || (want && (v.CSRFToken != csrf || v.FileReviewScope != fileReviewScope(csrf))) {
		t.Fatalf("unexpected session result: HTTP %d authenticated=%v (want %v), same CSRF=%v", w.Code, v.Authenticated, want, v.CSRFToken == csrf)
	}
}
func TestRememberLoginAcrossWorkerReplacement(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	dir := t.TempDir()
	s, store := newAuthFixture(t, dir)
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	if c.MaxAge != 30*86400 || !c.HttpOnly || c.SameSite != http.SameSiteLaxMode {
		t.Fatal("remember cookie attributes")
	}
	verifyAuthSession(t, s, c, csrf, true)
	if err := store.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	s, store = newAuthFixture(t, dir)
	defer store.Close(context.Background())
	verifyAuthSession(t, s, c, csrf, true)
	if w := authRequest(t, s, "POST", "logout", nil, c, csrf); w.Code != 200 {
		t.Fatalf("logout %d", w.Code)
	}
	verifyAuthSession(t, s, c, csrf, false)
}

func TestConsoleSessionLifetimesAndUnavailableStore(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	ctx := context.Background()
	s, store := newAuthFixture(t, t.TempDir())
	defer store.Close(ctx)
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", false)
	if c.MaxAge != 0 || !c.Expires.IsZero() {
		t.Fatal("unchecked must be a browser-session cookie")
	}
	var key string
	var exp int64
	if err := store.Runtime.ReadDB().QueryRow("SELECT lookup_key,expires_unix FROM console_session").Scan(&key, &exp); err != nil {
		t.Fatal(err)
	}
	if key == c.Value || key == csrf || time.Until(time.Unix(exp, 0)) > 24*time.Hour || time.Until(time.Unix(exp, 0)) < 23*time.Hour {
		t.Fatal("incorrect server lifetime or bearer persisted")
	}
	if err := store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "UPDATE console_session SET expires_unix=?", time.Now().Unix()-1)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	verifyAuthSession(t, s, c, csrf, false)
	c, csrf = authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	if err := store.Runtime.ReadDB().QueryRow("SELECT expires_unix FROM console_session").Scan(&exp); err != nil {
		t.Fatal(err)
	}
	if d := time.Until(time.Unix(exp, 0)); d > 720*time.Hour || d < 719*time.Hour {
		t.Fatal("remember lifetime")
	}
	verifyAuthSession(t, s, c, csrf, true)
	var after int64
	_ = store.Runtime.ReadDB().QueryRow("SELECT expires_unix FROM console_session").Scan(&after)
	if exp != after {
		t.Fatal("session validation extended expiry")
	}
	if err := store.Runtime.ReadDB().Close(); err != nil {
		t.Fatal(err)
	}
	if w := authRequest(t, s, "GET", "session", nil, c, ""); w.Code != 503 {
		t.Fatalf("DB outage must not sign out: %d", w.Code)
	}
}
func TestConsoleAccountRotationAcrossWorkers(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	dir := t.TempDir()
	ctx := context.Background()
	first, ds1 := newAuthFixture(t, dir)
	defer ds1.Close(ctx)
	peer, ds2 := newAuthFixture(t, dir)
	defer ds2.Close(ctx)
	c1, csrf1 := authLoginFixture(t, first, "fixture", "fixture-only-secret", true)
	c2, csrf2 := authLoginFixture(t, peer, "fixture", "fixture-only-secret", true)
	w := authRequest(t, first, "POST", "account", map[string]string{"username": "new-fixture", "currentPassword": "fixture-only-secret", "newPassword": "new-fixture-only-password"}, c1, csrf1)
	if w.Code != 200 {
		t.Fatalf("account update %d", w.Code)
	}
	verifyAuthSession(t, first, c1, csrf1, false)
	verifyAuthSession(t, peer, c2, csrf2, false)
	c3, csrf3 := authLoginFixture(t, peer, "new-fixture", "new-fixture-only-password", true)
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "unrelated-new-env-password")
	third, ds3 := newAuthFixture(t, dir)
	defer ds3.Close(ctx)
	verifyAuthSession(t, third, c3, csrf3, true)
	if w := authRequest(t, third, "POST", "login", map[string]string{"username": "fixture", "password": "unrelated-new-env-password"}, nil, ""); w.Code != 401 {
		t.Fatalf("saved auth overrides environment: %d", w.Code)
	}
	w = authRequest(t, third, "POST", "logout", nil, c3, csrf3)
	if w.Code != 200 {
		t.Fatalf("logout %d", w.Code)
	}
	verifyAuthSession(t, peer, c3, csrf3, false)
}
func TestConsoleBootstrapCredentialChangeInvalidatesSession(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	dir := t.TempDir()
	ctx := context.Background()
	s, ds := newAuthFixture(t, dir)
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	ds.Close(ctx)
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "changed-fixture-secret")
	s, ds = newAuthFixture(t, dir)
	defer ds.Close(ctx)
	verifyAuthSession(t, s, c, csrf, false)
}

func TestConsoleWrongCurrentPasswordIsValidationError(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	s, ds := newAuthFixture(t, t.TempDir())
	defer ds.Close(context.Background())
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	payload := map[string]string{"username": "new-user", "currentPassword": "incorrect", "newPassword": "fixture-revised-secret"}
	if w := authRequest(t, s, "POST", "account", payload, nil, ""); w.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated account write = %d", w.Code)
	}
	if w := authRequest(t, s, "POST", "account", payload, c, ""); w.Code != http.StatusForbidden {
		t.Fatalf("without CSRF account write = %d", w.Code)
	}
	w := authRequest(t, s, "POST", "account", payload, c, csrf)
	if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "当前密码不正确") || len(w.Result().Cookies()) != 0 {
		t.Fatalf("wrong password must be a validation error without cookie changes: %d", w.Code)
	}
	verifyAuthSession(t, s, c, csrf, true)
	payload["currentPassword"] = "fixture-only-secret"
	if w := authRequest(t, s, "POST", "account", payload, c, csrf); w.Code != http.StatusOK {
		t.Fatalf("correcting password on same session must work: %d", w.Code)
	}
	verifyAuthSession(t, s, c, csrf, false)
}
