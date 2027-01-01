package pansou

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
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
