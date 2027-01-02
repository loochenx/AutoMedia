package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/telegram"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
	"github.com/gotd/td/tgerr"
)

func tgServer(t *testing.T, dir string, ids ...string) *Server {
	t.Helper()
	ctx := context.Background()
	store, err := db.OpenDualStore(ctx, dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close(ctx) })
	s := NewServer(nil, nil, nil, "", "test")
	s.AttachStore(store)
	s.AttachOrchestrator(orchestrator.New(store, nil, nil, nil, orchestrator.Config{}))
	s.TelegramUserClient().SetAuthorizedForTest(&telegram.AccountUser{ID: 42})
	s.TelegramUserClient().FetchHook = func(_ context.Context, id, _ string, _ int64, minID, limit int) ([]telegram.ChannelMessage, error) {
		return []telegram.ChannelMessage{{ID: minID + 1, Links: []telegram.ExtractedLink{{Link: "testA"}, {Link: "testB"}, {Link: "testA"}}}}, nil
	}
	for _, id := range ids {
		if err := s.saveTelegramChannel(ctx, persistedTelegramChannel{ID: id, ChannelID: id, Title: id, Enabled: true, LastMessageID: 10}); err != nil {
			t.Fatal(err)
		}
	}
	return s
}

func tgExec(t *testing.T, s *Server, q string) {
	t.Helper()
	if err := s.store.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, q)
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func tgCount(t *testing.T, s *Server, q string, want int) {
	t.Helper()
	var n int
	if err := s.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM " + q).Scan(&n); err != nil || n != want {
		t.Fatalf("%s got %d want %d, %v", q, n, want, err)
	}
}

func tgSync(s *Server, id string) *httptest.ResponseRecorder {
	rr := httptest.NewRecorder()
	s.handleV6TelegramSync(rr, httptest.NewRequest("POST", "/", strings.NewReader(fmt.Sprintf(`{"channelId":%q}`, id))))
	return rr
}

func TestTGAtomicPageAndReceipt(t *testing.T) {
	for _, trigger := range []string{
		"BEFORE INSERT ON discovered_resource WHEN NEW.share_url='testB'",
		"BEFORE INSERT ON telegram_checkpoint",
		"BEFORE UPDATE ON job_run WHEN NEW.status='succeeded'",
	} {
		t.Run(trigger, func(t *testing.T) {
			s := tgServer(t, t.TempDir(), "one")
			tgExec(t, s, "CREATE TRIGGER abort_page "+trigger+" BEGIN SELECT RAISE(ABORT,'forced'); END")
			if rec := tgSync(s, "one"); rec.Code != 500 || !strings.Contains(rec.Body.String(), `"state":"failed"`) {
				t.Fatal(rec.Body)
			}
			tgCount(t, s, "discovered_resource", 0)
			tgCount(t, s, "job_run WHERE status='failed' AND json_extract(payload_json,'$.uniqueAdded')=0", 1)
			ch, _ := s.findTelegramChannel(t.Context(), "one")
			if ch.LastMessageID != 10 || ch.MessageCount != 0 {
				t.Fatal(ch)
			}
			tgExec(t, s, "DROP TRIGGER abort_page")
			for i, want := range []string{`"uniqueAdded":2`, `"uniqueAdded":0`} {
				rec := tgSync(s, "one")
				if rec.Code != 202 || !strings.Contains(rec.Body.String(), want) {
					t.Fatal(i, rec.Body)
				}
			}
			ch, _ = s.findTelegramChannel(t.Context(), "one")
			if ch.LastMessageID != 12 || ch.ResourceCount != 2 || ch.MessageCount != 2 {
				t.Fatal(ch)
			}
			tgCount(t, s, "discovered_resource", 2)
			tgCount(t, s, "job_run WHERE status='succeeded'", 2)
		})
	}
}

