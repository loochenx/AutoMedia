package proxy

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"net/url"
	"os"
	"strings"
)

var (
	// ErrSigningKeyUnavailable indicates the v6.8-compatible strm-sign.key file
	// is missing or malformed; it must be restored rather than silently rotated.
	ErrSigningKeyUnavailable = errors.New("STRM 签名密钥不可用，请恢复原 strm-sign.key")
)

var loopbackHosts = map[string]bool{
	"127.0.0.1": true,
	"localhost": true,
	"::1":       true,
	"0.0.0.0":   true,
}

// LoadSigningKey reads the raw HMAC key from strm-sign.key without silently generating a new one.
// Matches v6.8 app/services/strm.py constraints: regular file, 32..4096 bytes.
func LoadSigningKey(path string) ([]byte, error) {
	if strings.TrimSpace(path) == "" {
		return nil, ErrSigningKeyUnavailable
	}
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, ErrSigningKeyUnavailable
	}
	if info.Size() < 32 || info.Size() > 4096 {
		return nil, ErrSigningKeyUnavailable
	}
	raw, err := os.ReadFile(path)
	if err != nil || len(raw) < 32 || len(raw) > 4096 {
		return nil, ErrSigningKeyUnavailable
	}
	return raw, nil
}

// SignRedirect computes the exact v6.8 HMAC-SHA256 URL-safe base64 (unpadded) signature
// over "cloud_path\npickcode\ndrive_id".
func SignRedirect(cloudPath, pickcode, driveID string, key []byte) string {
	msg := cloudPath + "\n" + pickcode + "\n" + driveID
	mac := hmac.New(sha256.New, key)
	_, _ = mac.Write([]byte(msg))
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func isASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= 0x80 {
			return false
		}
	}
	return true
}

// VerifyRedirectSignature checks sig against the v6.8 HMAC-SHA256 signature in constant time.
func VerifyRedirectSignature(cloudPath, pickcode, driveID, sig string, key []byte) bool {
	if sig == "" || !isASCII(sig) || len(key) < 32 {
		return false
	}
	expected := SignRedirect(cloudPath, pickcode, driveID, key)
	return hmac.Equal([]byte(expected), []byte(sig))
}

// IsLoopbackBaseURL returns true when baseURL targets a loopback host unreachable by external players.
func IsLoopbackBaseURL(baseURL string) bool {
	u, err := url.Parse(strings.TrimSpace(baseURL))
	if err != nil {
		return false
	}
	return loopbackHosts[strings.ToLower(u.Hostname())]
}

// BuildSTRMURL constructs a v6.8-compatible signed /redirect playback URL for a .strm file.
func BuildSTRMURL(baseURL, cloudPath, pickcode, driveID string, key []byte) (string, error) {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		return "", fmt.Errorf("未配置公开重定向地址")
	}
	if IsLoopbackBaseURL(base) {
		return "", fmt.Errorf("公开重定向地址不能使用本机回环地址")
	}
	if len(key) < 32 {
		return "", ErrSigningKeyUnavailable
	}
	sig := SignRedirect(cloudPath, pickcode, driveID, key)
	return fmt.Sprintf("%s/redirect?path=%s&pickcode=%s&driveId=%s&sig=%s",
		base,
		url.QueryEscape(cloudPath),
		url.QueryEscape(pickcode),
		url.QueryEscape(driveID),
		sig,
	), nil
}

// ParseRedirectURL extracts (cloudPath, pickcode, driveID, sig) from a v6.8 /redirect URL.
func ParseRedirectURL(raw string) (cloudPath, pickcode, driveID, sig string, ok bool) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return "", "", "", "", false
	}
	if strings.TrimRight(u.Path, "/") != "/redirect" {
		return "", "", "", "", false
	}
	q := u.Query()
	cloudPath = q.Get("path")
	pickcode = q.Get("pickcode")
	driveID = q.Get("driveId")
	sig = q.Get("sig")
	if cloudPath == "" || pickcode == "" {
		return "", "", "", "", false
	}
	return cloudPath, pickcode, driveID, sig, true
}
