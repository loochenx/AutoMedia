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
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/telegram"
	"automedia/internal/storage/db"
)

type persistedTelegramChannel struct {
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
	store *db.DualStore
}

func (st *coreTelegramSessionStore) LoadSession(ctx context.Context) ([]byte, error) {
	if st.store == nil || st.store.Core == nil {
		return nil, nil
	}
	var b64 string
	err := st.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'telegram_session' AND key = 'mtproto'`,
	).Scan(&b64)
	if err != nil || strings.TrimSpace(b64) == "" {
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
		_, err := tx.ExecContext(wctx, `DELETE FROM app_config WHERE section = 'telegram_session' AND key = 'mtproto'`)
		return err
	})
}

func (s *Server) telegramUserClient() *telegram.UserClient {
	s.clientMu.Lock()
	defer s.clientMu.Unlock()
	if s.tgUserClient == nil {
		s.tgUserClient = telegram.NewUserClient(&coreTelegramSessionStore{store: s.store})
	}
	return s.tgUserClient
}

// TelegramUserClient returns the server's MTProto user client (useful for tests & startup restore).
func (s *Server) TelegramUserClient() *telegram.UserClient {
	return s.telegramUserClient()
}

func (s *Server) maybeRestoreTelegramSession(ctx context.Context) {
	if s.isShadowMode() || s.store == nil || s.store.Core == nil {
		return
	}
	cfg := s.loadPersistedSettings(ctx)
	apiID, err := strconv.Atoi(strings.TrimSpace(cfg.TelegramAPIID))
	if err != nil || apiID <= 0 || strings.TrimSpace(cfg.TelegramAPIHash) == "" {
		return
	}
	s.telegramUserClient().RestoreIfSessionExists(ctx, apiID, cfg.TelegramAPIHash)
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
	cfg := s.loadPersistedSettings(ctx)
	userAPIConfigured := strings.TrimSpace(cfg.TelegramAPIID) != "" && strings.TrimSpace(cfg.TelegramAPIHash) != ""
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
	cfg := s.loadPersistedSettings(r.Context())
	apiID, err := strconv.Atoi(strings.TrimSpace(cfg.TelegramAPIID))
	if err != nil || apiID <= 0 || strings.TrimSpace(cfg.TelegramAPIHash) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{
			"detail": "请先保存有效的 Telegram API ID 和 API Hash",
		})
		return
	}
	_, err = s.telegramUserClient().StartQR(r.Context(), apiID, cfg.TelegramAPIHash)
	if err != nil {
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
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.Password) == "" {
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
	_ = s.telegramUserClient().Logout(r.Context())
	s.logEvent("info", "telegram", "已注销 Telegram 资源账号")
	WriteJSON(w, http.StatusOK, map[string]any{"status": "ok"})
}

// --- Telegram Channels CRUD ---

func (s *Server) loadTelegramChannels(ctx context.Context) []persistedTelegramChannel {
	out := make([]persistedTelegramChannel, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'telegram_channels' ORDER BY updated_at DESC, key ASC`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var ch persistedTelegramChannel
			if json.Unmarshal([]byte(raw), &ch) == nil && ch.ID != "" {
				out = append(out, ch)
			}
		}
	}
	return out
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
	WriteJSON(w, http.StatusOK, s.loadTelegramChannels(r.Context()))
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
	previews := s.previewTelegramChannelLines(r.Context(), req.Raw)
	now := time.Now().UTC().Format(time.RFC3339)
	saved := make([]persistedTelegramChannel, 0)
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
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
			saved = append(saved, ch)
		}
		return nil
	})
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
	chID := strings.TrimSpace(r.PathValue("channel_id"))
	ch, ok := s.findTelegramChannel(r.Context(), chID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `DELETE FROM app_config WHERE section = 'telegram_channels' AND key = ?`, ch.ID)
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