func TestTGSessionAndChannelFence(t *testing.T) {
	for _, action := range []string{"switch", "relogin", "error", "disable", "delete", "logout"} {
		t.Run(action, func(t *testing.T) {
			s := tgServer(t, t.TempDir(), "one")
			client := s.TelegramUserClient()
			old := client.FetchHook
			client.FetchHook = func(ctx context.Context, id, u string, h int64, minID, limit int) ([]telegram.ChannelMessage, error) {
				if rec := tgSync(s, id); rec.Code != 409 {
					t.Fatalf("overlap %d", rec.Code)
				}
				switch action {
				case "switch", "error":
					client.SetAuthorizedForTest(&telegram.AccountUser{ID: 7})
				case "logout":
					client.Logout(ctx)
				case "relogin":
					client.SetAuthorizedForTest(&telegram.AccountUser{ID: 42})
				case "disable", "delete":
					req := httptest.NewRequest("PATCH", "/", strings.NewReader(`{"enabled":false}`))
					req.SetPathValue("channel_id", id)
					rr := httptest.NewRecorder()
					if action == "disable" {
						s.handleV6TelegramChannelPatch(rr, req)
					} else {
						s.handleV6TelegramChannelDelete(rr, req)
					}
					if rr.Code != 200 {
						t.Fatal(rr.Body)
					}
				}
				if action == "error" {
					return nil, tgerr.New(420, "FLOOD_WAIT_3000")
				}
				return old(ctx, id, u, h, minID, limit)
			}
			if rec := tgSync(s, "one"); rec.Code != 409 {
				t.Fatal(rec.Code, rec.Body)
			}
			tgCount(t, s, "telegram_checkpoint", 0)
			tgCount(t, s, "telegram_throttle", 0)
			tgCount(t, s, "discovered_resource", 0)
			tgCount(t, s, "job_run WHERE status='failed'", 1)
		})
	}
}

func TestTGPartialIndex(t *testing.T) {
	s := tgServer(t, t.TempDir(), "a", "b")
	client := s.TelegramUserClient()
	old := client.FetchHook
	client.FetchHook = func(ctx context.Context, id, u string, h int64, minID, limit int) ([]telegram.ChannelMessage, error) {
		if id == "b" {
			return nil, errors.New("private details")
		}
		if minID != 0 || limit != 200 {
			t.Fatal(minID, limit)
		}
		return old(ctx, id, u, h, minID, limit)
	}
	req := httptest.NewRequest("POST", "/", nil)
	req.SetPathValue("id", "telegram.index.recent")
	rr := httptest.NewRecorder()
	s.handleV6OperationRun(rr, req)
	if rr.Code != 502 || strings.Contains(rr.Body.String(), "private details") {
		t.Fatal(rr.Body)
	}
	rr = httptest.NewRecorder()
	s.handleV6TelegramIndexStatus(rr, req)
	var st telegramRecentIndexStatus
	if err := json.Unmarshal(rr.Body.Bytes(), &st); err != nil || st.State != "failed" || st.Running || len(st.Channels) != 2 || st.Channels[0].State != "completed" || st.Channels[1].State != "failed" || st.UniqueResourceCount != 2 {
		t.Fatal(rr.Body)
	}
	tgCount(t, s, "job_run WHERE job_kind='telegram_index_recent' AND status='failed'", 1)
	tgCount(t, s, "job_run WHERE json_extract(payload_json,'$.parentJobId')=(SELECT id FROM job_run WHERE job_kind='telegram_index_recent')", 2)
	tgExec(t, s, "DELETE FROM job_run WHERE status='failed'")
	rr = httptest.NewRecorder()
	s.handleV6TelegramIndexStatus(rr, req)
	var saved telegramRecentIndexStatus
	if err := json.Unmarshal(rr.Body.Bytes(), &saved); err != nil || saved.JobID == nil || *saved.JobID != *st.JobID || saved.State != "failed" {
		t.Fatal("lost index status", rr.Body)
	}
	if rec := tgSync(s, "b"); rec.Code != 409 {
		t.Fatal("no backoff", rec.Body)
	}
}

