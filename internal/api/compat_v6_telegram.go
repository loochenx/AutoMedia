package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/telegram"
	"automedia/internal/settings"
	"automedia/internal/storage/db"
)

type persistedTelegramChannel struct {
	owner           string
	scoped          bool
	ID              string `json:"id"`
	ChannelID       string `json:"channelId"`
	NumericID       int64  `json:"numericId,omitempty"`
	AccessHash      int64  `json:"accessHash,omitempty"`
	Username        string `json:"username,omitempty"`
	Title           string `json:"title"`
	Category        string `json:"category,omitempty"`
	TrustScore      int    `json:"trustScore"`
	Enabled         bool   `json:"enabled"`
	AccessState     string `json:"accessState,omitempty"`     // ok | retrying | error
	LastFailureCode string `json:"lastFailureCode,omitempty"` // channel_inaccessible | auth_required | ...
	NextRetryAt     string `json:"nextRetryAt,omitempty"`
	LastMessageID   int    `json:"lastMessageId,omitempty"`
	LastSyncedAt    string `json:"lastSyncedAt,omitempty"`
	MessageCount    int    `json:"messageCount"`
	ResourceCount   int    `json:"resourceCount"`
	CreatedAt       string `json:"createdAt"`
	UpdatedAt       string `json:"updatedAt"`
}

type telegramIndexChannelProgress struct {
	ID             string `json:"id"`
	Title          string `json:"title"`
	State          string `json:"state"`
	ProcessedCount int    `json:"processedCount"`
	ResourceCount  int    `json:"resourceCount"`
}

type telegramRecentIndexStatus struct {
	Running             bool                           `json:"running"`
	State               string                         `json:"state"`
	JobID               *string                        `json:"jobId"`
	IndexedCount        int                            `json:"indexedCount"`
	ProcessedCount      int                            `json:"processedCount"`
	ResourceCount       int                            `json:"resourceCount"`
	UniqueResourceCount int                            `json:"uniqueResourceCount"`
	Channels            []telegramIndexChannelProgress `json:"channels"`
	UpdatedAt           string                         `json:"updatedAt,omitempty"`
}

type telegramAccessCodeBackfillStatus struct {
	State          string  `json:"state"`
	JobID          *string `json:"jobId"`
	MissingOrigins int     `json:"missingOrigins"`
	Recovered      int     `json:"recovered"`
	UpdatedAt      string  `json:"updatedAt,omitempty"`
}

type telegramAccessCodeReconcileStatus struct {
	State        string  `json:"state"`
	JobID        *string `json:"jobId"`
	Processed    int     `json:"processed"`
	MessageCount int     `json:"messageCount"`
	Corrected    int     `json:"corrected"`
	Review       int     `json:"review"`
	UpdatedAt    string  `json:"updatedAt,omitempty"`
}

type coreTelegramSessionStore struct {
	effective settings.Snapshot
	store     *db.DualStore
}