func (s *Server) syncSingleTelegramChannel(ctx context.Context, ch persistedTelegramChannel, mode string) (processed int, found int, uniqueAdded int, err error) {
	limit := 100
	minID := ch.LastMessageID
	if mode == "backfill" || mode == "recent_full" {
		minID = 0
		limit = 200
	}

	msgs, fetchErr := s.telegramUserClient().FetchChannelMessages(ctx, ch.ChannelID, ch.Username, ch.AccessHash, minID, limit)
	now := time.Now().UTC().Format(time.RFC3339)
	if fetchErr != nil {
		ch.AccessState = "retrying"
		ch.LastFailureCode = "channel_inaccessible"
		ch.NextRetryAt = time.Now().UTC().Add(15 * time.Minute).Format(time.RFC3339)
		ch.UpdatedAt = now
		_ = s.saveTelegramChannel(ctx, ch)
		return 0, 0, 0, fetchErr
	}

	maxMsgID := ch.LastMessageID
	sourceName := "tg:" + ch.Title
	if ch.Username != "" {
		sourceName = "tg:@" + ch.Username
	}

	for _, m := range msgs {
		processed++
		if m.ID > maxMsgID {
			maxMsgID = m.ID
		}
		if len(m.Links) == 0 {
			continue
		}
		title := firstLineTitle(m.Text, ch.Title)
		pubAt := m.Date.UTC().Format(time.RFC3339)
		for _, lk := range m.Links {
			found++
			if s.store == nil || s.store.Runtime == nil {
				continue
			}
			resID := tgResourceID(lk.Link)
			var existed int
			_ = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM discovered_resource WHERE id = ?`, resID).Scan(&existed)
			if existed == 0 {
				uniqueAdded++
			}
			_ = s.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
				_, wErr := tx.ExecContext(wctx, `
					INSERT INTO discovered_resource (
						id, work_id, work_title, subscription_id, title, share_url, access_code,
						link_type, provider, source_name, matched, blocked, resolve_reason,
						coverage_label, link_state, published_at, checked_at, created_at, updated_at
					) VALUES (?, '', '', '', ?, ?, ?, ?, 'telegram', ?, 0, 0, '', '', 'unchecked', ?, '', ?, ?)
					ON CONFLICT(id) DO UPDATE SET
						access_code = CASE WHEN excluded.access_code != '' THEN excluded.access_code ELSE discovered_resource.access_code END,
						updated_at = excluded.updated_at
				`, resID, title, lk.Link, lk.AccessCode, lk.LinkType, sourceName, pubAt, now, now)
				return wErr
			})
		}
	}

	ch.LastMessageID = maxMsgID
	ch.LastSyncedAt = now
	ch.MessageCount += processed
	ch.ResourceCount += uniqueAdded
	ch.AccessState = "ok"
	ch.LastFailureCode = ""
	ch.NextRetryAt = ""
	ch.UpdatedAt = now
	_ = s.saveTelegramChannel(ctx, ch)
	return processed, found, uniqueAdded, nil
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
	ch, ok := s.findTelegramChannel(r.Context(), req.ChannelID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
		return
	}

	processed, found, uniqueAdded, syncErr := s.syncSingleTelegramChannel(r.Context(), ch, mode)
	jobID := "tgsync_" + randomHex(8)
	now := time.Now().UTC().Format(time.RFC3339)
	status := "succeeded"
	lastErr := ""
	if syncErr != nil {
		status = "failed"
		lastErr = syncErr.Error()
	}
	if s.store != nil && s.store.Runtime != nil {
		payload, _ := json.Marshal(map[string]any{
			"channelId":   ch.ID,
			"title":       ch.Title,
			"mode":        mode,
			"processed":   processed,
			"found":       found,
			"uniqueAdded": uniqueAdded,
			"summary":     fmt.Sprintf("频道「%s」同步完成（读取 %d 条，发现 %d 个链接，新增 %d 条）", ch.Title, processed, found, uniqueAdded),
		})
		_ = s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, last_error, created_at, updated_at)
				VALUES (?, 'unattended', 'telegram_sync', ?, ?, 50, ?, ?, ?)
			`, jobID, string(payload), status, lastErr, now, now)
			return err
		})
	}
	s.logEvent("info", "telegram", fmt.Sprintf("频道「%s」同步结束（status=%s，读取 %d 条，新增 %d 条）", ch.Title, status, processed, uniqueAdded))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":       jobID,
		"state":       status,
		"processed":   processed,
		"found":       found,
		"uniqueAdded": uniqueAdded,
	})
}