func TestTGRecoveryPacingAndRestart(t *testing.T) {
	dir := t.TempDir()
	s := tgServer(t, dir, "one", "two")
	ctx := t.Context()
	t.Setenv(recoveryAccountEnv, "")
	if job, err := s.planTelegramSync(ctx); job != nil || err != nil {
		t.Fatal(job, err)
	}
	ss, _ := s.TelegramUserClient().SyncSession()
	t.Setenv(recoveryAccountEnv, tgOwner(ss))
	job, err := s.planTelegramSync(ctx)
	if job == nil || err != nil {
		t.Fatal(err)
	}
	tgCount(t, s, "job_run", 0)
	t.Setenv(recoveryAccountEnv, "")
	if err := job.Run(ctx); err != nil {
		t.Fatal(err)
	}
	tgCount(t, s, "job_run", 0)
	t.Setenv(recoveryAccountEnv, tgOwner(ss))
	if err := job.Run(ctx); err != nil {
		t.Fatal(err)
	}
	tgCount(t, s, "telegram_checkpoint WHERE last_id=11", 1)
	tgCount(t, s, "job_run WHERE status='succeeded'", 1)
	tgExec(t, s, "DELETE FROM job_run")
	if err := s.store.Close(ctx); err != nil {
		t.Fatal(err)
	}
	s = tgServer(t, dir)
	if job, err := s.planTelegramSync(ctx); job != nil || err != nil {
		t.Fatal("cooldown lost", err)
	}
	ss, _ = s.TelegramUserClient().SyncSession()
	due, err := s.dueTelegram(ctx, ss, time.Now().Add(16*time.Minute))
	if err != nil || len(due) != 1 || !due[0].recovery {
		t.Fatal(due, err)
	}
	due, err = s.dueTelegram(ctx, ss, time.Now().Add(65*time.Minute))
	if err != nil || len(due) != 2 {
		t.Fatal(due, err)
	}
	if due[0].recovery {
		due = due[1:]
	}
	if due[0].recovery || due[0].ch.LastMessageID != 11 {
		t.Fatal(due, err)
	}
	t.Setenv(recoveryAccountEnv, "")
	if revoked, err := s.dueTelegram(ctx, ss, time.Now().Add(65*time.Minute)); err != nil || len(revoked) != 0 {
		t.Fatal("revoked", revoked, err)
	}
	s.TelegramUserClient().SetAuthorizedForTest(&telegram.AccountUser{ID: 8})
	if rec := tgSync(s, due[0].ch.ID); rec.Code != 409 {
		t.Fatal("owner lost", rec.Body)
	}
}

func TestTGFloodAndInterruptedJobs(t *testing.T) {
	dir := t.TempDir()
	s := tgServer(t, dir, "a", "b")
	s.TelegramUserClient().FetchHook = func(context.Context, string, string, int64, int, int) ([]telegram.ChannelMessage, error) {
		return nil, tgerr.New(420, "FLOOD_WAIT_3600")
	}
	if rec := tgSync(s, "a"); rec.Code != 502 {
		t.Fatal(rec.Body)
	}
	tgCount(t, s, "telegram_throttle WHERE flood_until>=unixepoch()+3599", 1)
	tgExec(t, s, `INSERT INTO job_run(id,job_kind,status,created_at,updated_at) VALUES ('old','telegram_sync','running','',''), ('idx','telegram_index_recent','running','','')`)
	if err := s.store.Close(t.Context()); err != nil {
		t.Fatal(err)
	}
	s = tgServer(t, dir)
	if err := s.orch.RecoverInterrupted(t.Context()); err != nil {
		t.Fatal(err)
	}
	tgCount(t, s, "job_run WHERE status='failed'", 3)
	if rec := tgSync(s, "b"); rec.Code != 409 {
		t.Fatal("account cooldown lost", rec.Body)
	}
}