func (st *coreTelegramSessionStore) LoadSession(ctx context.Context) ([]byte, error) {
	if st.store == nil || st.store.Core == nil {
		return nil, nil
	}
	// Read the session and verify its current application-credential binding
	// from the same database snapshot; a stale process must not load a newer pair.
	tx, err := st.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var b64 string
	err = tx.QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'telegram_session' AND key = 'mtproto'`,
	).Scan(&b64)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil || strings.TrimSpace(b64) == "" {
		return nil, err
	}
	if err := settings.CheckTelegramPairTx(ctx, tx, st.effective); err != nil {
		return nil, err
	}
	return base64.StdEncoding.DecodeString(strings.TrimSpace(b64))
}

func (st *coreTelegramSessionStore) SaveSession(ctx context.Context, data []byte) error {
	if st.store == nil || st.store.Core == nil {
		return nil
	}
	encoded := base64.StdEncoding.EncodeToString(data)
	now := time.Now().UTC().Format(time.RFC3339)
	return st.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if e := settings.CheckTelegramPairTx(wctx, tx, st.effective); e != nil {
			return e
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('telegram_session', 'mtproto', ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, encoded, now)
		return err
	})
}

func (st *coreTelegramSessionStore) ClearSession(ctx context.Context) error {
	if st.store == nil || st.store.Core == nil {
		return nil
	}
	return st.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		var exists bool
		if err := tx.QueryRowContext(wctx, `SELECT EXISTS (SELECT 1 FROM app_config WHERE section = 'telegram_session' AND key = 'mtproto')`).Scan(&exists); err != nil {
			return err
		}
		if !exists {
			return nil
		}
		if err := settings.CheckTelegramClearPairTx(wctx, tx, st.effective); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `DELETE FROM app_config WHERE section = 'telegram_session' AND key = 'mtproto'`)
		return err
	})
}

func (s *Server) telegramUserClient() *telegram.UserClient {
	s.clientMu.Lock()
	defer s.clientMu.Unlock()
	if s.tgUserClient == nil {
		s.tgUserClient = telegram.NewUserClient(&coreTelegramSessionStore{store: s.store, effective: s.effectiveConfig})
	}
	return s.tgUserClient
}

// TelegramUserClient returns the server's MTProto user client (useful for tests & startup restore).
func (s *Server) TelegramUserClient() *telegram.UserClient {
	return s.telegramUserClient()
}

// Telegram app_id is a positive TL int.
func parseTelegramAPIID(raw string) (int, bool) {
	id, err := strconv.ParseInt(strings.TrimSpace(raw), 10, 32)
	return int(id), err == nil && id > 0
}

// Never start a new login on the old pair while newer application credentials are
// waiting for restart. The session writer fences again in the same DB transaction.
func (s *Server) checkTelegramPair(ctx context.Context) error {
	if s.configStore == nil {
		return settings.ErrUninitialized
	}
	desired, e := s.configStore.Read(ctx)
	if e != nil {
		return e
	}
	if desired.String("telegramAPIId") != s.effectiveConfig.String("telegramAPIId") || desired.String("telegramAPIHash") != s.effectiveConfig.String("telegramAPIHash") {
		return settings.ErrConflict
	}
	return nil
}
func (s *Server) maybeRestoreTelegramSession(ctx context.Context) {
	if s.isShadowMode() || s.store == nil || s.store.Core == nil {
		return
	}
	cfg := s.effectiveConfig
	proxyURL := cfg.String("httpProxy")
	apiID, valid := parseTelegramAPIID(cfg.String("telegramAPIId"))
	if !valid || strings.TrimSpace(cfg.String("telegramAPIHash")) == "" {
		return
	}
	if s.checkTelegramPair(ctx) != nil {
		return
	}
	s.telegramUserClient().RestoreIfSessionExists(ctx, apiID, cfg.String("telegramAPIHash"), proxyURL)
}

func (s *Server) registerV6TelegramRoutes() {
	s.mux.HandleFunc("GET /api/v1/telegram/account", s.withV6Auth(s.handleV6TelegramAccount))
	s.mux.HandleFunc("POST /api/v1/telegram/auth/qr", s.withV6Auth(s.handleV6TelegramAuthQRStart))
	s.mux.HandleFunc("GET /api/v1/telegram/auth/qr/status", s.withV6Auth(s.handleV6TelegramAuthQRStatus))
	s.mux.HandleFunc("GET /api/v1/telegram/auth/qr/image", s.withV6Auth(s.handleV6TelegramAuthQRImage))
	s.mux.HandleFunc("POST /api/v1/telegram/auth/2fa", s.withV6Auth(s.handleV6TelegramAuth2FA))
	s.mux.HandleFunc("POST /api/v1/telegram/auth/logout", s.withV6Auth(s.handleV6TelegramAuthLogout))

	s.mux.HandleFunc("POST /api/v1/telegram/channels/preview", s.withV6Auth(s.handleV6TelegramChannelsPreview))
	s.mux.HandleFunc("POST /api/v1/telegram/channels", s.withV6Auth(s.handleV6TelegramChannelsCreate))
	s.mux.HandleFunc("GET /api/v1/telegram/channels", s.withV6Auth(s.handleV6TelegramChannelsList))
	s.mux.HandleFunc("PATCH /api/v1/telegram/channels/{channel_id}", s.withV6Auth(s.handleV6TelegramChannelPatch))
	s.mux.HandleFunc("DELETE /api/v1/telegram/channels/{channel_id}", s.withV6Auth(s.handleV6TelegramChannelDelete))

	s.mux.HandleFunc("POST /api/v1/telegram/sync", s.withV6Auth(s.handleV6TelegramSync))
	s.mux.HandleFunc("POST /api/v1/telegram/index/recent", s.withV6Auth(s.handleV6TelegramIndexRecent))
	s.mux.HandleFunc("GET /api/v1/telegram/index/status", s.withV6Auth(s.handleV6TelegramIndexStatus))
	s.mux.HandleFunc("POST /api/v1/telegram/access-codes/backfill", s.withV6Auth(s.handleV6TelegramAccessCodesBackfill))
	s.mux.HandleFunc("GET /api/v1/telegram/access-codes/status", s.withV6Auth(s.handleV6TelegramAccessCodesStatus))
	s.mux.HandleFunc("POST /api/v1/telegram/access-codes/reconcile", s.withV6Auth(s.handleV6TelegramAccessCodesReconcile))
	s.mux.HandleFunc("GET /api/v1/telegram/access-codes/reconcile/status", s.withV6Auth(s.handleV6TelegramAccessCodesReconcileStatus))
	s.mux.HandleFunc("GET /api/v1/telegram/stats", s.withV6Auth(s.handleV6TelegramStats))
	s.mux.HandleFunc("POST /api/v1/telegram/index/clear", s.withV6Auth(s.handleV6TelegramIndexClear))
}

func (s *Server) buildTelegramAccountState(ctx context.Context) map[string]any {
	userAPIConfigured := s.telegramConfigured()
	st := s.telegramUserClient().State()

	channels := s.loadTelegramChannels(ctx)
	errorCount := 0
	retryingCount := 0
	var earliestRetry string
	for _, ch := range channels {
		if !ch.Enabled {
			continue
		}
		switch ch.AccessState {
		case "error":
			errorCount++
		case "retrying":
			retryingCount++
			if ch.NextRetryAt != "" && (earliestRetry == "" || ch.NextRetryAt < earliestRetry) {
				earliestRetry = ch.NextRetryAt
			}
		}
	}
	health := "ok"
	if errorCount > 0 {
		health = "error"
	} else if retryingCount > 0 {
		health = "retrying"
	}

	out := map[string]any{
		"configured":           userAPIConfigured,
		"loggedIn":             st.LoggedIn,
		"status":               st.Status,
		"channelHealth":        health,
		"channelErrorCount":    errorCount,
		"channelRetryingCount": retryingCount,
		"nextRetryAt":          emptyToNil(earliestRetry),
	}
	if st.QRExpiresAt != "" {
		out["qrExpiresAt"] = st.QRExpiresAt
	}
	if st.User != nil {
		out["user"] = st.User
	}
	if st.Error != "" {
		out["error"] = st.Error
	}
	return out
}

// GET /api/v1/telegram/account
func (s *Server) handleV6TelegramAccount(w http.ResponseWriter, r *http.Request) {
	WriteJSON(w, http.StatusOK, s.buildTelegramAccountState(r.Context()))
}

// POST /api/v1/telegram/auth/qr
func (s *Server) handleV6TelegramAuthQRStart(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：Telegram 扫码登录涉及外部账号凭证，当前实例已禁用",
		})
		return
	}
	if err := s.checkTelegramPair(r.Context()); err != nil {
		if errors.Is(err, settings.ErrConflict) {
			configFailure(w, 409, "登录凭据已修改，请重启后再登录")
		} else {
			configError(w, err)
		}
		return
	}
	cfg := s.effectiveConfig
	proxyURL := cfg.String("httpProxy")
	apiID, valid := parseTelegramAPIID(cfg.String("telegramAPIId"))
	if !valid || strings.TrimSpace(cfg.String("telegramAPIHash")) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{
			"detail": "请先保存有效的 Telegram API ID 和 API Hash",
		})
		return
	}
	_, err := s.telegramUserClient().StartQR(r.Context(), apiID, cfg.String("telegramAPIHash"), proxyURL)
	if err != nil {
		if errors.Is(err, telegram.ErrSessionRead) || errors.Is(err, telegram.ErrSessionSave) {
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": err.Error()})
			return
		}
		if errors.Is(err, telegram.ErrLogoutPending) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
			return
		}
		if errors.Is(err, telegram.ErrNotConfigured) {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "telegram", "已生成 Telegram 扫码登录二维码")
	WriteJSON(w, http.StatusOK, s.buildTelegramAccountState(r.Context()))
}

// GET /api/v1/telegram/auth/qr/status
func (s *Server) handleV6TelegramAuthQRStatus(w http.ResponseWriter, r *http.Request) {
	WriteJSON(w, http.StatusOK, s.buildTelegramAccountState(r.Context()))
}

// GET /api/v1/telegram/auth/qr/image
func (s *Server) handleV6TelegramAuthQRImage(w http.ResponseWriter, _ *http.Request) {
	pngBytes, err := s.telegramUserClient().QRImagePNG()
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "二维码不存在或已过期"})
		return
	}
	w.Header().Set("Content-Type", "image/png")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(pngBytes)
}

// POST /api/v1/telegram/auth/2fa
func (s *Server) handleV6TelegramAuth2FA(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止提交 Telegram 两步验证",
		})
		return
	}
	var req struct {
		Password string `json:"password"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Password == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请输入两步验证密码"})
		return
	}
	if _, err := s.telegramUserClient().Submit2FA(r.Context(), req.Password); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "telegram", "Telegram 两步验证通过，账号已登录")
	WriteJSON(w, http.StatusOK, s.buildTelegramAccountState(r.Context()))
}

