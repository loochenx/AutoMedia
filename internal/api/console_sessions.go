package api

import (
	"context"
	"crypto/hmac"
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"errors"
	"net/http"
	"os"
	"strings"
	"time"
)

const sessionCookieName = "automedia_session"

type v6Session struct {
	Token, CSRF, Username      string
	ownerID, accountGeneration string
	ExpiresAt                  time.Time
}
type consoleContextKey struct{}

func consolePrincipal(r *http.Request) v6Session {
	v, _ := r.Context().Value(consoleContextKey{}).(v6Session)
	return v
}

type consoleAccount struct {
	username, generation string
	salt, verifier       []byte
}

var errAuthUnavailable = errors.New("console storage unavailable")
var errAccountChanged = errors.New("console account changed")

// Until the first explicit account change, deployment credentials are authoritative.
// Do not copy the boot password into the database or fall back to bootstrap on a DB error.
func (c *v6CompatState) account(ctx context.Context) (consoleAccount, error) {
	if c.store == nil || c.store.Core == nil {
		return consoleAccount{}, errAuthUnavailable
	}
	var a consoleAccount
	err := c.store.Core.ReadDB().QueryRowContext(ctx, "SELECT username,generation,salt,verifier FROM console_account WHERE singleton=1").Scan(&a.username, &a.generation, &a.salt, &a.verifier)
	if errors.Is(err, sql.ErrNoRows) {
		return consoleAccount{username: c.adminUser}, nil
	}
	if err == nil && (a.generation == "" || len(a.salt) != 16 || len(a.verifier) != 32 || a.username == "") {
		return consoleAccount{}, errAuthUnavailable
	}
	return a, err
}
func consoleVerifier(password string, salt []byte) ([]byte, error) {
	return pbkdf2.Key(sha256.New, password, salt, 600000, 32)
}
func (c *v6CompatState) matches(a consoleAccount, password string) bool {
	if a.generation == "" {
		return subtle.ConstantTimeCompare([]byte(c.adminPass), []byte(password)) == 1
	}
	if len(a.salt) != 16 || len(a.verifier) != 32 {
		return false
	}
	got, err := consoleVerifier(password, a.salt)
	return err == nil && subtle.ConstantTimeCompare(got, a.verifier) == 1
}
func (c *v6CompatState) changeAccount(ctx context.Context, old consoleAccount, username, password string) error {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		return err
	}
	verifier, err := consoleVerifier(password, salt)
	if err != nil {
		return err
	}
	return c.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		var r sql.Result
		var err error
		if old.generation == "" {
			r, err = tx.ExecContext(ctx, "INSERT INTO console_account(singleton,username,generation,salt,verifier) VALUES(1,?,?,?,?) ON CONFLICT(singleton) DO NOTHING", username, randomHex(32), salt, verifier)
		} else {
			r, err = tx.ExecContext(ctx, "UPDATE console_account SET username=?, generation=?, salt=?, verifier=? WHERE singleton=1 AND generation=?", username, randomHex(32), salt, verifier, old.generation)
		}
		if err != nil {
			return err
		}
		n, err := r.RowsAffected()
		if err != nil {
			return err
		}
		if n != 1 {
			return errAccountChanged
		}
		return revokePlayers(ctx, tx, "")
	})
}

// Key the verifier with the 256-bit browser bearer. Stored values are neither
// bearer equivalents nor a verifier for a low-entropy deployment password.
// Generation changes invalidate *all* existing cookies, including other workers'.
func (c *v6CompatState) sessionKey(a consoleAccount, bearer string) string {
	h := hmac.New(sha256.New, []byte(bearer))
	if a.generation == "" {
		h.Write([]byte("AutoMedia/console/bootstrap/v1\x00" + a.username + "\x00" + c.adminPass))
	} else {
		h.Write([]byte("AutoMedia/console/account/v1\x00" + a.generation))
	}
	return hex.EncodeToString(h.Sum(nil))
}
func sessionValue(a consoleAccount, token string, expiry int64) v6Session {
	d := sha256.Sum256([]byte("AutoMedia/console/csrf/v1\x00" + token))
	return v6Session{Token: token, CSRF: hex.EncodeToString(d[:]), Username: a.username, ownerID: consoleOwnerID, accountGeneration: a.generation, ExpiresAt: time.Unix(expiry, 0)}
}
func (c *v6CompatState) authenticate(r *http.Request) (v6Session, bool, error) {
	if c.authDisabled {
		return v6Session{Token: "dev", CSRF: strings.Repeat("0", 63) + "1", Username: c.adminUser, ExpiresAt: time.Now().Add(24 * time.Hour)}, true, nil
	}
	cookie, err := r.Cookie(sessionCookieName)
	if err != nil || len(cookie.Value) != 64 {
		return v6Session{}, false, nil
	}
	a, err := c.account(r.Context())
	if err != nil {
		return v6Session{}, false, err
	}
	if c.store.Runtime == nil {
		return v6Session{}, false, errAuthUnavailable
	}
	var exp int64
	err = c.store.Runtime.ReadDB().QueryRowContext(r.Context(), "SELECT expires_unix FROM console_session WHERE lookup_key=? AND expires_unix>?", c.sessionKey(a, cookie.Value), time.Now().Unix()).Scan(&exp)
	if errors.Is(err, sql.ErrNoRows) {
		return v6Session{}, false, nil
	}
	if err != nil {
		return v6Session{}, false, err
	}
	return sessionValue(a, cookie.Value, exp), true, nil
}
func (c *v6CompatState) createSession(ctx context.Context, a consoleAccount, remember bool) (v6Session, error) {
	ttl := 24 * time.Hour
	if remember {
		ttl *= 30
	}
	now := time.Now()
	token := randomHex(32)
	sess := sessionValue(a, token, now.Add(ttl).Unix())
	if c.store == nil || c.store.Runtime == nil {
		return v6Session{}, errAuthUnavailable
	}
	err := c.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, "DELETE FROM console_session WHERE expires_unix<=?", now.Unix()); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx, "INSERT INTO console_session(lookup_key,expires_unix) VALUES(?,?)", c.sessionKey(a, token), sess.ExpiresAt.Unix())
		return err
	})
	return sess, err
}
func (c *v6CompatState) revokeSession(ctx context.Context, token string) error {
	a, err := c.account(ctx)
	if err != nil {
		return err
	}
	if c.store.Runtime == nil {
		return errAuthUnavailable
	}
	return c.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "DELETE FROM console_session WHERE lookup_key=?", c.sessionKey(a, token))
		return err
	})
}
func consoleCookie(r *http.Request, value string, maxAge int) *http.Cookie {
	secure := r.TLS != nil || strings.EqualFold(os.Getenv("AUTOMEDIA_COOKIE_SECURE"), "true") || os.Getenv("AUTOMEDIA_COOKIE_SECURE") == "1"
	return &http.Cookie{Name: sessionCookieName, Value: value, Path: "/", HttpOnly: true, Secure: secure, SameSite: http.SameSiteLaxMode, MaxAge: maxAge}
}
func consoleUnavailable(w http.ResponseWriter) {
	WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "登录服务暂不可用，请稍后重试"})
}

// Bound password-verification work on smaller NAS hardware. Normal session
// checks only do indexed reads and never occupy a verification slot.
func (c *v6CompatState) startCredentialCheck(w http.ResponseWriter) bool {
	select {
	case c.credentialChecks <- struct{}{}:
		return true
	default:
		w.Header().Set("Retry-After", "1")
		consoleUnavailable(w)
		return false
	}
}
