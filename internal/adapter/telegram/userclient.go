package telegram

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/png"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gotd/td/session"
	gotd "github.com/gotd/td/telegram"
	"github.com/gotd/td/telegram/auth/qrlogin"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
	"rsc.io/qr"
)

const (
	tgShortHost = "t" + ".me"
	tgAltHost   = "telegram" + ".me"
)

var (
	ErrNotConfigured   = errors.New("未配置 Telegram API ID 或 API Hash")
	ErrNoActiveQR      = errors.New("二维码不存在或已过期")
	ErrNotAwaiting2FA  = errors.New("当前不在两步验证阶段")
	ErrNotAuthorized   = errors.New("Telegram 账号未登录")
	ErrInvalidPassword = errors.New("两步验证密码无效")
	ErrLogoutPending   = errors.New("上次注销尚未完成，请先重试注销")
	ErrSessionRead     = errors.New("无法读取本地 Telegram 会话，请稍后重试")
	ErrSessionSave     = errors.New("无法保存本地 Telegram 会话，请稍后重试")
	ErrSessionClear    = errors.New("本地会话未能清理，请重试注销")
	ErrQRReplaced      = errors.New("登录请求已替换，请查看最新二维码")
)

// SessionStore persists opaque MTProto session bytes (e.g. in core.db app_config).
type SessionStore interface {
	LoadSession(ctx context.Context) ([]byte, error)
	SaveSession(ctx context.Context, data []byte) error
	ClearSession(ctx context.Context) error
}

type sessionStorageAdapter struct {
	store  SessionStore
	runCtx context.Context
	gate   *sync.Mutex
}

func (a *sessionStorageAdapter) LoadSession(ctx context.Context) ([]byte, error) {
	if a.store == nil {
		return nil, session.ErrNotFound
	}
	if a.gate != nil {
		a.gate.Lock()
		defer a.gate.Unlock()
	}
	if a.runCtx != nil && a.runCtx.Err() != nil {
		return nil, a.runCtx.Err()
	}
	b, err := a.store.LoadSession(ctx)
	if err != nil {
		if errors.Is(err, session.ErrNotFound) {
			return nil, session.ErrNotFound
		}
		return nil, ErrSessionRead
	}
	if len(b) == 0 {
		return nil, session.ErrNotFound
	}
	return b, nil
}

func (a *sessionStorageAdapter) StoreSession(ctx context.Context, data []byte) error {
	if a.store == nil {
		return nil
	}
	// A write already admitted before cancellation completes before logout clears
	// the store; later writes check cancellation after acquiring the same gate.
	if a.gate != nil {
		a.gate.Lock()
		defer a.gate.Unlock()
	}
	if a.runCtx != nil && a.runCtx.Err() != nil {
		return a.runCtx.Err()
	}
	if err := a.store.SaveSession(ctx, data); err != nil {
		return ErrSessionSave
	}
	return nil
}

// AccountUser holds safe display info for the logged-in Telegram user account.
type AccountUser struct {
	ID        int64  `json:"id"`
	Username  string `json:"username,omitempty"`
	FirstName string `json:"firstName,omitempty"`
	LastName  string `json:"lastName,omitempty"`
	Phone     string `json:"phone,omitempty"`
}

// AccountState mirrors the frontend TelegramAccountState contract.
type AccountState struct {
	Status      string       `json:"status"` // logged_out | connecting | pending | password_required | authorized | expired | failed
	LoggedIn    bool         `json:"loggedIn"`
	QRExpiresAt string       `json:"qrExpiresAt,omitempty"`
	User        *AccountUser `json:"user,omitempty"`
	Error       string       `json:"error,omitempty"`
}

// ResolvedChannel represents a parsed/resolved Telegram channel entry.
type ResolvedChannel struct {
	Raw        string `json:"raw"`
	ChannelID  string `json:"channelId"`
	NumericID  int64  `json:"numericId,omitempty"`
	AccessHash int64  `json:"accessHash,omitempty"`
	Username   string `json:"username,omitempty"`
	Title      string `json:"title"`
	Display    string `json:"display"`
	Status     string `json:"status"` // ready | private | invalid | inaccessible
	CanSave    bool   `json:"canSave"`
	Reason     string `json:"reason,omitempty"`
}