// POST /api/v1/telegram/auth/logout
func (s *Server) handleV6TelegramAuthLogout(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止注销 Telegram 账号",
		})
		return
	}
	if err := s.telegramUserClient().Logout(r.Context()); err != nil {
		s.logEvent("warn", "telegram", "Telegram 本地会话未能清理")
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "telegram", "已注销 Telegram 资源账号")
	WriteJSON(w, http.StatusOK, map[string]any{"status": "ok"})
}

// --- Telegram Channels CRUD ---

func (s *Server) loadTelegramChannels(ctx context.Context) []persistedTelegramChannel {
	channels, _ := s.telegramChannels(ctx)
	if channels == nil {
		return []persistedTelegramChannel{}
	}
	return channels
}

func (s *Server) findTelegramChannel(ctx context.Context, idOrChannelID string) (persistedTelegramChannel, bool) {
	key := strings.TrimSpace(idOrChannelID)
	for _, ch := range s.loadTelegramChannels(ctx) {
		if ch.ID == key || ch.ChannelID == key {
			return ch, true
		}
	}
	return persistedTelegramChannel{}, false
}

func (s *Server) saveTelegramChannel(ctx context.Context, ch persistedTelegramChannel) error {
	if s.store == nil || s.store.Core == nil {
		return fmt.Errorf("core store unavailable")
	}
	raw, _ := json.Marshal(ch)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('telegram_channels', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, ch.ID, string(raw), ch.UpdatedAt)
		return err
	})
}

