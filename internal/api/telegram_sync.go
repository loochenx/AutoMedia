package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"sort"
	"time"

	"automedia/internal/adapter/telegram"
	"automedia/internal/runtime/jobcenter"

	"github.com/gotd/td/tgerr"
)

const recoveryAccountEnv = "AUTOMEDIA_TELEGRAM_ORPHAN_RECOVERY_ACCOUNT_SHA256"

var (
	errTGFetch   = errors.New("频道读取失败，请稍后重试")
	errTGWait    = errors.New("Telegram 正在等待重试")
	errTGChanged = errors.New("频道或登录账号已变更，请重新检查")
	errTGStore   = errors.New("Telegram 同步结果保存失败")
)

func tgOwner(ss telegram.SyncSession) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(fmt.Sprint(ss.UserID))))
}

// The v7 whitelist used to include counters. Read those as the initial
// checkpoint only until the first runtime transaction for this channel.
func (s *Server) telegramChannels(ctx context.Context) ([]persistedTelegramChannel, error) {
	return s.readTGChannels(ctx, "")
}

func (s *Server) readTGChannels(ctx context.Context, key string) ([]persistedTelegramChannel, error) {
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		return nil, errTGStore
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT c.value_json,COALESCE(a.value_json,'') FROM app_config c
 LEFT JOIN app_config a ON a.section='telegram_channel_owner' AND a.key=c.key
 WHERE c.section='telegram_channels' AND (?='' OR c.key=?) ORDER BY c.updated_at DESC,c.key ASC`, key, key)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	channels := []persistedTelegramChannel{}
	for rows.Next() {
		var raw string
		var ch persistedTelegramChannel
		if err = rows.Scan(&raw, &ch.owner); err != nil {
			return nil, err
		}
		if json.Unmarshal([]byte(raw), &ch) != nil || ch.ID == "" {
			return nil, errTGStore
		}
		err = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT owner,scoped,last_id,last_sync,messages,resources,access_state,failure_code,retry_at,updated_at FROM telegram_checkpoint WHERE channel_key=?`, ch.ID).Scan(
			&ch.owner, &ch.scoped, &ch.LastMessageID, &ch.LastSyncedAt, &ch.MessageCount, &ch.ResourceCount, &ch.AccessState, &ch.LastFailureCode, &ch.NextRetryAt, &ch.UpdatedAt)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		channels = append(channels, ch)
	}
	return channels, rows.Err()
}

func saveTGCheckpoint(ctx context.Context, tx *sql.Tx, ch persistedTelegramChannel) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO telegram_checkpoint(channel_key,owner,scoped,last_id,last_sync,messages,resources,access_state,failure_code,retry_at,updated_at)
 VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(channel_key) DO UPDATE SET
 owner=excluded.owner,scoped=excluded.scoped,last_id=excluded.last_id,last_sync=excluded.last_sync,messages=excluded.messages,
 resources=excluded.resources,access_state=excluded.access_state,failure_code=excluded.failure_code,
 retry_at=excluded.retry_at,updated_at=excluded.updated_at`, ch.ID, ch.owner, ch.scoped, ch.LastMessageID, ch.LastSyncedAt, ch.MessageCount, ch.ResourceCount, ch.AccessState, ch.LastFailureCode, ch.NextRetryAt, ch.UpdatedAt)
	return err
}

func tgRetryReady(ch persistedTelegramChannel, now time.Time) bool {
	if ch.NextRetryAt == "" {
		return true
	}
	retry, err := time.Parse(time.RFC3339, ch.NextRetryAt)
	return err == nil && !now.Before(retry)
}

type tgTrigger int

const (
	tgManual tgTrigger = iota
	tgScheduled
	tgRecovery
)

type tgDue struct {
	ch       persistedTelegramChannel
	recovery bool
}

func (s *Server) dueTelegram(ctx context.Context, ss telegram.SyncSession, now time.Time) ([]tgDue, error) {
	owner := tgOwner(ss)
	var flood, recoverAfter int64
	err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT flood_until,recovery_after FROM telegram_throttle WHERE owner=?`, owner).Scan(&flood, &recoverAfter)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	if flood > now.Unix() {
		return nil, nil
	}
	channels, err := s.telegramChannels(ctx)
	if err != nil {
		return nil, err
	}
	// Fair rotation when the whitelist exceeds the ten-channel sweep budget.
	sort.SliceStable(channels, func(i, j int) bool { return channels[i].UpdatedAt < channels[j].UpdatedAt })
	var due []tgDue
	for _, ch := range channels {
		if !ch.Enabled || ch.AccessState == "error" || !tgRetryReady(ch, now) || (ch.owner != "" && ch.owner != owner) {
			continue
		}
		last, err := time.Parse(time.RFC3339, ch.LastSyncedAt)
		if ch.LastSyncedAt != "" && err != nil {
			continue
		}
		if ch.NextRetryAt == "" && now.Sub(last) < time.Hour {
			continue
		}
		if (ch.scoped || ch.owner == "") && owner != os.Getenv(recoveryAccountEnv) {
			continue
		}
		recovery := ch.owner == "" || (ch.scoped && last.IsZero()) || (!last.IsZero() && now.Sub(last) >= 2*time.Hour)
		if recovery {
			if recoverAfter > now.Unix() {
				continue
			}
			recoverAfter = now.Add(15 * time.Minute).Unix()
		}
		due = append(due, tgDue{ch, recovery})
		if len(due) == 10 {
			break
		}
	}
	return due, nil
}