// ChannelMessage represents a message read from a monitored Telegram channel.
type ChannelMessage struct {
	ID    int             `json:"id"`
	Date  time.Time       `json:"date"`
	Text  string          `json:"text"`
	Links []ExtractedLink `json:"links"`
}

// UserClient manages a real MTProto user session (QR login, 2FA, channel resolution & history sync).
type UserClient struct {
	mu sync.RWMutex
	// Serialize start/restore initialization against logout (not the long-lived QR wait).
	opMu sync.Mutex
	// Fence canceled session writes against durable logout.
	sessionMu  sync.Mutex
	generation uint64
	store      SessionStore

	state       AccountState
	qrURL       string
	qrPNG       []byte
	qrExpiresAt time.Time

	cancel  context.CancelFunc
	api     *tg.Client
	twoFACh chan passwordAttempt
	runDone <-chan struct{}

	// Optional hooks for unit tests without live MTProto traffic.
	FetchHook   func(ctx context.Context, channelID, username string, accessHash int64, minID, limit int) ([]ChannelMessage, error)
	ResolveHook func(ctx context.Context, raw string) (ResolvedChannel, bool)
}

func NewUserClient(store SessionStore) *UserClient {
	return &UserClient{
		store: store,
		state: AccountState{
			Status:   "logged_out",
			LoggedIn: false,
		},
	}
}

// State returns a snapshot of the current account login state.
func (c *UserClient) State() AccountState {
	c.mu.RLock()
	defer c.mu.RUnlock()
	st := c.state
	if st.Status == "pending" && !c.qrExpiresAt.IsZero() && time.Now().After(c.qrExpiresAt) {
		st.Status = "expired"
		st.LoggedIn = false
	}
	return st
}

// QRImagePNG returns the current pending QR code as PNG bytes.
func (c *UserClient) QRImagePNG() ([]byte, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.state.Status != "pending" || len(c.qrPNG) == 0 {
		return nil, ErrNoActiveQR
	}
	if !c.qrExpiresAt.IsZero() && time.Now().After(c.qrExpiresAt) {
		return nil, ErrNoActiveQR
	}
	out := make([]byte, len(c.qrPNG))
	copy(out, c.qrPNG)
	return out, nil
}

// SetPendingQRForTest populates a pending QR state (used in unit tests).
func (c *UserClient) SetPendingQRForTest(qrURL string, ttl time.Duration) error {
	pngBytes, err := RenderQRPNG(qrURL, 256)
	if err != nil {
		return err
	}
	exp := time.Now().UTC().Add(ttl)
	c.mu.Lock()
	defer c.mu.Unlock()
	c.qrURL = qrURL
	c.qrPNG = pngBytes
	c.qrExpiresAt = exp
	c.state = AccountState{
		Status:      "pending",
		LoggedIn:    false,
		QRExpiresAt: exp.Format(time.RFC3339),
	}
	return nil
}

// SetAuthorizedForTest marks the client authorized (used in unit tests).
func (c *UserClient) SetAuthorizedForTest(u *AccountUser) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.qrURL = ""
	c.qrPNG = nil
	c.qrExpiresAt = time.Time{}
	c.generation++
	c.state = AccountState{
		Status:   "authorized",
		LoggedIn: true,
		User:     u,
	}
}