func (s *Server) previewTelegramChannelLines(ctx context.Context, rawText string) []telegram.ResolvedChannel {
	client := s.telegramUserClient()
	existing := s.loadTelegramChannels(ctx)
	existingByCID := make(map[string]bool, len(existing))
	for _, ch := range existing {
		existingByCID[strings.ToLower(ch.ChannelID)] = true
		if ch.Username != "" {
			existingByCID["@"+strings.ToLower(ch.Username)] = true
		}
	}

	out := make([]telegram.ResolvedChannel, 0)
	seen := make(map[string]bool)
	for _, line := range strings.Split(rawText, "\n") {
		entry := strings.TrimSpace(line)
		if entry == "" || seen[entry] {
			continue
		}
		seen[entry] = true
		res := client.ResolveChannel(ctx, entry)
		if res.CanSave && (existingByCID[strings.ToLower(res.ChannelID)] || (res.Username != "" && existingByCID["@"+strings.ToLower(res.Username)])) {
			res.Status = "duplicate"
			res.CanSave = false
			res.Reason = "该频道已在白名单中"
		}
		out = append(out, res)
	}
	return out
}

// GET /api/v1/telegram/channels
func (s *Server) handleV6TelegramChannelsList(w http.ResponseWriter, r *http.Request) {
	channels, err := s.telegramChannels(r.Context())
	if err != nil {
		writeTGError(w, "", errTGStore)
		return
	}
	WriteJSON(w, http.StatusOK, channels)
}

