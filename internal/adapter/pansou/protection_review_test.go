package pansou

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

func TestPanSouProtectionHeadersAndChallengeStatus(t *testing.T) {
	for _, tc := range []struct {
		status      int
		body, retry string
		cause       error
		delay       time.Duration
	}{
		{403, "<html><title>CAPTCHA verification required</title></html>", "14400", ErrSourceProtected, 4 * time.Hour},
		{503, "<html><title>CAPTCHA verification required</title></html>", "21600", ErrSourceProtected, 6 * time.Hour},
		{429, "", "14400", ErrRateLimited, 4 * time.Hour},
		{405, "", "14400", ErrSourceProtected, 4 * time.Hour},
		{200, `{"code":"429"}`, "14400", ErrRateLimited, 4 * time.Hour},
		{200, `{"code":429.0}`, "14400", ErrRateLimited, 4 * time.Hour},
		{200, `{"code":4.29e2}`, "14400", ErrRateLimited, 4 * time.Hour},
		{503, `{"code":405.00}`, "14400", ErrSourceProtected, 4 * time.Hour},
		{200, `{"code":429.00000000000001}`, "14400", ErrInvalidResponse, 0},
		{200, `{"code":"429.0"}`, "14400", ErrInvalidResponse, 0},
		{200, `{"code":4.29e9999999999}`, "14400", ErrInvalidResponse, 0},
		{403, "Forbidden", "", ErrAuthRejected, 0},
	} {
		t.Run(fmt.Sprintf("%d-%s", tc.status, tc.retry), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Retry-After", tc.retry)
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
			}))
			defer srv.Close()
			_, e := NewClient(Config{BaseURL: srv.URL, Token: "synthetic"}).Search(context.Background(), "Fixture", false)
			if !errors.Is(e, tc.cause) {
				t.Fatal(e, tc.cause)
			}
			if tc.delay > 0 && ProtectionWait(e) < tc.delay {
				t.Fatal("short retry wait", ProtectionWait(e))
			}
		})
	}
}

func TestEnvelopeProtectionCodeExact(t *testing.T) {
	for _, tc := range []struct {
		input string
		want  int
		valid bool
	}{
		{"429", 429, true}, {"429.00", 429, true}, {"4.29e2", 429, true}, {"4.05E+2", 405, true}, {`"429"`, 429, true},
		{"429.00000000000001", 0, false}, {"429.1", 0, false}, {`"429.0"`, 0, false}, {"NaN", 0, false}, {"Infinity", 0, false}, {"4e9999999999", 0, false}, {"2147483648", 0, false}, {"null", 0, false},
	} {
		n, ok := envelopeCode([]byte(tc.input))
		if ok != tc.valid || (ok && n != tc.want) {
			t.Fatal(tc.input, n, ok)
		}
	}
}

func TestPanSouRedirectCannotConcealProtection(t *testing.T) {
	var followed atomic.Bool
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { followed.Store(true) }))
	defer target.Close()
	endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("cf-mitigated", "challenge")
		w.Header().Set("Retry-After", "14400")
		http.Redirect(w, r, target.URL, 302)
	}))
	defer endpoint.Close()
	// Preserve caller transport settings without permitting a follow-up request.
	configured := &http.Client{}
	client := NewClient(Config{BaseURL: endpoint.URL, HTTPClient: configured, Token: "fixture"})
	_, e := client.HealthDetails(context.Background())
	if !errors.Is(e, ErrSourceProtected) || ProtectionWait(e) < 4*time.Hour || followed.Load() || configured.CheckRedirect != nil {
		t.Fatal("redirect protection lost or original client mutated", e, followed.Load())
	}
}