// The scheduler only checks eligibility. The worker repeats selection under
// the same admission lock as manual sync, recent indexing and index clearing.
func (s *Server) planTelegramSync(ctx context.Context) (*jobcenter.Job, error) {
	if s.isShadowMode() || s.store == nil {
		return nil, nil
	}
	ss, err := s.telegramUserClient().SyncSession()
	if err != nil {
		return nil, nil
	}
	due, err := s.dueTelegram(ctx, ss, time.Now())
	if err != nil || len(due) == 0 {
		return nil, err
	}
	planned := make(map[string]tgDue, len(due))
	for _, d := range due {
		planned[d.ch.ID] = d
	}
	return &jobcenter.Job{ID: "tgsweep_" + randomHex(8), Lane: jobcenter.LaneUnattended, Kind: "telegram_sync", Run: func(ctx context.Context) error {
		if s.isShadowMode() || !s.tgSyncMu.TryLock() {
			return nil
		}
		defer s.tgSyncMu.Unlock()
		if err := ss.WithCurrent(func() error { return ctx.Err() }); err != nil {
			return err
		}
		due, err := s.dueTelegram(ctx, ss, time.Now())
		if err != nil {
			return err
		}
		for _, d := range due {
			if planned[d.ch.ID] != d {
				continue
			}
			trigger := tgScheduled
			if d.recovery {
				trigger = tgRecovery
			}
			_, err := s.runTelegram(ctx, ss, d.ch, "incremental", "", trigger)
			if err != nil {
				s.logEvent("WARNING", "telegram", "自动同步未完成，请检查频道状态")
				if !errors.Is(err, errTGFetch) {
					return err
				}
			}
		}
		return nil
	}}, nil
}

type tgResult struct {
	source    string
	JobID     string `json:"jobId"`
	State     string `json:"state"`
	Processed int    `json:"processed"`
	Found     int    `json:"found"`
	Added     int    `json:"uniqueAdded"`
}

func tgPayload(ch persistedTelegramChannel, mode, parent string, r tgResult, summary string) string {
	payload, _ := json.Marshal(map[string]any{"source": r.source, "channelId": ch.ID, "title": ch.Title, "mode": mode, "parentJobId": parent, "processed": r.Processed, "found": r.Found, "uniqueAdded": r.Added, "summary": summary})
	return string(payload)
}

