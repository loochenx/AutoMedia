package sourceguard

import (
	"math"
	"net/http"
	"testing"
	"time"
)

func TestRetryWaitAndChallengeClassification(t *testing.T) {
	now := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	for _, case_ := range []struct {
		input string
		want  time.Duration
	}{
		{"14400", 4 * time.Hour}, {now.Add(13 * time.Hour).Format(http.TimeFormat), 13 * time.Hour}, {"0", time.Hour}, {"-100", time.Hour}, {"", time.Hour}, {"999999999999999999999999999999", time.Duration(math.MaxInt64)},
	} {
		if got := RetryWait(case_.input, now); got != case_.want {
			t.Fatalf("%q: %v, want %v", case_.input, got, case_.want)
		}
	}
	for _, case_ := range []struct {
		body string
		want bool
	}{
		{"<html><title>CAPTCHA verification required</title></html>", true},
		{"<html><title>403 Forbidden</title></html>", false},
		{"<rss><channel><item><title>CAPTCHA verification required</title></item></channel></rss>", false},
		{`{"code":403,"message":"captcha verification required"}`, true},
		{`{"code":0,"data":{"title":"captcha verification required"}}`, false},
	} {
		if got := ExplicitChallenge(http.Header{}, []byte(case_.body)); got != case_.want {
			t.Fatalf("%s -> %t", case_.body, got)
		}
	}
}
