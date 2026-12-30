package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"automedia/internal/runtime/logbuf"
)

func (s *Server) logEvent(level, category, message string) {
	if s.logs != nil {
		s.logs.Add(level, category, message)
	}
}

func (s *Server) handleV6Logs(w http.ResponseWriter, r *http.Request) {
	if s.logs == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"items":         []any{},
			"oldestEventAt": nil,
			"newestEventAt": nil,
			"nextCursor":    nil,
		})
		return
	}
	limit := 200
	if l, err := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("limit"))); err == nil && l > 0 && l <= 500 {
		limit = l
	}
	page := s.logs.Query(logbuf.QueryOptions{
		Level:    r.URL.Query().Get("level"),
		Category: r.URL.Query().Get("category"),
		Since:    r.URL.Query().Get("since"),
		Until:    r.URL.Query().Get("until"),
		Cursor:   r.URL.Query().Get("cursor"),
		Limit:    limit,
	})
	WriteJSON(w, http.StatusOK, page)
}

type opScheduleConfig struct {
	Enabled bool   `json:"enabled"`
	Cron    string `json:"cron"`
}

func (s *Server) loadOperationSchedules(ctx context.Context) map[string]opScheduleConfig {
	out := make(map[string]opScheduleConfig)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT key, value_json FROM app_config WHERE section = 'operation_schedule'`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var k, raw string
		if rows.Scan(&k, &raw) == nil {
			var cfg opScheduleConfig
			if json.Unmarshal([]byte(raw), &cfg) == nil {
				out[k] = cfg
			}
		}
	}
	return out
}

func (s *Server) loadLatestJobForKinds(ctx context.Context, kinds []string) (active map[string]any, lastRun map[string]any) {
	if s.store == nil || s.store.Runtime == nil || len(kinds) == 0 {
		return nil, nil
	}
	placeholders := make([]string, len(kinds))
	args := make([]any, len(kinds))
	for i, k := range kinds {
		placeholders[i] = "?"
		args[i] = k
	}
	q := fmt.Sprintf(`
		SELECT id, status, COALESCE(payload_json, '{}'), updated_at
		FROM job_run
		WHERE job_kind IN (%s)
		ORDER BY created_at DESC
		LIMIT 10
	`, strings.Join(placeholders, ","))
	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, q, args...)
	if err != nil {
		return nil, nil
	}
	defer rows.Close()
	for rows.Next() {
		var id, st, payloadJSON, updatedAt string
		if rows.Scan(&id, &st, &payloadJSON, &updatedAt) != nil {
			continue
		}
		var payload map[string]any
		_ = json.Unmarshal([]byte(payloadJSON), &payload)
		src := "manual"
		if payload != nil {
			if sv, ok := payload["source"].(string); ok && sv != "" {
				src = sv
			}
		}
		rec := map[string]any{
			"jobId":       id,
			"state":       st,
			"source":      src,
			"completedAt": updatedAt,
		}
		if (st == "queued" || st == "running") && active == nil {
			active = rec
		} else if lastRun == nil {
			lastRun = rec
		}
		if active != nil && lastRun != nil {
			break
		}
	}
	return active, lastRun
}

func nextRunPreview(cron string, enabled bool) any {
	if !enabled {
		return nil
	}
	now := time.Now().UTC()
	switch strings.TrimSpace(cron) {
	case "*/15 * * * *":
		return now.Add(15 * time.Minute).Truncate(time.Minute).Format(time.RFC3339)
	case "0 */6 * * *":
		return now.Add(6 * time.Hour).Truncate(time.Hour).Format(time.RFC3339)
	default:
		return now.Add(24 * time.Hour).Truncate(time.Hour).Format(time.RFC3339)
	}
}

func (s *Server) isShadowMode() bool {
	if s.orch != nil {
		return s.orch.IsShadowMode()
	}
	return true
}

func (s *Server) handleV6OperationsList(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	shadow := s.isShadowMode()
	schedules := s.loadOperationSchedules(ctx)
	pansouReady := s.psClient != nil && s.psClient.BaseURL() != ""

	buildOp := func(
		id, group string,
		available, schedulable, danger bool,
		defaultCron string, defaultEnabled bool,
		requires, unavailableReason string,
		jobKinds []string,
	) map[string]any {
		cron := defaultCron
		enabled := defaultEnabled
		if schedulable {
			if cfg, ok := schedules[id]; ok {
				enabled = cfg.Enabled
				if strings.TrimSpace(cfg.Cron) != "" {
					cron = cfg.Cron
				}
			}
		}
		active, lastRun := s.loadLatestJobForKinds(ctx, jobKinds)
		var reqVal, reasonVal, cronVal, enabledVal any
		if requires != "" {
			reqVal = requires
		}
		if !available && unavailableReason != "" {
			reasonVal = unavailableReason
		}
		if schedulable {
			cronVal = cron
			enabledVal = enabled
		}
		return map[string]any{
			"id":                id,
			"group":             group,
			"available":         available,
			"schedulable":       schedulable,
			"danger":            danger,
			"cron":              cronVal,
			"enabled":           enabledVal,
			"nextRunAt":         nextRunPreview(cron, schedulable && enabled),
			"requires":          reqVal,
			"unavailableReason": reasonVal,
			"active":            active,
			"lastRun":           lastRun,
		}
	}

	shadowReason := "影子只读模式已保护"
	pansouReason := "未配置盘搜地址"
	if pansouReady {
		pansouReason = ""
	}

	_, tgErr := s.telegramUserClient().SyncSession()
	tgReason := "需先登录 Telegram"
	if shadow {
		tgReason = shadowReason
	}
	items := []map[string]any{
		buildOp("subscription.reconcile", "media", true, true, false, "*/15 * * * *", true, "", "", []string{"subscription_reconcile"}),
		buildOp("resource.refresh", "resources", pansouReady, true, false, "0 */6 * * *", false, "", pansouReason, []string{"subscription_reconcile"}),
		buildOp("telegram.index.recent", "resources", !shadow && tgErr == nil, false, false, "", false, "telegram", tgReason, []string{"telegram_index_recent"}),
		buildOp("telegram.accesscode.backfill", "resources", false, false, false, "", false, "telegram", "需先登录 Telegram", nil),
		buildOp("telegram.accesscode.reconcile", "resources", false, false, false, "", false, "telegram", "需先登录 Telegram", nil),
		buildOp("temp.organize.preview", "maintenance", true, false, false, "", false, "", "", []string{"temp_organize_preview"}),
		buildOp("temp.organize", "maintenance", !shadow, true, true, "0 4 * * *", false, "", shadowReason, nil),
		buildOp("strm.generate.preview", "maintenance", true, false, false, "", false, "", "", []string{"strm_generate_preview"}),
		buildOp("strm.generate.apply", "maintenance", !shadow, false, true, "", false, "", shadowReason, nil),
		buildOp("metadata.rebuild", "maintenance", !shadow, false, false, "", false, "", shadowReason, nil),
	}

	WriteJSON(w, http.StatusOK, map[string]any{"items": items})
}

func (s *Server) handleV6OperationRun(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度器未就绪"})
		return
	}
	opID := strings.TrimSpace(r.PathValue("id"))
	ctx := r.Context()

	var jobID string
	var err error
	switch opID {
	case "subscription.reconcile":
		jobID, _, err = s.orch.EnqueueSweepAllWithSource(ctx, "manual")
		if err == nil && jobID == "" {
			jobID, err = s.orch.EnqueueLibraryScan(ctx, "manual")
		}
	case "resource.refresh":
		if s.psClient == nil {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "未配置盘搜地址"})
			return
		}
		jobID, _, err = s.orch.EnqueuePrewarmBatch(ctx, 5, "manual")
		if err == nil && jobID == "" {
			jobID, err = s.orch.EnqueueLibraryScan(ctx, "manual")
		}
	case "temp.organize.preview":
		jobID, err = s.orch.EnqueuePreviewOp(ctx, "temp_organize_preview", "整理 115 临时目录预演完成", "manual")
	case "strm.generate.preview":
		jobID, err = s.orch.EnqueuePreviewOp(ctx, "strm_generate_preview", "全量生成 STRM 预演完成", "manual")
	case "temp.organize", "strm.generate.apply", "strm.rebuild", "metadata.rebuild", "metadata.force":
		if s.isShadowMode() {
			s.logEvent("WARNING", "operations", fmt.Sprintf("拦截只读影子模式下的写入操作：%s", opID))
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式已保护，禁止写入文件或改动 115"})
			return
		}
		jobID, err = s.orch.EnqueuePreviewOp(ctx, strings.ReplaceAll(opID, ".", "_"), opID, "manual")
	case "telegram.index.recent":
		s.handleV6TelegramIndexRecent(w, r)
		return
	case "telegram.accesscode.backfill", "telegram.accesscode.reconcile":
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "需先登录 Telegram"})
		return
	default:
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未知维护计划：" + opID})
		return
	}

	if err != nil {
		s.logEvent("ERROR", "operations", fmt.Sprintf("触发计划 %s 失败：%v", opID, err))
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("INFO", "operations", fmt.Sprintf("已手动触发计划 %s（作业 %s）", opID, jobID))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":        jobID,
		"state":        "queued",
		"deduplicated": false,
	})
}

func (s *Server) handleV6OperationSchedule(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	opID := strings.TrimSpace(r.PathValue("id"))
	var req opScheduleConfig
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "排期参数格式错误"})
		return
	}
	if strings.TrimSpace(req.Cron) == "" {
		req.Cron = "*/15 * * * *"
	}
	raw, _ := json.Marshal(req)
	now := time.Now().UTC().Format(time.RFC3339)
	if err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('operation_schedule', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, opID, string(raw), now)
		return err
	}); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	stateWord := "停用"
	if req.Enabled {
		stateWord = "启用"
	}
	s.logEvent("INFO", "operations", fmt.Sprintf("已%s计划 %s 定时（%s）", stateWord, opID, req.Cron))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":    "ok",
		"nextRunAt": nextRunPreview(req.Cron, req.Enabled),
	})
}

func (s *Server) handleV6AssetRootSchedule(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	rootID := strings.TrimSpace(r.PathValue("id"))
	var req struct {
		Enabled bool `json:"enabled"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "参数无效"})
		return
	}
	raw, _ := json.Marshal(req)
	now := time.Now().UTC().Format(time.RFC3339)
	_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('inventory_schedule', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, rootID, string(raw), now)
		return err
	})
	s.logEvent("INFO", "operations", fmt.Sprintf("媒体目录 %s 定时扫描已更新（enabled=%v）", rootID, req.Enabled))
	WriteJSON(w, http.StatusOK, map[string]any{
		"enabled":         req.Enabled,
		"intervalSeconds": 900,
		"nextScanAt":      nextRunPreview("*/15 * * * *", req.Enabled),
	})
}
