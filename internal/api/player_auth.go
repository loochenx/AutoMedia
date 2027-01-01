package api

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"
)

const playerTTL = 30 * 86400

var playerNamePattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{3,64}$`)
var playerTokenPattern = regexp.MustCompile(`^ma-player-[a-f0-9]{64}$`)
var errPlayerAuth = errors.New("player auth")
var errPlayerDenied = errors.New("player denied")
var errPlayerConflict = errors.New("player conflict")
var errPlayerRate = errors.New("player rate limit")
var errPlayerInput = errors.New("player invalid input")
var errPlayerNotFound = errors.New("player subscription not found")

type playerCredential struct {
	ID, Username   string
	Salt, Verifier []byte
	Generation     int64
	Enabled        bool
}
type playerQuery interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func readPlayerCredential(ctx context.Context, q playerQuery, username string) (playerCredential, error) {
	var a playerCredential
	err := q.QueryRowContext(ctx, `SELECT id,username,salt,verifier,generation,enabled FROM player_principal WHERE username=?`, username).Scan(&a.ID, &a.Username, &a.Salt, &a.Verifier, &a.Generation, &a.Enabled)
	return a, err
}
func playerSalt() ([]byte, error) { b := make([]byte, 16); _, err := rand.Read(b); return b, err }
func playerSecret() (string, error) {
	var b [32]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
}
func playerHash(v string) string { h := sha256.Sum256([]byte(v)); return hex.EncodeToString(h[:]) }

// Terminated TLS is accepted ONLY from an explicitly configured exact proxy
// IP whose operator guarantees it overwrites X-Forwarded-Proto. Never infer
// trust from Host, loopback, X-Forwarded-For or client-supplied headers alone.
func playerSecure(r *http.Request) bool {
	if r.TLS != nil {
		return true
	}
	trusted := net.ParseIP(strings.TrimSpace(os.Getenv("AUTOMEDIA_PLAYER_TRUSTED_PROXY_IP")))
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	return err == nil && trusted != nil && trusted.Equal(net.ParseIP(host)) &&
		len(r.Header.Values("X-Forwarded-Proto")) == 1 && r.Header.Get("X-Forwarded-Proto") == "https"
}
func playerNoStore(w http.ResponseWriter) { w.Header().Set("Cache-Control", "no-store") }
func playerError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errPlayerAuth), errors.Is(err, sql.ErrNoRows):
		WriteJSON(w, 401, map[string]string{"detail": "播放器登录无效或未启用"})
	case errors.Is(err, errPlayerNotFound):
		WriteJSON(w, 404, map[string]string{"detail": "未找到可操作的播放器订阅"})
	case errors.Is(err, errPlayerDenied):
		WriteJSON(w, 403, map[string]string{"detail": "无权执行该播放器操作"})
	case errors.Is(err, errPlayerRate):
		w.Header().Set("Retry-After", "60")
		WriteJSON(w, 429, map[string]string{"detail": "请求过多，请稍后再试"})
	case errors.Is(err, errPlayerConflict):
		WriteJSON(w, 409, map[string]string{"detail": "订阅范围或状态冲突，请在管理端处理"})
	case errors.Is(err, errPlayerInput):
		WriteJSON(w, 422, map[string]string{"detail": "播放器请求格式或范围无效"})
	default:
		WriteJSON(w, 503, map[string]string{"detail": "播放器服务暂不可用"})
	}
}
func readPlayerJSON(w http.ResponseWriter, r *http.Request, v any) error {
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 16384))
	if err != nil {
		return errPlayerInput
	}
	// Detect duplicate keys before typed decoding, rather than silently
	// accepting the last identity/credential in a malformed request.
	scan := json.NewDecoder(bytes.NewReader(raw))
	first, e := scan.Token()
	if e != nil || first != json.Delim('{') {
		return errPlayerInput
	}
	seen := map[string]bool{}
	for scan.More() {
		key, e := scan.Token()
		name, ok := key.(string)
		if e != nil || !ok || seen[name] {
			return errPlayerInput
		}
		seen[name] = true
		var value json.RawMessage
		if scan.Decode(&value) != nil {
			return errPlayerInput
		}
	}
	if end, e := scan.Token(); e != nil || end != json.Delim('}') {
		return errPlayerInput
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return errPlayerInput
	}
	if dec.Decode(new(any)) != io.EOF {
		return errPlayerInput
	}
	return nil
}
func (s *Server) playerReady(w http.ResponseWriter, r *http.Request) bool {
	playerNoStore(w)
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		playerError(w, errors.New("store unavailable"))
		return false
	}
	if s.v6 == nil || s.v6.authDisabled {
		playerError(w, errPlayerAuth)
		return false
	}
	if !playerSecure(r) {
		playerError(w, errPlayerDenied)
		return false
	}
	return true
}

// Bounded durable fixed-window admission. One global quota prevents username
// variation from bypassing PBKDF cost; per-principal limit protects credentials.
func (s *Server) limitPlayerLogin(ctx context.Context, username string) error {
	now := time.Now().Unix() / 60
	return s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		prefix := time.Unix(now*60, 0).UTC().Format("200601021504")
		if _, err := tx.ExecContext(ctx, `DELETE FROM player_login_limit WHERE window < ?`, prefix); err != nil {
			return err
		}
		for _, v := range []struct {
			key string
			max int
		}{{prefix + ":global", 60}, {prefix + ":" + playerHash(username), 8}} {
			var n int
			err := tx.QueryRowContext(ctx, `INSERT INTO player_login_limit(window,count) VALUES(?,1) ON CONFLICT(window) DO UPDATE SET count=count+1 RETURNING count`, v.key).Scan(&n)
			if err != nil {
				return err
			}
			if n > v.max {
				return errPlayerRate
			}
		}
		return nil
	})
}
func (s *Server) handlePlayerLogin(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if strings.EqualFold(strings.TrimSpace(strings.Split(r.Header.Get("Content-Type"), ";")[0]), "application/x-www-form-urlencoded") {
		r.Body = http.MaxBytesReader(w, r.Body, 16384)
		if err := r.ParseForm(); err != nil || len(r.PostForm["username"]) != 1 || len(r.PostForm["password"]) != 1 {
			playerError(w, errPlayerInput)
			return
		}
		req.Username, req.Password = r.PostForm.Get("username"), r.PostForm.Get("password")
	} else if err := readPlayerJSON(w, r, &req); err != nil {
		playerError(w, err)
		return
	}
	if !playerNamePattern.MatchString(req.Username) || len(req.Password) > 256 {
		playerError(w, errPlayerAuth)
		return
	}
	ctx := r.Context()
	cfg, err := readPlayerRuntime(ctx, s.store.Core.ReadDB())
	if err != nil {
		playerError(w, err)
		return
	}
	if !cfg.Enabled {
		playerError(w, errPlayerAuth)
		return
	}
	if err = s.limitPlayerLogin(ctx, req.Username); err != nil {
		playerError(w, err)
		return
	}
	if !s.v6.startCredentialCheck(w) {
		return
	}
	defer func() { <-s.v6.credentialChecks }()
	a, err := readPlayerCredential(ctx, s.store.Core.ReadDB(), req.Username)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		playerError(w, err)
		return
	}
	// Same KDF for unknown user; verification never falls back to admin.
	salt := a.Salt
	if len(salt) != 16 {
		salt = make([]byte, 16)
	}
	actual, kerr := consoleVerifier(req.Password, salt)
	if kerr != nil || !a.Enabled || len(a.Salt) != 16 || len(a.Verifier) != 32 || subtle.ConstantTimeCompare(actual, a.Verifier) != 1 {
		playerError(w, errPlayerAuth)
		return
	}
	secret, e := playerSecret()
	if e != nil {
		playerError(w, e)
		return
	}
	token := "ma-player-" + secret
	err = s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		cfg, e := readPlayerRuntime(ctx, tx)
		if e != nil {
			return e
		}
		if !cfg.Enabled {
			return errPlayerAuth
		}
		current, e := readPlayerCredential(ctx, tx, req.Username)
		if e != nil {
			return e
		}
		if current.ID != a.ID || current.Generation != a.Generation || !current.Enabled {
			return errPlayerAuth
		}
		now := time.Now().Unix()
		if _, e = tx.ExecContext(ctx, `DELETE FROM player_session WHERE expires_at<=?`, now); e != nil {
			return e
		}
		// A device has bounded simultaneous sessions. Old sessions can be explicitly
		// revoked in settings; never silently displace them for another login.
		var count int
		if e = tx.QueryRowContext(ctx, `SELECT count(*) FROM player_session WHERE principal_id=?`, a.ID).Scan(&count); e != nil {
			return e
		}
		if count >= 20 {
			return errPlayerRate
		}
		res, e := tx.ExecContext(ctx, `INSERT INTO player_session VALUES(?,?,?,?)`, playerHash(token), a.ID, a.Generation, now+playerTTL)
		if e != nil {
			return e
		}
		if n, e := res.RowsAffected(); e != nil || n != 1 {
			return errors.New("session not persisted")
		}
		// Read back before commit: an ignored/corrupt write cannot issue a token.
		var stored string
		return tx.QueryRowContext(ctx, `SELECT token_sha256 FROM player_session WHERE token_sha256=? AND principal_id=? AND generation=? AND expires_at=?`, playerHash(token), a.ID, a.Generation, now+playerTTL).Scan(&stored)
	})
	if err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]any{"access_token": token, "token_type": "bearer", "expires_in": playerTTL})
}
func authenticatePlayer(ctx context.Context, q playerQuery, r *http.Request) (playerCredential, playerRuntime, error) {
	cfg, e := readPlayerRuntime(ctx, q)
	if e != nil {
		return playerCredential{}, cfg, e
	}
	scheme, v, ok := strings.Cut(r.Header.Get("Authorization"), " ")
	if !cfg.Enabled || !ok || !strings.EqualFold(scheme, "bearer") || !playerTokenPattern.MatchString(v) || len(r.Header.Values("Authorization")) != 1 {
		return playerCredential{}, cfg, errPlayerAuth
	}
	var a playerCredential
	e = q.QueryRowContext(ctx, `SELECT p.id,p.username,p.generation,p.enabled FROM player_principal p JOIN player_session s ON s.principal_id=p.id WHERE s.token_sha256=? AND s.generation=p.generation AND p.enabled=1 AND s.expires_at>?`, playerHash(v), time.Now().Unix()).Scan(&a.ID, &a.Username, &a.Generation, &a.Enabled)
	return a, cfg, e
}

// Recheck the management authority in the same core transaction as the new
// credential or global switch. A concurrent console password change cannot
// invalidate the browser generation and nevertheless authorize a stale grant.
func (s *Server) requireCurrentPlayerAdmin(ctx context.Context, tx *sql.Tx, r *http.Request) error {
	principal := consolePrincipal(r)
	if principal.Token == "" || s.v6 == nil || s.v6.authDisabled {
		return errPlayerDenied
	}
	var a consoleAccount
	err := tx.QueryRowContext(ctx, `SELECT username,generation,salt,verifier FROM console_account WHERE singleton=1`).Scan(&a.username, &a.generation, &a.salt, &a.verifier)
	if errors.Is(err, sql.ErrNoRows) {
		a = consoleAccount{username: s.v6.adminUser}
	} else if err != nil {
		return err
	}
	var expiry int64
	err = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT expires_unix FROM console_session WHERE lookup_key=? AND expires_unix>?`, s.v6.sessionKey(a, principal.Token), time.Now().Unix()).Scan(&expiry)
	if errors.Is(err, sql.ErrNoRows) {
		return errPlayerDenied
	}
	return err
}
