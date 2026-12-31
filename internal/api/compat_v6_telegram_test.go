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
	"automedia/internal/adapter/telegram"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestV6TelegramAuthChannelsSyncAndMaintenance(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		if path == "/api/v1/settings" && method == http.MethodPatch {
			body = map[string]any{"expectedRevision": srv.effectiveConfig.Revision, "changes": body}
		}
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Account unconfigured initially; POST /auth/qr -> 400
	rec := doReq(http.MethodGet, "/api/v1/telegram/account", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"configured":false`) || !strings.Contains(rec.Body.String(), `"status":"logged_out"`) {
		t.Fatalf("account initial = %d body=%s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/telegram/auth/qr", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on unconfigured auth/qr, got %d body=%s", rec.Code, rec.Body.String())
	}

	// An invalid stored API ID must never hide the credentials editor.
	if rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{"telegramAPIId": "not-an-id"}); rec.Code != http.StatusBadRequest {
		t.Fatalf("invalid app_id silently accepted: %d", rec.Code)
	}
	if rec := doReq(http.MethodGet, "/api/v1/telegram/account", nil); !strings.Contains(rec.Body.String(), `"configured":false`) {
		t.Fatal("invalid credentials locked the login page")
	}
	// Save API ID + Hash via PATCH /api/v1/settings
	if rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{
		"telegramAPIId":   "123456",
		"telegramAPIHash": "0123456789abcdef0123456789abcdef",
	}); rec.Code != http.StatusOK {
		t.Fatalf("patch telegram settings = %d body=%s", rec.Code, rec.Body.String())
	}
	// Restart the server (not just its settings pointer): a Telegram client is
	// bound to the immutable startup credentials, including for durable logout.
	srv = NewServer(lm, sse, coord, "", "7.0.0-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h = srv.Handler()
	rec = doReq(http.MethodGet, "/api/v1/telegram/account", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"configured":true`) {
		t.Fatalf("account configured = %d body=%s", rec.Code, rec.Body.String())
	}

	// 2. QR image 404 when idle, 200 image/png with PNG magic bytes when pending QR is set
	if rec := doReq(http.MethodGet, "/api/v1/telegram/auth/qr/image", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 when no QR, got %d", rec.Code)
	}
	srv.TelegramUserClient().SetPendingQRForTest("tg"+"://"+"login?token=dGVzdHRva2Vu", 2*time.Minute)
	rec = doReq(http.MethodGet, "/api/v1/telegram/auth/qr/image", nil)
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "image/png" || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("qr image headers = %d ct=%s cc=%s", rec.Code, rec.Header().Get("Content-Type"), rec.Header().Get("Cache-Control"))
	}
	pngMagic := []byte{0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A}
	if len(rec.Body.Bytes()) < 8 || !bytes.Equal(rec.Body.Bytes()[:8], pngMagic) {
		t.Fatalf("qr image missing PNG magic header, len=%d", rec.Body.Len())
	}
	rec = doReq(http.MethodGet, "/api/v1/telegram/auth/qr/status", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"pending"`) {
		t.Fatalf("qr status = %d body=%s", rec.Code, rec.Body.String())
	}

	// 2FA rejected when not awaiting 2FA
	if rec := doReq(http.MethodPost, "/api/v1/telegram/auth/2fa", map[string]any{"password": "secret"}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on 2fa when not awaiting_2fa, got %d body=%s", rec.Code, rec.Body.String())
	}

	// Mark authorized for test & verify dashboard/account/logout
	srv.TelegramUserClient().SetAuthorizedForTest(&telegram.AccountUser{
		ID:        90001,
		Username:  "luochen_tg",
		FirstName: "Luo",
		LastName:  "Chen",
	})
	rec = doReq(http.MethodGet, "/api/v1/telegram/account", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"loggedIn":true`) || !strings.Contains(rec.Body.String(), `"luochen_tg"`) {
		t.Fatalf("account logged in = %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/dashboard", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"telegram":{"configured":true,"ready":true}`) {
		t.Fatalf("dashboard telegram connection = %d body=%s", rec.Code, rec.Body.String())
	}

	// 3. Channel preview, create, duplicate rejection, patch, list
	secondChURL := "https" + "://" + "t." + "me/second_ch"
	rec = doReq(http.MethodPost, "/api/v1/telegram/channels/preview", map[string]any{
		"raw": "@demo_share_ch\n" + secondChURL + "\n!!!invalid",
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"demo_share_ch"`) || !strings.Contains(rec.Body.String(), `"invalid"`) {
		t.Fatalf("channel preview = %d body=%s", rec.Code, rec.Body.String())
	}

	rec = doReq(http.MethodPost, "/api/v1/telegram/channels", map[string]any{
		"raw":        "@demo_share_ch",
		"category":   "115资源",
		"trustScore": 85,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("channel create = %d body=%s", rec.Code, rec.Body.String())
	}
	var created []persistedTelegramChannel
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil || len(created) != 1 {
		t.Fatalf("unexpected created channels: %v body=%s", err, rec.Body.String())
	}
	chID := created[0].ID

	// Duplicate save returns 409
	if rec := doReq(http.MethodPost, "/api/v1/telegram/channels", map[string]any{"raw": "@demo_share_ch"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on duplicate channel save, got %d body=%s", rec.Code, rec.Body.String())
	}

	// Patch channel category & trustScore
	rec = doReq(http.MethodPatch, "/api/v1/telegram/channels/"+chID, map[string]any{
		"category":   "精品4K",
		"trustScore": 92,
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"精品4K"`) || !strings.Contains(rec.Body.String(), `"trustScore":92`) {
		t.Fatalf("channel patch = %d body=%s", rec.Code, rec.Body.String())
	}

	// 4. Sync channel via FetchHook -> inserts into discovered_resource
	share115 := "https" + "://" + "115." + "com/s/sw3demo115"
	magLink := "magnet" + ":?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
	srv.TelegramUserClient().FetchHook = func(_ context.Context, channelID, username string, _ int64, minID, limit int) ([]telegram.ChannelMessage, error) {
		return []telegram.ChannelMessage{
			{
				ID:   101,
				Date: time.Now().UTC(),
				Text: "凡人修仙传 4K 访问码: ab12\n" + share115,
				Links: []telegram.ExtractedLink{
					{Link: share115, LinkType: "pan115_share", AccessCode: ""},
				},
			},
			{
				ID:   102,
				Date: time.Now().UTC(),
				Text: "庆余年 1080p 磁力\n" + magLink,
				Links: []telegram.ExtractedLink{
					{Link: magLink, LinkType: "magnet"},
				},
			},
		}, nil
	}

	rec = doReq(http.MethodPost, "/api/v1/telegram/sync", map[string]any{
		"channelId": chID,
		"mode":      "incremental",
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"uniqueAdded":2`) {
		t.Fatalf("telegram sync = %d body=%s", rec.Code, rec.Body.String())
	}

	// 5. Recent index + status
	rec = doReq(http.MethodPost, "/api/v1/telegram/index/recent", nil)
	if rec.Code != http.StatusAccepted {
		t.Fatalf("index recent = %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/telegram/index/status", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"completed"`) || !strings.Contains(rec.Body.String(), `"processedCount":2`) {
		t.Fatalf("index status = %d body=%s", rec.Code, rec.Body.String())
	}

	// 6. Access-code backfill recovers "ab12" from title of message 101
	rec = doReq(http.MethodPost, "/api/v1/telegram/access-codes/backfill", nil)
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"recovered":1`) {
		t.Fatalf("access-codes backfill = %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/telegram/access-codes/status", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"recovered":1`) {
		t.Fatalf("access-codes status = %d body=%s", rec.Code, rec.Body.String())
	}

	// 7. Access-code reconcile + status
	rec = doReq(http.MethodPost, "/api/v1/telegram/access-codes/reconcile", nil)
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"processed":1`) {
		t.Fatalf("access-codes reconcile = %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/telegram/access-codes/reconcile/status", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"processed":1`) {
		t.Fatalf("reconcile status = %d body=%s", rec.Code, rec.Body.String())
	}

	// 8. Stats reflects 1 channel & 2 telegram resources
	rec = doReq(http.MethodGet, "/api/v1/telegram/stats", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"channelCount":1`) || !strings.Contains(rec.Body.String(), `"resourceCount":2`) {
		t.Fatalf("telegram stats = %d body=%s", rec.Code, rec.Body.String())
	}

	// 9. Clear index removes the 2 telegram resources
	rec = doReq(http.MethodPost, "/api/v1/telegram/index/clear", map[string]any{"channelId": chID})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"cleared":2`) {
		t.Fatalf("index clear = %d body=%s", rec.Code, rec.Body.String())
	}

	// 10. Delete channel & logout
	if rec := doReq(http.MethodDelete, "/api/v1/telegram/channels/"+chID, nil); rec.Code != http.StatusOK {
		t.Fatalf("channel delete = %d body=%s", rec.Code, rec.Body.String())
	}
	// Force a durable deletion failure, then retry. No MTProto account is used.
	fixtureSessionStore := &coreTelegramSessionStore{store: ds, effective: srv.effectiveConfig}
	if err := fixtureSessionStore.SaveSession(ctx, []byte("synthetic-session")); err != nil {
		t.Fatal(err)
	}
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `CREATE TRIGGER fixture_clear_error BEFORE DELETE ON app_config WHEN OLD.section='telegram_session' BEGIN SELECT RAISE(ABORT, 'storage fixture'); END`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if rec := doReq(http.MethodPost, "/api/v1/telegram/auth/logout", nil); rec.Code != http.StatusServiceUnavailable || strings.Contains(rec.Body.String(), "storage fixture") {
		t.Fatalf("durable logout failure not reported safely: %d %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/telegram/account", nil); !strings.Contains(rec.Body.String(), `"status":"logout_failed"`) || !strings.Contains(rec.Body.String(), `"loggedIn":false`) {
		t.Fatal("failed logout not visible")
	}
	if rec := doReq(http.MethodPost, "/api/v1/telegram/auth/qr", nil); rec.Code != http.StatusConflict {
		t.Fatal("failed logout permitted login")
	}
	if data, err := fixtureSessionStore.LoadSession(ctx); err != nil || string(data) != "synthetic-session" {
		t.Fatal("failed clear did not retain row")
	}
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `DROP TRIGGER fixture_clear_error`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if rec := doReq(http.MethodPost, "/api/v1/telegram/auth/logout", nil); rec.Code != http.StatusOK {
		t.Fatalf("logout = %d body=%s", rec.Code, rec.Body.String())
	}
	if data, err := fixtureSessionStore.LoadSession(ctx); err != nil || len(data) != 0 {
		t.Fatal("successful logout left a persisted session")
	}
	rec = doReq(http.MethodGet, "/api/v1/telegram/account", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"loggedIn":false`) {
		t.Fatalf("account after logout = %d body=%s", rec.Code, rec.Body.String())
	}
}