// POST /api/v1/telegram/channels/preview
func (s *Server) handleV6TelegramChannelsPreview(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Raw        string `json:"raw"`
		Category   string `json:"category"`
		TrustScore int    `json:"trustScore"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "频道解析参数无效"})
		return
	}
	WriteJSON(w, http.StatusOK, s.previewTelegramChannelLines(r.Context(), req.Raw))
}

// POST /api/v1/telegram/channels
func (s *Server) handleV6TelegramChannelsCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Raw        string `json:"raw"`
		Category   string `json:"category"`
		TrustScore int    `json:"trustScore"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "频道保存参数无效"})
		return
	}
	trust := req.TrustScore
	if trust <= 0 {
		trust = 50
	}
	if trust > 100 {
		trust = 100
	}
	ss, sessionErr := s.telegramUserClient().SyncSession()
	previews := s.previewTelegramChannelLines(r.Context(), req.Raw)
	now := time.Now().UTC().Format(time.RFC3339)
	saved := make([]persistedTelegramChannel, 0)
	persist := func() error {
		return s.store.Core.Write(context.WithoutCancel(r.Context()), func(ctx context.Context, tx *sql.Tx) error {
			if err := r.Context().Err(); err != nil {
				return err
			}
			for _, p := range previews {
				if !p.CanSave {
					continue
				}
				title := p.Title
				if title == "" {
					title = p.ChannelID
				}
				ch := persistedTelegramChannel{
					ID:          "tgch_" + randomHex(6),
					ChannelID:   p.ChannelID,
					NumericID:   p.NumericID,
					AccessHash:  p.AccessHash,
					Username:    p.Username,
					Title:       title,
					Category:    strings.TrimSpace(req.Category),
					TrustScore:  trust,
					Enabled:     true,
					AccessState: "ok",
					CreatedAt:   now,
					UpdatedAt:   now,
				}
				raw, _ := json.Marshal(ch)
				if _, err := tx.ExecContext(ctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('telegram_channels', ?, ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, ch.ID, string(raw), now); err != nil {
					return err
				}
				if sessionErr == nil {
					if _, err := tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('telegram_channel_owner',?,?,?)`, ch.ID, tgOwner(ss), now); err != nil {
						return err
					}
				}
				saved = append(saved, ch)
			}
			return nil
		})
	}
	var err error
	if sessionErr == nil {
		err = ss.WithCurrent(persist)
	} else {
		err = persist()
	}
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if len(saved) == 0 {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "没有可保存的频道，请先在官方 Telegram 客户端加入"})
		return
	}
	s.logEvent("info", "telegram", fmt.Sprintf("已添加 %d 个 Telegram 资源频道", len(saved)))
	WriteJSON(w, http.StatusOK, saved)
}

// PATCH /api/v1/telegram/channels/{channel_id}
func (s *Server) handleV6TelegramChannelPatch(w http.ResponseWriter, r *http.Request) {
	s.tgEditMu.Lock()
	defer s.tgEditMu.Unlock()
	chID := strings.TrimSpace(r.PathValue("channel_id"))
	ch, ok := s.findTelegramChannel(r.Context(), chID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
		return
	}
	var req struct {
		Category   *string `json:"category"`
		Enabled    *bool   `json:"enabled"`
		TrustScore *int    `json:"trustScore"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "频道更新参数无效"})
		return
	}
	if req.Category != nil {
		ch.Category = strings.TrimSpace(*req.Category)
	}
	if req.Enabled != nil {
		ch.Enabled = *req.Enabled
	}
	if req.TrustScore != nil {
		v := *req.TrustScore
		if v < 0 {
			v = 0
		}
		if v > 100 {
			v = 100
		}
		ch.TrustScore = v
	}
	ch.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	if err := s.saveTelegramChannel(r.Context(), ch); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, ch)
}

// DELETE /api/v1/telegram/channels/{channel_id}
func (s *Server) handleV6TelegramChannelDelete(w http.ResponseWriter, r *http.Request) {
	s.tgEditMu.Lock()
	defer s.tgEditMu.Unlock()
	chID := strings.TrimSpace(r.PathValue("channel_id"))
	ch, ok := s.findTelegramChannel(r.Context(), chID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `DELETE FROM app_config WHERE section IN ('telegram_channels','telegram_channel_owner') AND key = ?`, ch.ID)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "telegram", fmt.Sprintf("已移除 Telegram 频道「%s」", ch.Title))
	WriteJSON(w, http.StatusOK, map[string]any{"status": "ok", "id": ch.ID})
}

// --- Channel Sync, Recent Index, Access-Code Backfill/Reconcile & Clear ---

func tgResourceID(shareURL string) string {
	sum := sha256.Sum256([]byte("tg:" + strings.TrimSpace(shareURL)))
	return "tgres_" + hex.EncodeToString(sum[:8])
}

func firstLineTitle(text string, fallback string) string {
	for _, line := range strings.Split(text, "\n") {
		t := strings.TrimSpace(line)
		if t != "" {
			if len([]rune(t)) > 120 {
				return string([]rune(t)[:120])
			}
			return t
		}
	}
	return fallback
}

func (s *Server) saveTelegramTaskStatus(ctx context.Context, key string, val any) {
	if s.store == nil || s.store.Core == nil {
		return
	}
	raw, _ := json.Marshal(val)
	now := time.Now().UTC().Format(time.RFC3339)
	_ = s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('telegram_tasks', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, key, string(raw), now)
		return err
	})
}