// RenderQRPNG encodes content into a crisp square PNG QR code with a white quiet zone.
func RenderQRPNG(content string, targetPx int) ([]byte, error) {
	code, err := qr.Encode(content, qr.M)
	if err != nil {
		return nil, err
	}
	if targetPx < 128 {
		targetPx = 256
	}
	quiet := 4
	totalModules := code.Size + quiet*2
	scale := targetPx / totalModules
	if scale < 2 {
		scale = 2
	}
	imgSize := totalModules * scale
	img := image.NewGray(image.Rect(0, 0, imgSize, imgSize))
	white := color.Gray{Y: 255}
	black := color.Gray{Y: 0}
	for y := 0; y < imgSize; y++ {
		for x := 0; x < imgSize; x++ {
			img.SetGray(x, y, white)
		}
	}
	for my := 0; my < code.Size; my++ {
		for mx := 0; mx < code.Size; mx++ {
			if code.Black(mx, my) {
				x0 := (mx + quiet) * scale
				y0 := (my + quiet) * scale
				for dy := 0; dy < scale; dy++ {
					for dx := 0; dx < scale; dx++ {
						img.SetGray(x0+dx, y0+dy, black)
					}
				}
			}
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

// RestoreIfSessionExists reconnects in the background if a persisted MTProto session is present.
func (c *UserClient) RestoreIfSessionExists(ctx context.Context, apiID int, apiHash, proxyURL string) {
	if apiID <= 0 || strings.TrimSpace(apiHash) == "" || c.store == nil {
		return
	}
	c.opMu.Lock()
	defer c.opMu.Unlock()
	c.mu.RLock()
	blocked := c.cancel != nil || c.state.Status == "logout_failed"
	c.mu.RUnlock()
	if blocked {
		return
	}
	data, err := (&sessionStorageAdapter{store: c.store, gate: &c.sessionMu}).LoadSession(ctx)
	if errors.Is(err, session.ErrNotFound) || (err == nil && len(data) == 0) {
		return
	}
	c.mu.Lock()
	if err != nil {
		c.state = AccountState{Status: "failed", Error: ErrSessionRead.Error()}
		c.mu.Unlock()
		return
	}
	runCtx, cancel := context.WithCancel(context.Background())
	c.cancel = cancel
	c.runDone = runCtx.Done()
	c.state = AccountState{Status: "connecting", LoggedIn: false}
	c.mu.Unlock()

	go c.runExistingSession(runCtx, apiID, strings.TrimSpace(apiHash), proxyURL)
}

func (c *UserClient) runExistingSession(runCtx context.Context, apiID int, apiHash, proxyURL string) {
	resolver, err := resolverForProxy(proxyURL)
	if err != nil {
		c.mu.Lock()
		if runCtx.Err() == nil && c.state.Status != "logging_out" {
			c.state = AccountState{Status: "failed", Error: err.Error()}
		}
		c.mu.Unlock()
		return
	}
	client := gotd.NewClient(apiID, apiHash, gotd.Options{
		Resolver:       resolver,
		SessionStorage: &sessionStorageAdapter{store: c.store, runCtx: runCtx, gate: &c.sessionMu},
	})
	err = client.Run(runCtx, func(ctx context.Context) error {
		st, err := client.Auth().Status(ctx)
		if err != nil {
			return err
		}
		if !st.Authorized {
			c.mu.Lock()
			if runCtx.Err() != nil || c.state.Status == "logging_out" {
				c.mu.Unlock()
				return context.Canceled
			}
			c.state = AccountState{Status: "logged_out", LoggedIn: false}
			c.api = nil
			c.mu.Unlock()
			return nil
		}
		self, _ := client.Self(ctx)
		c.markAuthorized(runCtx, client.API(), self)
		<-ctx.Done()
		return ctx.Err()
	})
	if err != nil && !errors.Is(err, context.Canceled) {
		c.mu.Lock()
		if runCtx.Err() != nil || c.state.Status == "logging_out" {
			c.mu.Unlock()
			return
		}
		if c.state.Status == "connecting" {
			c.state = AccountState{Status: "failed", LoggedIn: false, Error: err.Error()}
		}
		c.api = nil
		c.mu.Unlock()
	}
}

// StartQR starts a new MTProto QR login session and waits for the first QR token (or existing auth).
func (c *UserClient) StartQR(ctx context.Context, apiID int, apiHash, proxyURL string) (AccountState, error) {
	apiHash = strings.TrimSpace(apiHash)
	if apiID <= 0 || apiHash == "" {
		return c.State(), ErrNotConfigured
	}

	resolver, err := resolverForProxy(proxyURL)
	if err != nil {
		return c.State(), err
	}
	c.opMu.Lock()
	if ctx.Err() != nil {
		c.opMu.Unlock()
		return c.State(), ctx.Err()
	}
	if c.State().Status == "logout_failed" {
		c.opMu.Unlock()
		return c.State(), ErrLogoutPending
	}
	c.stopLocked()

	runCtx, cancel := context.WithCancel(context.Background())
	twoFACh := make(chan passwordAttempt)
	readyCh := make(chan error, 1)

	c.mu.Lock()
	c.cancel = cancel
	c.twoFACh = twoFACh
	c.runDone = runCtx.Done()
	c.qrURL = ""
	c.qrPNG = nil
	c.qrExpiresAt = time.Time{}
	c.state = AccountState{Status: "connecting", LoggedIn: false}
	c.mu.Unlock()
	c.opMu.Unlock()

	go func() {
		dispatcher := tg.NewUpdateDispatcher()
		loggedIn := qrlogin.OnLoginToken(dispatcher)
		client := gotd.NewClient(apiID, apiHash, gotd.Options{
			Resolver:       resolver,
			SessionStorage: &sessionStorageAdapter{store: c.store, runCtx: runCtx, gate: &c.sessionMu},
			UpdateHandler:  dispatcher,
		})

		signalReady := func(err error) {
			select {
			case readyCh <- err:
			default:
			}
		}

		err := client.Run(runCtx, func(mctx context.Context) error {
			status, err := client.Auth().Status(mctx)
			if err != nil {
				signalReady(err)
				return err
			}
			if status.Authorized {
				self, _ := client.Self(mctx)
				c.markAuthorized(runCtx, client.API(), self)
				signalReady(nil)
				<-mctx.Done()
				return mctx.Err()
			}

			qrFlow := qrlogin.NewQR(client.API(), apiID, apiHash, qrlogin.Options{
				Migrate: client.MigrateTo,
			})
			_, authErr := qrFlow.Auth(mctx, loggedIn, func(_ context.Context, token qrlogin.Token) error {
				pngBytes, pErr := RenderQRPNG(token.URL(), 256)
				if pErr != nil {
					return pErr
				}
				exp := token.Expires().UTC()
				c.mu.Lock()
				if runCtx.Err() != nil || c.state.Status == "logging_out" {
					c.mu.Unlock()
					return context.Canceled
				}
				c.qrURL = token.URL()
				c.qrPNG = pngBytes
				c.qrExpiresAt = exp
				c.state = AccountState{
					Status:      "pending",
					LoggedIn:    false,
					QRExpiresAt: exp.Format(time.RFC3339),
				}
				c.mu.Unlock()
				signalReady(nil)
				return nil
			})

			if authErr != nil {
				if tgerr.Is(authErr, "SESSION_PASSWORD_NEEDED") {
					c.mu.Lock()
					if runCtx.Err() != nil || c.state.Status == "logging_out" {
						c.mu.Unlock()
						return context.Canceled
					}
					c.qrURL = ""
					c.qrPNG = nil
					c.state = AccountState{Status: "password_required", LoggedIn: false}
					c.mu.Unlock()
					signalReady(nil)

					for {
						select {
						case <-mctx.Done():
							return mctx.Err()
						case attempt := <-twoFACh:
							if _, pErr := client.Auth().Password(mctx, attempt.password); pErr != nil {
								attempt.result <- pErr
								continue
							}
							self, _ := client.Self(mctx)
							c.markAuthorized(runCtx, client.API(), self)
							attempt.result <- nil
							<-mctx.Done()
							return mctx.Err()
						}
					}
				}
				signalReady(authErr)
				return authErr
			}

			self, _ := client.Self(mctx)
			c.markAuthorized(runCtx, client.API(), self)
			signalReady(nil)
			<-mctx.Done()
			return mctx.Err()
		})

		if err != nil && !errors.Is(err, context.Canceled) {
			c.mu.Lock()
			if runCtx.Err() != nil || c.state.Status == "logging_out" {
				c.mu.Unlock()
				return
			}
			c.api = nil
			c.qrURL = ""
			c.qrPNG = nil
			c.state = AccountState{Status: "failed", LoggedIn: false, Error: err.Error()}
			c.mu.Unlock()
			signalReady(err)
		}
	}()

	return c.waitFirstQR(ctx, runCtx, readyCh)
}

func (c *UserClient) waitFirstQR(ctx, runCtx context.Context, readyCh <-chan error) (AccountState, error) {
	waitCtx, waitCancel := context.WithTimeout(ctx, 20*time.Second)
	defer waitCancel()
	select {
	case err := <-readyCh:
		if err != nil {
			return c.finishUndeliveredQR(runCtx, err.Error()), err
		}
		if waitCtx.Err() != nil {
			return c.finishUndeliveredQR(runCtx, "连接已中断，请重新生成二维码"), waitCtx.Err()
		}
		c.mu.RLock()
		st, current := c.state, c.runDone == runCtx.Done() && runCtx.Err() == nil && c.state.Status != "logging_out"
		c.mu.RUnlock()
		if !current {
			return c.State(), ErrQRReplaced
		}
		if st.Status == "failed" {
			return c.finishUndeliveredQR(runCtx, st.Error), errors.New(st.Error)
		}
		return st, nil
	case <-runCtx.Done():
		return c.State(), ErrQRReplaced
	case <-waitCtx.Done():
		return c.finishUndeliveredQR(runCtx, "连接已中断，请重新生成二维码"), fmt.Errorf("连接 Telegram 服务器超时，请检查网络或代理设置")
	}
}

// A canceled initial HTTP request is not a delivered QR. Cancel only this
// attempt, and never tear down a replacement or an already-returned QR.
func (c *UserClient) finishUndeliveredQR(runCtx context.Context, message string) AccountState {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.runDone != runCtx.Done() || c.state.Status == "logging_out" || c.state.Status == "logout_failed" {
		return c.state
	}
	c.stopRunLocked()
	c.state = AccountState{Status: "failed", Error: message}
	return c.state
}

func (c *UserClient) markAuthorized(runCtx context.Context, api *tg.Client, self *tg.User) {
	var u *AccountUser
	if self != nil {
		u = &AccountUser{
			ID:        self.ID,
			Username:  self.Username,
			FirstName: self.FirstName,
			LastName:  self.LastName,
			Phone:     self.Phone,
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if runCtx.Err() != nil || c.state.Status == "logging_out" {
		return
	}
	c.api = api
	c.qrURL = ""
	c.qrPNG = nil
	c.qrExpiresAt = time.Time{}
	c.generation++
	c.state = AccountState{
		Status:   "authorized",
		LoggedIn: true,
		User:     u,
	}
}

// A result belongs to its particular HTTP submission, even if the caller left.
type passwordAttempt struct {
	password string
	result   chan error
}

// Submit2FA submits the Telegram 2FA password when the account is waiting for it.
func (c *UserClient) Submit2FA(ctx context.Context, password string) (AccountState, error) {
	if password == "" {
		return c.State(), ErrInvalidPassword
	}
	c.mu.RLock()
	st := c.state.Status
	ch := c.twoFACh
	runDone := c.runDone
	c.mu.RUnlock()

	if st != "password_required" || ch == nil {
		return c.State(), ErrNotAwaiting2FA
	}

	waitCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	attempt := passwordAttempt{password: password, result: make(chan error, 1)}
	select {
	case ch <- attempt:
	case <-runDone:
		return c.State(), ErrNotAwaiting2FA
	case <-waitCtx.Done():
		return c.State(), waitCtx.Err()
	}

	select {
	case <-runDone:
		return c.State(), ErrNotAwaiting2FA
	case err := <-attempt.result:
		if err != nil {
			return c.State(), fmt.Errorf("两步验证失败: %w", err)
		}
		return c.State(), nil
	case <-waitCtx.Done():
		return c.State(), fmt.Errorf("两步验证超时")
	}
}

// Logout signs out of Telegram, stops the background client, and removes the saved session.
func (c *UserClient) Logout(ctx context.Context) error {
	c.opMu.Lock()
	defer c.opMu.Unlock()
	c.mu.Lock()
	api := c.api
	c.generation++
	c.state = AccountState{Status: "logging_out"}
	c.mu.Unlock()

	if api != nil {
		loCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
		_, _ = api.AuthLogOut(loCtx)
		cancel()
	}
	c.stopLocked()
	var clearErr error
	if c.store != nil {
		// Old StoreSession calls cannot re-create a cleared session.
		c.sessionMu.Lock()
		clearErr = c.store.ClearSession(ctx)
		c.sessionMu.Unlock()
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if clearErr != nil {
		// Do not expose raw storage errors or permit QR/session restore until
		// local revocation has actually succeeded.
		c.state = AccountState{Status: "logout_failed", Error: ErrSessionClear.Error()}
		return ErrSessionClear
	}
	c.state = AccountState{Status: "logged_out", LoggedIn: false}
	return nil
}

func (c *UserClient) stopLocked() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.stopRunLocked()
}

// Caller holds mu. Keep the canceled runDone until the next attempt so observers
// and pending HTTP waiters can detect that this generation ended.
func (c *UserClient) stopRunLocked() {
	c.generation++
	cancel := c.cancel
	c.cancel = nil
	c.api = nil
	c.twoFACh = nil
	c.qrURL = ""
	c.qrPNG = nil
	c.qrExpiresAt = time.Time{}
	if cancel != nil {
		cancel()
	}
}

// ParseChannelInput normalizes @username, short links, invite links, and -100 IDs.
func ParseChannelInput(entry string) (kind string, normalized string) {
	trimmed := strings.TrimSpace(entry)
	if trimmed == "" {
		return "invalid", ""
	}
	if strings.Contains(trimmed, "://") {
		if u, err := url.Parse(trimmed); err == nil && (strings.EqualFold(u.Host, tgShortHost) || strings.EqualFold(u.Host, tgAltHost)) {
			p := strings.Trim(u.Path, "/")
			if strings.HasPrefix(p, "+") && len(p) > 1 {
				return "invite", p[1:]
			}
			if strings.HasPrefix(p, "joinchat/") && len(p) > 9 {
				return "invite", strings.TrimPrefix(p, "joinchat/")
			}
			if p != "" && !strings.Contains(p, "/") {
				return "username", "@" + p
			}
		}
	}
	lower := strings.ToLower(trimmed)
	shortPrefix := tgShortHost + "/"
	if strings.HasPrefix(lower, shortPrefix) {
		p := strings.Trim(trimmed[len(shortPrefix):], "/")
		if strings.HasPrefix(p, "+") && len(p) > 1 {
			return "invite", p[1:]
		}
		if strings.HasPrefix(p, "joinchat/") && len(p) > 9 {
			return "invite", strings.TrimPrefix(p, "joinchat/")
		}
		if p != "" && !strings.Contains(p, "/") {
			return "username", "@" + p
		}
	}
	if strings.HasPrefix(trimmed, "@") && len(trimmed) > 2 && !strings.ContainsAny(trimmed, " \t/") {
		return "username", trimmed
	}
	if strings.HasPrefix(trimmed, "-100") && len(trimmed) > 5 {
		if _, err := strconv.ParseInt(trimmed[4:], 10, 64); err == nil {
			return "id", trimmed
		}
	}
	return "invalid", trimmed
}

// ResolveChannel resolves a single channel line using live MTProto if logged in, or format validation otherwise.
func (c *UserClient) ResolveChannel(ctx context.Context, rawEntry string) ResolvedChannel {
	if c.ResolveHook != nil {
		if res, ok := c.ResolveHook(ctx, rawEntry); ok {
			return res
		}
	}
	kind, norm := ParseChannelInput(rawEntry)
	if kind == "invalid" {
		return ResolvedChannel{
			Raw:     rawEntry,
			Title:   rawEntry,
			Display: rawEntry,
			Status:  "invalid",
			CanSave: false,
			Reason:  "请输入 @username、频道短链、-100 频道 ID 或私有邀请链接",
		}
	}

	c.mu.RLock()
	api := c.api
	loggedIn := c.state.LoggedIn
	c.mu.RUnlock()

	if !loggedIn || api == nil {
		if kind == "invite" {
			return ResolvedChannel{
				Raw:     rawEntry,
				Title:   rawEntry,
				Display: rawEntry,
				Status:  "private",
				CanSave: false,
				Reason:  "请先登录 Telegram 账号以校验私有邀请链接",
			}
		}
		uname := strings.TrimPrefix(norm, "@")
		if kind == "id" {
			uname = ""
		}
		return ResolvedChannel{
			Raw:       rawEntry,
			ChannelID: norm,
			Username:  uname,
			Title:     norm,
			Display:   norm,
			Status:    "ready",
			CanSave:   true,
		}
	}

	callCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()

	switch kind {
	case "username":
		uname := strings.TrimPrefix(norm, "@")
		resolved, err := api.ContactsResolveUsername(callCtx, &tg.ContactsResolveUsernameRequest{Username: uname})
		if err != nil {
			return ResolvedChannel{
				Raw:     rawEntry,
				Title:   norm,
				Display: norm,
				Status:  "inaccessible",
				CanSave: false,
				Reason:  fmt.Sprintf("频道解析失败：%v", err),
			}
		}
		for _, chat := range resolved.Chats {
			if ch, ok := chat.(*tg.Channel); ok {
				return ResolvedChannel{
					Raw:        rawEntry,
					ChannelID:  fmt.Sprintf("-100%d", ch.ID),
					NumericID:  ch.ID,
					AccessHash: ch.AccessHash,
					Username:   ch.Username,
					Title:      ch.Title,
					Display:    ch.Title,
					Status:     "ready",
					CanSave:    true,
				}
			}
		}
		return ResolvedChannel{
			Raw:     rawEntry,
			Title:   norm,
			Display: norm,
			Status:  "inaccessible",
			CanSave: false,
			Reason:  "未找到对应的 Telegram 频道",
		}

	case "invite":
		invite, err := api.MessagesCheckChatInvite(callCtx, norm)
		if err != nil {
			return ResolvedChannel{
				Raw:     rawEntry,
				Title:   rawEntry,
				Display: rawEntry,
				Status:  "inaccessible",
				CanSave: false,
				Reason:  fmt.Sprintf("邀请链接校验失败：%v", err),
			}
		}
		if already, ok := invite.(*tg.ChatInviteAlready); ok {
			if ch, ok := already.Chat.(*tg.Channel); ok {
				return ResolvedChannel{
					Raw:        rawEntry,
					ChannelID:  fmt.Sprintf("-100%d", ch.ID),
					NumericID:  ch.ID,
					AccessHash: ch.AccessHash,
					Username:   ch.Username,
					Title:      ch.Title,
					Display:    ch.Title,
					Status:     "ready",
					CanSave:    true,
				}
			}
		}
		return ResolvedChannel{
			Raw:     rawEntry,
			Title:   rawEntry,
			Display: rawEntry,
			Status:  "private",
			CanSave: false,
			Reason:  "请先在官方 Telegram 客户端加入此私有频道",
		}

	case "id":
		numID, _ := strconv.ParseInt(strings.TrimPrefix(norm, "-100"), 10, 64)
		dialogs, err := api.MessagesGetDialogs(callCtx, &tg.MessagesGetDialogsRequest{
			OffsetPeer: &tg.InputPeerEmpty{},
			Limit:      200,
		})
		if err == nil {
			var chats []tg.ChatClass
			switch d := dialogs.(type) {
			case *tg.MessagesDialogs:
				chats = d.Chats
			case *tg.MessagesDialogsSlice:
				chats = d.Chats
			}
			for _, chat := range chats {
				if ch, ok := chat.(*tg.Channel); ok && ch.ID == numID {
					return ResolvedChannel{
						Raw:        rawEntry,
						ChannelID:  norm,
						NumericID:  ch.ID,
						AccessHash: ch.AccessHash,
						Username:   ch.Username,
						Title:      ch.Title,
						Display:    ch.Title,
						Status:     "ready",
						CanSave:    true,
					}
				}
			}
		}
		return ResolvedChannel{
			Raw:       rawEntry,
			ChannelID: norm,
			NumericID: numID,
			Title:     norm,
			Display:   norm,
			Status:    "ready",
			CanSave:   true,
		}
	}

	return ResolvedChannel{Raw: rawEntry, Title: rawEntry, Display: rawEntry, Status: "invalid", CanSave: false}
}

// SyncSession binds a read and its commit to the same authenticated client.
// No lock is held while waiting on Telegram.
type SyncSession struct {
	client     *UserClient
	generation uint64
	UserID     int64
	api        *tg.Client
}

func (c *UserClient) SyncSession() (SyncSession, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if !c.state.LoggedIn || c.state.Status != "authorized" || c.state.User == nil || c.state.User.ID <= 0 || (c.api == nil && c.FetchHook == nil) {
		return SyncSession{}, ErrNotAuthorized
	}
	return SyncSession{c, c.generation, c.state.User.ID, c.api}, nil
}

func (ss SyncSession) WithCurrent(fn func() error) error {
	c := ss.client
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.generation != ss.generation || c.api != ss.api || !c.state.LoggedIn || c.state.User == nil || c.state.User.ID != ss.UserID {
		return ErrNotAuthorized
	}
	return fn()
}

func (ss SyncSession) FetchChannelMessages(ctx context.Context, channelID, username string, accessHash int64, minID, limit int) ([]ChannelMessage, error) {
	if err := ss.WithCurrent(func() error { return ctx.Err() }); err != nil {
		return nil, err
	}
	if hook := ss.client.FetchHook; hook != nil {
		return hook(ctx, channelID, username, accessHash, minID, limit)
	}
	api := ss.api
	if limit <= 0 || limit > 200 {
		limit = 100
	}

	callCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()

	var peer tg.InputPeerClass
	if strings.HasPrefix(channelID, "-100") && accessHash != 0 {
		if numID, err := strconv.ParseInt(strings.TrimPrefix(channelID, "-100"), 10, 64); err == nil {
			peer = &tg.InputPeerChannel{ChannelID: numID, AccessHash: accessHash}
		}
	}
	if peer == nil && strings.TrimSpace(username) != "" {
		res, err := api.ContactsResolveUsername(callCtx, &tg.ContactsResolveUsernameRequest{
			Username: strings.TrimPrefix(strings.TrimSpace(username), "@"),
		})
		if err != nil {
			return nil, err
		}
		for _, chat := range res.Chats {
			if ch, ok := chat.(*tg.Channel); ok {
				peer = &tg.InputPeerChannel{ChannelID: ch.ID, AccessHash: ch.AccessHash}
				break
			}
		}
	}
	if peer == nil {
		return nil, fmt.Errorf("无法定位频道 %s（缺少 accessHash 或 username）", channelID)
	}

	if err := ss.WithCurrent(func() error { return callCtx.Err() }); err != nil {
		return nil, err
	}
	req := historyRequest(peer, minID, limit)
	hist, err := api.MessagesGetHistory(callCtx, req)

	if err != nil {
		return nil, err
	}

	var rawMsgs []tg.MessageClass
	switch h := hist.(type) {
	case *tg.MessagesMessages:
		rawMsgs = h.Messages
	case *tg.MessagesMessagesSlice:
		rawMsgs = h.Messages
	case *tg.MessagesChannelMessages:
		rawMsgs = h.Messages
	default:
		return nil, errors.New("Telegram 消息响应异常")
	}

	out := make([]ChannelMessage, 0, len(rawMsgs))
	for _, rm := range rawMsgs {
		m, ok := rm.(*tg.Message)
		if !ok {
			if id := rm.GetID(); id > minID {
				out = append(out, ChannelMessage{ID: id})
			}
			continue
		}
		if m.ID <= minID {
			continue
		}
		var sb strings.Builder
		sb.WriteString(m.Message)
		for _, ent := range m.Entities {
			if tu, ok := ent.(*tg.MessageEntityTextURL); ok && tu.URL != "" {
				sb.WriteString("\n")
				sb.WriteString(tu.URL)
			}
		}
		if m.ReplyMarkup != nil {
			if inline, ok := m.ReplyMarkup.(*tg.ReplyInlineMarkup); ok {
				for _, row := range inline.Rows {
					for _, btn := range row.Buttons {
						if ub, ok := btn.Type.(*tg.InlineButtonTypeURL); ok && ub.URL != "" {
							sb.WriteString("\n")
							sb.WriteString(ub.URL)
						}
					}
				}
			}
		}
		combined := sb.String()
		links := ExtractLinks(combined)
		out = append(out, ChannelMessage{
			ID:    m.ID,
			Date:  time.Unix(int64(m.Date), 0).UTC(),
			Text:  m.Message,
			Links: links,
		})
	}
	return out, nil
}

func historyRequest(peer tg.InputPeerClass, minID, limit int) *tg.MessagesGetHistoryRequest {
	req := &tg.MessagesGetHistoryRequest{
		Peer:  peer,
		MinID: minID,
		Limit: limit,
	}
	// Telegram defaults to newest first. Take the window immediately above
	// the checkpoint so a backlog larger than one page cannot be skipped.
	if minID > 0 {
		req.OffsetID = minID + 1
		req.AddOffset = -limit
	}
	return req
}