func TestTGIncrementalWindow(t *testing.T) {
	s := tgServer(t, t.TempDir(), "a")
	next := 11
	s.TelegramUserClient().FetchHook = func(_ context.Context, _, _ string, _ int64, minID, limit int) ([]telegram.ChannelMessage, error) {
		if minID != next-1 || limit != 100 {
			t.Fatal(minID, limit)
		}
		var out []telegram.ChannelMessage
		for i := next + limit - 1; i >= next; i-- {
			out = append(out, telegram.ChannelMessage{ID: i})
		}
		next += limit
		return out, nil
	}
	for range 3 {
		if rec := tgSync(s, "a"); rec.Code != 202 {
			t.Fatal(rec.Body)
		}
	}
	ch, _ := s.findTelegramChannel(t.Context(), "a")
	if ch.LastMessageID != 310 || ch.MessageCount != 300 {
		t.Fatal(ch)
	}
}

func TestTGNormalSweepAndAuthorization(t *testing.T) {
	s := tgServer(t, t.TempDir(), "a")
	ctx := t.Context()
	t.Setenv(recoveryAccountEnv, "")
	if rec := tgSync(s, "a"); rec.Code != 202 {
		t.Fatal(rec.Body)
	}
	ss, _ := s.TelegramUserClient().SyncSession()
	if due, err := s.dueTelegram(ctx, ss, time.Now().Add(59*time.Minute)); err != nil || len(due) != 0 {
		t.Fatal(due, err)
	}
	if due, err := s.dueTelegram(ctx, ss, time.Now().Add(61*time.Minute)); err != nil || len(due) != 1 || due[0].recovery {
		t.Fatal(due, err)
	}
	tgExec(t, s, "UPDATE telegram_checkpoint SET last_sync='2020-01-01T00:00:00Z'")
	job, err := s.planTelegramSync(ctx)
	if err != nil || job == nil {
		t.Fatal(err)
	}
	if err := job.Run(ctx); err != nil {
		t.Fatal(err)
	}
	if err := job.Run(ctx); err != nil {
		t.Fatal(err)
	}
	tgCount(t, s, "job_run WHERE status='succeeded'", 2)
	var payload string
	if err := s.store.Runtime.ReadDB().QueryRow("SELECT payload_json FROM job_run ORDER BY rowid DESC LIMIT 1").Scan(&payload); err != nil {
		t.Fatal(err)
	}
	row := formatV6JobRow("a", "unattended", "telegram_sync", "succeeded", payload, "", "", "", false)
	if row["source"] != "scheduled" || row["title"] != "Telegram 频道同步 · a" || row["summary"] == "" {
		t.Fatal(row)
	}
	tgCount(t, s, "telegram_checkpoint WHERE last_id=12", 1)
}

func TestTGRevokeDuringRecovery(t *testing.T) {
	s := tgServer(t, t.TempDir(), "a")
	ctx := t.Context()
	client := s.TelegramUserClient()
	ss, _ := client.SyncSession()
	t.Setenv(recoveryAccountEnv, tgOwner(ss))
	old := client.FetchHook
	client.FetchHook = func(ctx context.Context, id, u string, h int64, minID, limit int) ([]telegram.ChannelMessage, error) {
		t.Setenv(recoveryAccountEnv, "")
		return old(ctx, id, u, h, minID, limit)
	}
	job, err := s.planTelegramSync(ctx)
	if err != nil || job == nil {
		t.Fatal(err)
	}
	if err := job.Run(ctx); !errors.Is(err, errTGChanged) {
		t.Fatal(err)
	}
	tgCount(t, s, "discovered_resource", 0)
	tgCount(t, s, "telegram_checkpoint", 0)
	tgCount(t, s, "job_run WHERE status='failed'", 1)
}