func (s *Server) loadTelegramTaskStatus(ctx context.Context, key string, dst any) bool {
	if s.store == nil || s.store.Core == nil {
		return false
	}
	var raw string
	if s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'telegram_tasks' AND key = ?`, key,
	).Scan(&raw) == nil && raw != "" {
		return json.Unmarshal([]byte(raw), dst) == nil
	}
	return false
}

// POST /api/v1/telegram/sync
func (s *Server) handleV6TelegramSync(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式未登录 Telegram 客户端，已禁止触发实时频道同步",
		})
		return
	}
	var req struct {
		ChannelID string `json:"channelId"`
		Mode      string `json:"mode"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "同步参数无效"})
		return
	}
	mode := strings.TrimSpace(req.Mode)
	if mode == "" {
		mode = "incremental"
	}
	if mode != "incremental" && mode != "backfill" && mode != "recent_full" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "同步模式无效"})
		return
	}
	if !s.lockTG(w) {
		return
	}
	defer s.tgSyncMu.Unlock()
	ss, err := s.telegramUserClient().SyncSession()
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "请先登录 Telegram"})
		return
	}
	ch, ok := s.findTelegramChannel(r.Context(), req.ChannelID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
		return
	}
	result, err := s.runTelegram(r.Context(), ss, ch, mode, "", tgManual)
	if err != nil {
		s.logEvent("WARNING", "telegram", "频道同步未完成")
		writeTGError(w, result.JobID, err)
		return
	}
	s.logEvent("info", "telegram", fmt.Sprintf("频道「%s」同步完成，新增 %d 条", ch.Title, result.Added))
	WriteJSON(w, http.StatusAccepted, result)
}

func writeTGError(w http.ResponseWriter, id string, err error) {
	status := http.StatusInternalServerError
	detail := errTGStore.Error()
	switch {
	case errors.Is(err, errTGWait), errors.Is(err, errTGChanged), errors.Is(err, telegram.ErrNotAuthorized):
		status = http.StatusConflict
		detail = err.Error()
	case errors.Is(err, errTGFetch):
		status = http.StatusBadGateway
		detail = err.Error()
	}
	WriteJSON(w, status, map[string]string{"jobId": id, "state": "failed", "detail": detail})
}

// POST /api/v1/telegram/index/recent
func (s *Server) handleV6TelegramIndexRecent(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式已禁止执行 Telegram 近期索引"})
		return
	}
	if !s.lockTG(w) {
		return
	}
	defer s.tgSyncMu.Unlock()
	ctx := r.Context()
	ss, err := s.telegramUserClient().SyncSession()
	if err != nil {
		writeTGError(w, "", err)
		return
	}
	channels, err := s.telegramChannels(ctx)
	if err != nil {
		writeTGError(w, "", errTGStore)
		return
	}
	id := "tgidx_" + randomHex(8)
	st := telegramRecentIndexStatus{Running: true, State: "running", JobID: &id, Channels: []telegramIndexChannelProgress{}, UpdatedAt: time.Now().UTC().Format(time.RFC3339Nano)}
	raw, _ := json.Marshal(st)
	if err := s.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,payload_json,status,created_at,updated_at) VALUES(?,'unattended','telegram_index_recent',?,'running',?,?)`, id, string(raw), st.UpdatedAt, st.UpdatedAt)
		return err
	}); err != nil {
		writeTGError(w, "", errTGStore)
		return
	}
	jobState, reason := "succeeded", ""
	st.Running = false
	st.State = "completed"
	for _, ch := range channels {
		if !ch.Enabled {
			continue
		}
		result, err := s.runTelegram(ctx, ss, ch, "recent_full", id, tgManual)
		row := telegramIndexChannelProgress{ID: ch.ID, Title: ch.Title, State: "completed", ProcessedCount: result.Processed, ResourceCount: result.Found}
		if err != nil {
			row.State = "failed"
			st.State = "failed"
			jobState, reason = "failed", "部分频道未完成，请检查频道状态"
		}
		st.ProcessedCount += result.Processed
		st.ResourceCount += result.Found
		st.UniqueResourceCount += result.Added
		st.Channels = append(st.Channels, row)
	}
	st.IndexedCount = st.ProcessedCount
	st.UpdatedAt = time.Now().UTC().Format(time.RFC3339Nano)
	raw, _ = json.Marshal(st)
	if err := s.store.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		return finishTGJob(ctx, tx, id, jobState, reason, string(raw))
	}); err != nil {
		writeTGError(w, id, errTGStore)
		return
	}
	if jobState == "failed" {
		s.logEvent("WARNING", "telegram", reason)
		WriteJSON(w, http.StatusBadGateway, map[string]string{"jobId": id, "state": "failed", "detail": reason})
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]string{"jobId": id, "state": st.State})
}

// GET /api/v1/telegram/index/status
func (s *Server) handleV6TelegramIndexStatus(w http.ResponseWriter, r *http.Request) {
	var st telegramRecentIndexStatus
	if s.store != nil && s.store.Runtime != nil {
		var payload, state string
		err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT payload_json,state FROM telegram_recent_status WHERE singleton=1`).Scan(&payload, &state)
		if err == nil {
			if json.Unmarshal([]byte(payload), &st) != nil {
				writeTGError(w, "", errTGStore)
				return
			}
			if state == "failed" || state == "cancelled" {
				st.Running = false
				st.State = state
			}
			WriteJSON(w, http.StatusOK, st)
			return
		}
		if !errors.Is(err, sql.ErrNoRows) {
			writeTGError(w, "", errTGStore)
			return
		}
	}
	if s.loadTelegramTaskStatus(r.Context(), "recent_index", &st) {
		if st.Channels == nil {
			st.Channels = []telegramIndexChannelProgress{}
		}
		WriteJSON(w, http.StatusOK, st)
		return
	}
	WriteJSON(w, http.StatusOK, telegramRecentIndexStatus{
		Running:  false,
		State:    "idle",
		JobID:    nil,
		Channels: []telegramIndexChannelProgress{},
	})
}