// POST /api/v1/telegram/index/recent
func (s *Server) handleV6TelegramIndexRecent(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例禁止执行 Telegram 近期索引",
		})
		return
	}
	jobID := "tgidx_" + randomHex(8)
	channels := s.loadTelegramChannels(r.Context())
	rows := make([]telegramIndexChannelProgress, 0, len(channels))
	totalProcessed := 0
	totalFound := 0
	totalUnique := 0

	for _, ch := range channels {
		if !ch.Enabled {
			continue
		}
		proc, found, uniq, err := s.syncSingleTelegramChannel(r.Context(), ch, "recent_full")
		st := "completed"
		if err != nil {
			st = "failed"
		}
		totalProcessed += proc
		totalFound += found
		totalUnique += uniq
		rows = append(rows, telegramIndexChannelProgress{
			ID:             ch.ID,
			Title:          ch.Title,
			State:          st,
			ProcessedCount: proc,
			ResourceCount:  found,
		})
	}

	now := time.Now().UTC().Format(time.RFC3339)
	status := telegramRecentIndexStatus{
		Running:             false,
		State:               "completed",
		JobID:               &jobID,
		IndexedCount:        totalProcessed,
		ProcessedCount:      totalProcessed,
		ResourceCount:       totalFound,
		UniqueResourceCount: totalUnique,
		Channels:            rows,
		UpdatedAt:           now,
	}
	s.saveTelegramTaskStatus(r.Context(), "recent_index", status)
	s.logEvent("info", "telegram", fmt.Sprintf("Telegram 近期索引完成（%d 个频道，读取 %d 条，新增 %d 条）", len(rows), totalProcessed, totalUnique))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId": jobID,
		"state": "completed",
	})
}

// GET /api/v1/telegram/index/status
func (s *Server) handleV6TelegramIndexStatus(w http.ResponseWriter, r *http.Request) {
	var st telegramRecentIndexStatus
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
	var req struct {
		ChannelID *string `json:"channelId"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	var targetCh *persistedTelegramChannel
	if req.ChannelID != nil && strings.TrimSpace(*req.ChannelID) != "" {
		ch, ok := s.findTelegramChannel(r.Context(), *req.ChannelID)
		if !ok {
			WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "频道不存在"})
			return
		}
		targetCh = &ch
	}

	var cleared int64
	if s.store != nil && s.store.Runtime != nil {
		_ = s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			var res sql.Result
			var err error
			if targetCh != nil {
				srcTitle := "tg:" + targetCh.Title
				srcUser := "tg:@" + targetCh.Username
				res, err = tx.ExecContext(wctx,
					`DELETE FROM discovered_resource WHERE provider = 'telegram' AND (source_name = ? OR source_name = ?)`,
					srcTitle, srcUser,
				)
			} else {
				res, err = tx.ExecContext(wctx, `DELETE FROM discovered_resource WHERE provider = 'telegram'`)
			}
			if err == nil && res != nil {
				cleared, _ = res.RowsAffected()
			}
			return err
		})
	}

	now := time.Now().UTC().Format(time.RFC3339)
	if targetCh != nil {
		targetCh.LastMessageID = 0
		targetCh.MessageCount = 0
		targetCh.ResourceCount = 0
		targetCh.UpdatedAt = now
		_ = s.saveTelegramChannel(r.Context(), *targetCh)
	} else {
		for _, ch := range s.loadTelegramChannels(r.Context()) {
			ch.LastMessageID = 0
			ch.MessageCount = 0
			ch.ResourceCount = 0
			ch.UpdatedAt = now
			_ = s.saveTelegramChannel(r.Context(), ch)
		}
	}

	jobID := "tgclr_" + randomHex(8)
	s.logEvent("info", "telegram", fmt.Sprintf("已清空 Telegram 索引（移除 %d 条记录）", cleared))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":   jobID,
		"state":   "completed",
		"cleared": cleared,
	})
}
