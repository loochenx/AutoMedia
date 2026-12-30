package api

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strings"

	"automedia/internal/pipeline"
	"automedia/internal/runtime/orchestrator"
)

func gapRequestKey(raw string) string {
	hash := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(hash[:])
}
func (s *Server) handleV6GapRefreshReceipt(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, 503, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	receipt, err := s.orch.GapReceipt(r.Context(), gapRequestKey(r.PathValue("request_id")), "")
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "补搜回执读取失败"})
		return
	}
	if !receipt.Found {
		WriteJSON(w, 404, map[string]string{"detail": "尚无补搜回执"})
		return
	}
	receipt.RequestID = r.PathValue("request_id")
	WriteJSON(w, 200, receipt)
}

func (s *Server) handleV6SubscriptionGapsRefresh(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil || s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		WriteJSON(w, 503, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	var req struct {
		RequestID string   `json:"requestId"`
		TaskIDs   []string `json:"taskIds"`
		Deep      bool     `json:"deep"`
	}
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 65536))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil || decoder.Decode(&struct{}{}) != io.EOF || len(req.TaskIDs) < 1 || len(req.TaskIDs) > 100 || len(req.RequestID) > 128 {
		WriteJSON(w, 400, map[string]string{"detail": "请指定要补搜的分集（最多 100 集）"})
		return
	}
	ids := []string{}
	seen := map[string]bool{}
	for _, id := range req.TaskIDs {
		id = strings.TrimSpace(id)
		if id == "" || len(id) > 768 {
			WriteJSON(w, 400, map[string]string{"detail": "补搜分集编号无效"})
			return
		}
		if !seen[id] {
			ids = append(ids, id)
			seen[id] = true
		}
	}
	sort.Strings(ids)
	raw, _ := json.Marshal([]any{ids, req.Deep})
	fingerprint := gapRequestKey(string(raw))
	if req.RequestID == "" {
		var b [16]byte
		if _, err := rand.Read(b[:]); err != nil {
			WriteJSON(w, 500, map[string]string{"detail": "无法登记补搜"})
			return
		}
		req.RequestID = hex.EncodeToString(b[:])
	}
	key := gapRequestKey(req.RequestID)
	receipt, err := s.orch.GapReceipt(r.Context(), key, fingerprint)
	if errors.Is(err, orchestrator.ErrGapRequestConflict) {
		WriteJSON(w, 409, map[string]string{"detail": err.Error()})
		return
	}
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "补搜回执读取失败"})
		return
	}
	if receipt.Found {
		receipt.RequestID = req.RequestID
		WriteJSON(w, 202, receipt)
		return
	}
	targets := []orchestrator.GapTarget{}
	targetSet := map[orchestrator.GapTarget]bool{}
	for _, id := range ids {
		target, err := s.resolveGapTarget(r.Context(), id)
		if err != nil {
			WriteJSON(w, 409, map[string]string{"detail": "选中的分集已变化或范围无法确认，请刷新后重试"})
			return
		}
		if !targetSet[target] {
			targets = append(targets, target)
			targetSet[target] = true
		}
	}

	receipt, err = s.orch.EnqueueGapPrewarm(r.Context(), key, fingerprint, targets)
	if errors.Is(err, orchestrator.ErrGapRequestConflict) {
		WriteJSON(w, 409, map[string]string{"detail": err.Error()})
		return
	}
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "补搜登记失败"})
		return
	}
	receipt.RequestID = req.RequestID
	WriteJSON(w, 202, receipt)
}

const gapTargetPrefix = "gap:v1:"

func gapTargetID(subID, epID string) string {
	b, _ := json.Marshal([]string{subID, epID})
	return gapTargetPrefix + base64.RawURLEncoding.EncodeToString(b)
}

// A real order is authoritative only for its own subscription and episode.
// A synthetic episode ID needs exactly one eligible subscription. Never infer
// ownership from the newest order, an adjacent episode or another subscription.
func (s *Server) resolveGapTarget(ctx context.Context, id string) (orchestrator.GapTarget, error) {
	var target orchestrator.GapTarget
	var typ, status, work, failure string
	if strings.HasPrefix(id, gapTargetPrefix) {
		raw, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(id, gapTargetPrefix))
		var ids []string
		if err != nil || json.Unmarshal(raw, &ids) != nil || len(ids) != 2 || ids[0] == "" || ids[1] == "" {
			return target, fmt.Errorf("补搜目标无效")
		}
		target.SubscriptionID, target.EpisodeID = ids[0], ids[1]
	} else {
		err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT canonical_episode_id,trigger_ref_id,work_id,trigger_type,status,failure_code FROM acquisition_order WHERE id=?`, id).Scan(&target.EpisodeID, &target.SubscriptionID, &work, &typ, &status, &failure)
		if errors.Is(err, sql.ErrNoRows) {
			target.EpisodeID = id
		} else if err != nil {
			return target, err
		} else if typ != "subscription" || target.SubscriptionID == "" || status != "waiting_resource" || failure == "unknown_remote" {
			return target, fmt.Errorf("不可补搜的任务状态")
		}
	}

	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT s.id FROM media_episode e JOIN subscription s ON s.work_id=e.work_id AND s.status='active'
 JOIN media_work w ON w.id=e.work_id
 WHERE e.id=? AND (?='' OR s.id=?) AND (?='' OR w.id=?)
 AND (w.media_type='movie' OR (`+pipeline.MatchesScopeSQL+`)) AND `+pipeline.ValidAirDateSQL+` AND e.air_date<=? AND NOT `+pipeline.HistoricalHoldSQL+`
 AND NOT EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status IN ('active','unverified'))
 ORDER BY s.id LIMIT 2`, target.EpisodeID, target.SubscriptionID, target.SubscriptionID, work, work, pipeline.SubscriptionToday())
	if err != nil {
		return target, err
	}
	defer rows.Close()
	var subs []string
	for rows.Next() {
		var sub string
		if err := rows.Scan(&sub); err != nil {
			return target, err
		}
		subs = append(subs, sub)
	}
	if err := rows.Err(); err != nil {
		return target, err
	}
	if len(subs) != 1 {
		return target, fmt.Errorf("无法唯一绑定订阅")
	}
	target.SubscriptionID = subs[0]
	var latestStatus, latestFailure string
	err = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT status,failure_code FROM acquisition_order WHERE canonical_episode_id=? AND trigger_ref_id=? AND trigger_type='subscription' AND status!='cancelled' ORDER BY updated_at DESC,id DESC LIMIT 1`, target.EpisodeID, target.SubscriptionID).Scan(&latestStatus, &latestFailure)
	if err != nil && !errors.Is(err, sql.ErrNoRows) || err == nil && (latestStatus != "waiting_resource" || latestFailure == "unknown_remote") {
		return target, fmt.Errorf("补搜任务状态已变化")
	}

	// Unknown remote intents and current locks must never be treated as a gap
	// which needs a fresh request. This stays fail-closed even in read-only prewarm.
	var blocked bool
	err = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM acquisition_order WHERE canonical_episode_id=? AND
 (active_lock_key IS NOT NULL OR (status='waiting_user' AND failure_code='unknown_remote')))`, target.EpisodeID).Scan(&blocked)
	if err != nil || blocked {
		return target, fmt.Errorf("尚有未解决的获取任务")
	}
	return target, nil
}