var inlineAccessCodeRe = regexp.MustCompile(`(?i)(?:访问码|提取码|密码|pwd|password)[：:=\s]*([a-z0-9]{4})`)

func extractAccessCodeFromURLOrTitle(shareURL, title string) string {
	if u, err := url.Parse(shareURL); err == nil {
		if pwd := strings.TrimSpace(u.Query().Get("password")); len(pwd) == 4 {
			return pwd
		}
		if pwd := strings.TrimSpace(u.Query().Get("pwd")); len(pwd) == 4 {
			return pwd
		}
	}
	if m := inlineAccessCodeRe.FindStringSubmatch(title); len(m) == 2 {
		return m[1]
	}
	return ""
}

// POST /api/v1/telegram/access-codes/backfill
func (s *Server) handleV6TelegramAccessCodesBackfill(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止回填 Telegram 提取码",
		})
		return
	}
	jobID := "tgbf_" + randomHex(8)
	missingOrigins := 0
	recovered := 0
	now := time.Now().UTC().Format(time.RFC3339)

	if s.store != nil && s.store.Runtime != nil {
		type candidate struct {
			id, url, title string
		}
		list := make([]candidate, 0)
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, share_url, title
			FROM discovered_resource
			WHERE provider = 'telegram' AND link_type = 'pan115_share' AND COALESCE(access_code, '') = ''
			LIMIT 2000
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var c candidate
				if rows.Scan(&c.id, &c.url, &c.title) == nil {
					list = append(list, c)
				}
			}
		}
		missingOrigins = len(list)
		for _, c := range list {
			if code := extractAccessCodeFromURLOrTitle(c.url, c.title); code != "" {
				if err := s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
					_, uErr := tx.ExecContext(wctx, `UPDATE discovered_resource SET access_code = ?, updated_at = ? WHERE id = ?`, code, now, c.id)
					return uErr
				}); err == nil {
					recovered++
				}
			}
		}
	}

	st := telegramAccessCodeBackfillStatus{
		State:          "completed",
		JobID:          &jobID,
		MissingOrigins: missingOrigins,
		Recovered:      recovered,
		UpdatedAt:      now,
	}
	s.saveTelegramTaskStatus(r.Context(), "access_codes_backfill", st)
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":          jobID,
		"state":          "completed",
		"missingOrigins": missingOrigins,
		"recovered":      recovered,
	})
}

// GET /api/v1/telegram/access-codes/status
func (s *Server) handleV6TelegramAccessCodesStatus(w http.ResponseWriter, r *http.Request) {
	var st telegramAccessCodeBackfillStatus
	if s.loadTelegramTaskStatus(r.Context(), "access_codes_backfill", &st) {
		WriteJSON(w, http.StatusOK, st)
		return
	}
	WriteJSON(w, http.StatusOK, telegramAccessCodeBackfillStatus{State: "idle"})
}

// POST /api/v1/telegram/access-codes/reconcile
func (s *Server) handleV6TelegramAccessCodesReconcile(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止复核 Telegram 提取码",
		})
		return
	}
	jobID := "tgrc_" + randomHex(8)
	processed := 0
	corrected := 0
	review := 0
	now := time.Now().UTC().Format(time.RFC3339)

	if s.store != nil && s.store.Runtime != nil {
		type rowItem struct {
			id, url, title, code string
		}
		list := make([]rowItem, 0)
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, share_url, title, COALESCE(access_code, '')
			FROM discovered_resource
			WHERE provider = 'telegram' AND link_type = 'pan115_share'
			LIMIT 2000
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var it rowItem
				if rows.Scan(&it.id, &it.url, &it.title, &it.code) == nil {
					list = append(list, it)
				}
			}
		}
		for _, it := range list {
			processed++
			extracted := extractAccessCodeFromURLOrTitle(it.url, it.title)
			if extracted != "" && !strings.EqualFold(extracted, it.code) {
				if it.code == "" {
					if err := s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
						_, uErr := tx.ExecContext(wctx, `UPDATE discovered_resource SET access_code = ?, updated_at = ? WHERE id = ?`, extracted, now, it.id)
						return uErr
					}); err == nil {
						corrected++
					}
				} else {
					review++
				}
			}
		}
	}

	st := telegramAccessCodeReconcileStatus{
		State:        "completed",
		JobID:        &jobID,
		Processed:    processed,
		MessageCount: processed,
		Corrected:    corrected,
		Review:       review,
		UpdatedAt:    now,
	}
	s.saveTelegramTaskStatus(r.Context(), "access_codes_reconcile", st)
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":     jobID,
		"state":     "completed",
		"processed": processed,
		"corrected": corrected,
		"review":    review,
	})
}

