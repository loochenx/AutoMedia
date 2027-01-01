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
	"automedia/internal/runtime/orchestrator"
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

type opScheduleConfig = orchestrator.Schedule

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
		WHERE job_kind IN (%s) AND (job_kind!='subscription_reconcile' OR COALESCE(json_extract(payload_json,'$.source'),'')!='prewarm')
		ORDER BY created_at DESC, rowid DESC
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
		} else if st != "queued" && st != "running" && lastRun == nil {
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
	next, err := orchestrator.NextRun(cron, time.Now())
	if err != nil {
		return nil
	}
	return next.Format(time.RFC3339)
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
	sourcesReady := s.orch != nil && s.orch.SourceAvailable(ctx)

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
	sourceReason := "尚无可用的资源来源"
	if sourcesReady {
		sourceReason = ""
	}

	_, tgErr := s.telegramUserClient().SyncSession()
	tgReason := "需先登录 Telegram"
	if tgErr == nil {
		tgReason = ""
	}
	if shadow {
		tgReason = shadowReason
	}
	accessReason, accessRequires := "请在资源频道中手动处理本地索引", "telegram_channels"
	if shadow {
		accessReason, accessRequires = shadowReason, ""
	}
	items := []map[string]any{
		buildOp("subscription.reconcile", "media", true, true, false, "*/15 * * * *", true, "", "", []string{"subscription_reconcile"}),
		buildOp("resource.refresh", "resources", sourcesReady, true, false, "0 */6 * * *", false, "", sourceReason, []string{"resource_refresh"}),
		buildOp("telegram.index.recent", "resources", !shadow && tgErr == nil, false, false, "", false, "telegram", tgReason, []string{"telegram_index_recent"}),
		buildOp("telegram.accesscode.backfill", "resources", false, false, false, "", false, accessRequires, accessReason, []string{"telegram_access_codes_backfill"}),
		buildOp("telegram.accesscode.reconcile", "resources", false, false, false, "", false, accessRequires, accessReason, []string{"telegram_access_codes_reconcile"}),
		buildOp("temp.organize.preview", "maintenance", true, false, false, "", false, "", "", []string{"temp_organize_preview"}),
		buildOp("temp.organize", "maintenance", false, false, true, "", false, "", "请在人工入库中逐组核对，暂不支持批量移动", nil),
		buildOp("strm.generate.preview", "maintenance", true, false, false, "", false, "", "", []string{"strm_generate_preview"}),
		buildOp("strm.generate.apply", "maintenance", false, false, true, "", false, "", "当前仅支持预演，未开放批量写入 STRM", nil),
		buildOp("metadata.rebuild", "maintenance", false, false, false, "", false, "", "尚未开放批量重建元数据", nil),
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
	var deduplicated bool
	var planned int
	var err error
	switch opID {
	case "subscription.reconcile":
		jobID, _, err = s.orch.EnqueueSweepAllWithSource(ctx, "manual")
		if err == nil && jobID == "" {
			err = fmt.Errorf("没有可安排的活跃订阅")
		}
	case "resource.refresh":
		if !s.orch.SourceAvailable(ctx) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "尚无可用的资源来源"})
			return
		}
		jobID, planned, deduplicated, err = s.orch.EnqueueManualRefreshReceipt(ctx, 5)
		if err == nil && jobID == "" {
			err = fmt.Errorf("没有可安排的活跃订阅")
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
		WriteJSON(w, 409, map[string]string{"detail": "尚未开放批量写入，请使用只读预演检查范围"})
		return
	case "telegram.index.recent":
		s.handleV6TelegramIndexRecent(w, r)
		return
	case "telegram.accesscode.backfill", "telegram.accesscode.reconcile":
		reason := "请在资源频道中手动处理本地索引"
		if s.isShadowMode() {
			reason = "影子只读模式已保护"
		}
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": reason})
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
		"deduplicated": deduplicated,
		"plannedCount": planned,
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
	if opID != "subscription.reconcile" && opID != "resource.refresh" {
		WriteJSON(w, 409, map[string]string{"detail": "该操作不支持定时执行"})
		return
	}
	if _, err := orchestrator.NextRun(req.Cron, time.Now()); err != nil {
		WriteJSON(w, 400, map[string]string{"detail": "执行时间无效"})
		return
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
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, 404, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	v := orchestrator.InventorySchedule{Enabled: req.Enabled}
	if v.Enabled {
		v.Next = orchestrator.NextInventory(time.Now())
	}
	raw, _ := json.Marshal(v)
	now := time.Now().UTC().Format(time.RFC3339)
	if err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('inventory_schedule', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, rootID, string(raw), now)
		return err
	}); err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "定时盘点设置未保存"})
		return
	}
	s.logEvent("INFO", "operations", fmt.Sprintf("媒体目录 %s 定时扫描已更新（enabled=%v）", rootID, req.Enabled))
	WriteJSON(w, http.StatusOK, map[string]any{
		"enabled":         req.Enabled,
		"intervalSeconds": 900,
		"nextScanAt":      s.nextInventoryScan(r.Context(), rootID, req.Enabled),
	})
}

func (s *Server) nextInventoryScan(ctx context.Context, id string, enabled bool) any {
	if !enabled {
		return nil
	}
	var raw, at string
	var v orchestrator.InventorySchedule
	if s.store.Core.ReadDB().QueryRowContext(ctx, "SELECT value_json,updated_at FROM app_config WHERE section='inventory_schedule' AND key=?", id).Scan(&raw, &at) != nil || json.Unmarshal([]byte(raw), &v) != nil || !v.Enabled {
		return nil
	}
	return orchestrator.InventoryDue(v, at, time.Now())
}