func tgThrottle(ctx context.Context, tx *sql.Tx, owner string, flood, recovery int64) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO telegram_throttle(owner,flood_until,recovery_after) VALUES(?,?,?)
 ON CONFLICT(owner) DO UPDATE SET flood_until=max(flood_until,excluded.flood_until),recovery_after=max(recovery_after,excluded.recovery_after)`, owner, flood, recovery)
	return err
}

func (s *Server) admitTelegram(ctx context.Context, ch persistedTelegramChannel, mode, parent string, r tgResult, recovery bool) error {
	now := time.Now().UTC()
	if !tgRetryReady(ch, now) {
		return errTGWait
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return s.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		var flood, after int64
		err := tx.QueryRowContext(ctx, `SELECT flood_until,recovery_after FROM telegram_throttle WHERE owner=?`, ch.owner).Scan(&flood, &after)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		if flood > now.Unix() || (recovery && after > now.Unix()) {
			return errTGWait
		}
		var busy int
		if err := tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM job_run WHERE job_kind='telegram_sync' AND status IN ('queued','running'))`).Scan(&busy); err != nil {
			return err
		}
		if busy != 0 {
			return errTGWait
		}
		if ch.scoped && ch.owner != os.Getenv(recoveryAccountEnv) {
			return errTGChanged
		}
		if recovery {
			if err := tgThrottle(ctx, tx, ch.owner, 0, now.Add(15*time.Minute).Unix()); err != nil {
				return err
			}
		}
		stamp := now.Format(time.RFC3339Nano)
		_, err = tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,created_at,updated_at) VALUES(?,'unattended','telegram_sync',?,?,'running',?,?)`, r.JobID, ch.ID, tgPayload(ch, mode, parent, r, "正在读取频道"), stamp, stamp)
		return err
	})
}

func finishTGJob(ctx context.Context, tx *sql.Tx, id, state, reason, payload string) error {
	res, err := tx.ExecContext(ctx, `UPDATE job_run SET status=?,last_error=?,payload_json=?,updated_at=? WHERE id=? AND status='running'`, state, reason, payload, time.Now().UTC().Format(time.RFC3339Nano), id)
	if err != nil {
		return err
	}
	if n, err := res.RowsAffected(); err != nil || n != 1 {
		return errTGChanged
	}
	return nil
}

// Re-read whitelist membership after the network wait. The account read lock
// covers the commit, never the RPC. A removed channel cannot be resurrected.
func (s *Server) runTelegram(ctx context.Context, ss telegram.SyncSession, ch persistedTelegramChannel, mode, parent string, trigger tgTrigger) (tgResult, error) {
	recovery := trigger == tgRecovery
	result := tgResult{JobID: "tgsync_" + randomHex(8), State: "failed", source: "manual"}
	if trigger != tgManual {
		result.source = "scheduled"
	}
	owner := tgOwner(ss)
	if s.isShadowMode() || !ch.Enabled || (ch.owner != "" && ch.owner != owner) {
		return tgResult{}, errTGChanged
	}
	before := ch
	ch.scoped = trigger != tgManual && (before.scoped || before.owner == "")
	ch.owner = owner
	err := ss.WithCurrent(func() error {
		current, err := s.readTGChannels(ctx, ch.ID)
		if err != nil {
			return err
		}
		if len(current) != 1 || current[0] != before {
			return errTGChanged
		}
		return s.admitTelegram(ctx, ch, mode, parent, result, recovery)
	})
	if err != nil {
		return tgResult{}, err
	}
	minID, limit := ch.LastMessageID, 100
	if mode != "incremental" {
		minID, limit = 0, 200
	}
	msgs, fetchErr := ss.FetchChannelMessages(ctx, ch.ChannelID, ch.Username, ch.AccessHash, minID, limit)
	s.tgEditMu.Lock()
	defer s.tgEditMu.Unlock()
	err = ss.WithCurrent(func() error {
		current, err := s.readTGChannels(ctx, ch.ID)
		if err != nil {
			return err
		}
		if len(current) != 1 || current[0] != before || (ch.scoped && os.Getenv(recoveryAccountEnv) != owner) {
			return errTGChanged
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		// Wait for commit even if the HTTP peer leaves. Do not release the session
		// lock or publish counters while the single writer still owns the transaction.
		request := ctx
		return s.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
			if request.Err() != nil {
				return request.Err()
			}
			now := time.Now().UTC()
			ch.UpdatedAt = now.Format(time.RFC3339Nano)
			var flood, after int64
			if recovery {
				after = now.Add(15 * time.Minute).Unix()
			}
			reason := ""
			// A bulk history read or a failed manual refresh does not grant future unattended access.
			if trigger == tgManual && (fetchErr != nil || mode != "incremental") {
				ch.scoped = before.scoped || before.owner == ""
			}
			if fetchErr != nil {
				wait := 15 * time.Minute
				ch.AccessState = "retrying"
				ch.LastFailureCode = "channel_inaccessible"
				if tgerr.Is(fetchErr, "AUTH_KEY_UNREGISTERED", "SESSION_REVOKED", "USER_DEACTIVATED") {
					ch.LastFailureCode = "auth_required"
					ch.AccessState = "error"
					flood = now.Add(wait).Unix() + 1
				} else if d, ok := tgerr.AsFloodWait(fetchErr); ok {
					wait = max(wait, d)
					flood = now.Add(wait).Unix() + 1
					ch.LastFailureCode = "flood_wait"
				}
				ch.NextRetryAt = now.Add(wait).Format(time.RFC3339Nano)
				reason = errTGFetch.Error()
			} else {
				if err := writeTGResources(ctx, tx, &ch, msgs, mode, &result); err != nil {
					return err
				}
				result.State = "succeeded"
			}
			if flood != 0 || after != 0 {
				if err := tgThrottle(ctx, tx, owner, flood, after); err != nil {
					return err
				}
			}
			if request.Err() != nil {
				return request.Err()
			}
			if err := saveTGCheckpoint(ctx, tx, ch); err != nil {
				return err
			}
			summary := reason
			if summary == "" {
				summary = fmt.Sprintf("频道「%s」同步完成（读取 %d 条，发现 %d 个链接，新增 %d 条）", ch.Title, result.Processed, result.Found, result.Added)
			}
			return finishTGJob(ctx, tx, result.JobID, result.State, reason, tgPayload(ch, mode, parent, result, summary))
		})
	})
	if err != nil {
		// The transaction rolled back. No speculative counts belong in the receipt.
		failed := tgResult{JobID: result.JobID, State: "failed", source: result.source}
		reason := errTGStore
		if errors.Is(err, telegram.ErrNotAuthorized) || errors.Is(err, errTGChanged) {
			reason = errTGChanged
		}
		if err := s.store.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
			return finishTGJob(ctx, tx, failed.JobID, "failed", reason.Error(), tgPayload(before, mode, parent, failed, reason.Error()))
		}); err != nil {
			return failed, errTGStore
		}
		return failed, reason
	}
	if fetchErr != nil {
		return result, errTGFetch
	}
	return result, nil
}

func writeTGResources(ctx context.Context, tx *sql.Tx, ch *persistedTelegramChannel, msgs []telegram.ChannelMessage, mode string, r *tgResult) error {
	source := "tg:" + ch.Title
	if ch.Username != "" {
		source = "tg:@" + ch.Username
	}
	maxID := ch.LastMessageID
	for _, m := range msgs {
		if m.ID <= 0 || (mode == "incremental" && m.ID <= ch.LastMessageID) {
			continue
		}
		r.Processed++
		maxID = max(maxID, m.ID)
		for _, link := range m.Links {
			r.Found++
			id := tgResourceID(link.Link)
			res, err := tx.ExecContext(ctx, `INSERT INTO discovered_resource(id,title,share_url,access_code,link_type,provider,source_name,published_at,created_at,updated_at)
 VALUES(?,?,?,?,?,'telegram',?,?,?,?) ON CONFLICT(id) DO NOTHING`, id, firstLineTitle(m.Text, ch.Title), link.Link, link.AccessCode, link.LinkType, source, m.Date.UTC().Format(time.RFC3339), ch.UpdatedAt, ch.UpdatedAt)
			if err != nil {
				return err
			}
			n, err := res.RowsAffected()
			if err != nil {
				return err
			}
			if n == 1 {
				r.Added++
			} else if _, err := tx.ExecContext(ctx, `UPDATE discovered_resource SET access_code=COALESCE(NULLIF(?,''),access_code),updated_at=? WHERE id=?`, link.AccessCode, ch.UpdatedAt, id); err != nil {
				return err
			}
			if ch.owner != "" {
				title := firstLineTitle(m.Text, ch.Title)
				// Do not bind a globally deduplicated row to a new channel
				// merely because it has the same URL; its title and code need
				// to agree with the actual message just observed.
				if _, err := tx.ExecContext(ctx, `
 INSERT INTO telegram_resource_origin(resource_id,channel_key,owner,channel_identity,evidence_digest)
 SELECT id,?,?,?,? FROM discovered_resource WHERE id=? AND provider='telegram' AND title=? AND share_url=? AND access_code=? AND link_type=?
 ON CONFLICT(resource_id,channel_key,owner) DO UPDATE SET channel_identity=excluded.channel_identity,evidence_digest=excluded.evidence_digest`,
					ch.ID, ch.owner, tgChannelIdentity(*ch), tgEvidenceDigest(title, link.Link, link.AccessCode, link.LinkType), id, title, link.Link, link.AccessCode, link.LinkType); err != nil {
					return err
				}
			}
		}
	}
	// A newest-first history preview must not jump over an existing backlog.
	if mode == "incremental" || ch.LastMessageID == 0 {
		ch.LastMessageID = maxID
		ch.LastSyncedAt = ch.UpdatedAt
	}
	ch.MessageCount += r.Processed
	ch.ResourceCount += r.Added
	ch.AccessState = "ok"
	ch.NextRetryAt = ""
	ch.LastFailureCode = ""
	return nil
}

func (s *Server) lockTG(w http.ResponseWriter) bool {
	if s.tgSyncMu.TryLock() {
		return true
	}
	WriteJSON(w, http.StatusConflict, map[string]string{"detail": "频道同步或清理正在进行，请稍后重试"})
	return false
}