// GET /api/v1/telegram/access-codes/reconcile/status
func (s *Server) handleV6TelegramAccessCodesReconcileStatus(w http.ResponseWriter, r *http.Request) {
	var st telegramAccessCodeReconcileStatus
	if s.loadTelegramTaskStatus(r.Context(), "access_codes_reconcile", &st) {
		WriteJSON(w, http.StatusOK, st)
		return
	}
	WriteJSON(w, http.StatusOK, telegramAccessCodeReconcileStatus{State: "idle"})
}

// GET /api/v1/telegram/stats
func (s *Server) handleV6TelegramStats(w http.ResponseWriter, r *http.Request) {
	acct := s.buildTelegramAccountState(r.Context())
	channels := s.loadTelegramChannels(r.Context())
	enabledCount := 0
	totalMsgs := 0
	var lastSyncAt string
	for _, ch := range channels {
		if ch.Enabled {
			enabledCount++
		}
		totalMsgs += ch.MessageCount
		if ch.LastSyncedAt > lastSyncAt {
			lastSyncAt = ch.LastSyncedAt
		}
	}
	resourceCount := 0
	if s.store != nil && s.store.Runtime != nil {
		_ = s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
			`SELECT COUNT(*) FROM discovered_resource WHERE provider = 'telegram'`,
		).Scan(&resourceCount)
	}
	acct["channelCount"] = len(channels)
	acct["enabledChannelCount"] = enabledCount
	acct["messageCount"] = totalMsgs
	acct["resourceCount"] = resourceCount
	acct["lastSyncAt"] = emptyToNil(lastSyncAt)
	WriteJSON(w, http.StatusOK, acct)
}

// POST /api/v1/telegram/index/clear
func (s *Server) handleV6TelegramIndexClear(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止清空 Telegram 索引",
		})
		return
	}
	if !s.lockTG(w) {
		return
	}
	defer s.tgSyncMu.Unlock()
	s.tgEditMu.Lock()
	defer s.tgEditMu.Unlock()
	var req struct {
		ChannelID *string `json:"channelId"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil && !errors.Is(err, io.EOF) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "清理参数无效"})
		return
	}
	channels, err := s.telegramChannels(r.Context())
	if err != nil {
		writeTGError(w, "", errTGStore)
		return
	}
	var target *persistedTelegramChannel
	if req.ChannelID != nil {
		id := strings.TrimSpace(*req.ChannelID)
		for _, ch := range channels {
			if id != "" && (id == ch.ID || id == ch.ChannelID) {
				target = &ch
				break
			}
		}
		if target == nil {
			WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
			return
		}
		channels = []persistedTelegramChannel{*target}
	}
	var cleared int64
	err = s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		query := "DELETE FROM discovered_resource WHERE provider='telegram'"
		var args []any
		if target != nil {
			query += " AND source_name=?"
			name := "tg:" + target.Title
			if target.Username != "" {
				name = "tg:@" + target.Username
			}
			args = append(args, name)
		}
		res, err := tx.ExecContext(ctx, query, args...)
		if err != nil {
			return err
		}
		cleared, err = res.RowsAffected()
		if err != nil {
			return err
		}
		for _, ch := range channels {
			ch.LastMessageID, ch.MessageCount, ch.ResourceCount = 0, 0, 0
			ch.LastSyncedAt = ""
			ch.UpdatedAt = time.Now().UTC().Format(time.RFC3339Nano)
			if err := saveTGCheckpoint(ctx, tx, ch); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		writeTGError(w, "", errTGStore)
		return
	}

	jobID := "tgclr_" + randomHex(8)
	s.logEvent("info", "telegram", fmt.Sprintf("已清空 Telegram 索引（移除 %d 条记录）", cleared))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":   jobID,
		"state":   "completed",
		"cleared": cleared,
	})
}
