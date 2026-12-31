package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/orchestrator"
)

type gapTarget struct {
	ID      string `json:"taskId"`
	Season  int    `json:"season"`
	Episode int    `json:"episode"`
}

func (s *Server) manualGaps(ctx context.Context, sub string) ([]gapTarget, error) {
	gaps := []gapTarget{}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT e.id,e.season_number,e.episode_number
 FROM subscription s JOIN media_work w ON w.id=s.work_id JOIN media_episode e ON e.work_id=w.id
 WHERE s.id=? AND s.status='active' AND (w.media_type='movie' OR (`+pipeline.MatchesScopeSQL+`))
 AND `+pipeline.ValidAirDateSQL+` AND e.air_date<=? AND NOT `+pipeline.HistoricalHoldSQL+`
 AND NOT EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=w.id AND a.episode_id=e.id AND a.status IN ('active','unverified'))
 ORDER BY e.season_number,e.episode_number`, sub, pipeline.SubscriptionToday())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	locked, err := s.store.Runtime.ReadDB().QueryContext(ctx, `SELECT canonical_episode_id FROM acquisition_order WHERE active_lock_key IS NOT NULL OR (failure_code='unknown_remote' AND status='waiting_user')`)
	if err != nil {
		return nil, err
	}
	defer locked.Close()
	skip := map[string]bool{}
	for locked.Next() {
		var id string
		if err := locked.Scan(&id); err != nil {
			return nil, err
		}
		skip[id] = true
	}
	if err := locked.Err(); err != nil {
		return nil, err
	}
	for rows.Next() {
		var g gapTarget
		if err := rows.Scan(&g.ID, &g.Season, &g.Episode); err != nil {
			return nil, err
		}
		if !skip[g.ID] {
			gaps = append(gaps, g)
		}
	}
	return gaps, rows.Err()
}

type packSnapshot struct {
	Sub           string `json:"subscriptionId"`
	URL           string `json:"url"`
	Work, Binding string
	Files         map[string][]storage.RemoteFile
}

func (s *Server) scanJob(ctx context.Context, id, op, sub, link string) (orchestrator.ManualJob, error) {
	var job orchestrator.ManualJob
	exec, binding := s.orch.ManualProvider()
	if exec == nil {
		return job, errors.New("请先配置并启用 115 账号")
	}
	typ, _, _ := classifyIntakeLink(link)
	if typ != "share" {
		return job, errors.New("请提供有效的 115 分享链接")
	}
	w, _, err := s.orch.ManualWork(ctx, sub)
	if err != nil {
		return job, errors.New("订阅不可用")
	}
	gaps, err := s.manualGaps(ctx, sub)
	if err != nil || len(gaps) == 0 {
		return job, errors.New("当前没有可补的已播分集")
	}
	snap := packSnapshot{Sub: sub, URL: link, Work: w.WorkID, Binding: binding}
	return orchestrator.ManualJob{ID: id, Kind: "pack_scan", Key: op, Input: snap, Run: func(c context.Context) (any, error) {
		files, err := exec.InspectShare(c, link)
		if err != nil {
			return nil, errors.New("无法核实分享中的独立文件，请检查提取码并使用文件直链分享")
		}
		snap.Files = map[string][]storage.RemoteFile{}
		for _, f := range files {
			if ep, ok := pipeline.ManualCoordinate(w, f); ok && f.SizeBytes > 0 {
				snap.Files[ep] = append(snap.Files[ep], f)
			}
		}
		if len(snap.Files) == 0 {
			return nil, errors.New("未找到可核实的文件，请使用包含片名和明确集号的独立文件分享")
		}
		return snap, nil
	}}, nil
}

func (s *Server) loadScan(ctx context.Context, sub, id string) (packSnapshot, string, string, error) {
	var raw, state, msg string
	var snap packSnapshot
	err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT payload_json,status,last_error FROM job_run WHERE id=? AND job_kind='pack_scan'`, id).Scan(&raw, &state, &msg)
	if err != nil || json.Unmarshal([]byte(raw), &snap) != nil || snap.Sub != sub {
		return snap, "", "", sql.ErrNoRows
	}
	return snap, state, msg, nil
}

func (s *Server) handleV6PackScanResume(w http.ResponseWriter, r *http.Request) {
	sub := r.PathValue("id")
	if !s.subscriptionExists(r.Context(), sub) {
		problem(w, 404, "订阅不存在")
		return
	}
	var id string
	var scan any
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT id FROM job_run WHERE job_kind='pack_scan' AND status IN ('queued','running','succeeded') AND json_extract(payload_json,'$.subscriptionId')=? ORDER BY rowid DESC LIMIT 1`, sub).Scan(&id)
	if err == nil {
		snap, state, _, err := s.loadScan(r.Context(), sub, id)
		gaps, _ := s.manualGaps(r.Context(), sub)
		n := 0
		for _, g := range gaps {
			if len(snap.Files[g.ID]) > 0 {
				n++
			}
		}
		if err == nil && (state != "succeeded" || n > 0) {
			scan = map[string]any{"jobId": id, "state": state, "url": snap.URL, "remainingCount": n}
		}
	}
	WriteJSON(w, 200, map[string]any{"scan": scan})
}
func problem(w http.ResponseWriter, status int, msg string) {
	WriteJSON(w, status, map[string]string{"detail": msg})
}

func (s *Server) handleV6PackScanStart(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		problem(w, 409, "影子模式不访问 115")
		return
	}
	var req struct{ URL string }
	if json.NewDecoder(r.Body).Decode(&req) != nil {
		problem(w, 400, "请输入分享链接")
		return
	}
	j, err := s.scanJob(r.Context(), "pack_"+randomHex(12), "", r.PathValue("id"), strings.TrimSpace(req.URL))
	if err != nil {
		problem(w, 422, err.Error())
		return
	}
	if s.orch.EnqueueManual(r.Context(), j) != nil {
		problem(w, 503, "扫描未能排队")
		return
	}
	WriteJSON(w, 202, map[string]string{"jobId": j.ID})
}
func (s *Server) handleV6PackScanStatus(w http.ResponseWriter, r *http.Request) {
	snap, state, msg, err := s.loadScan(r.Context(), r.PathValue("id"), r.PathValue("jobId"))
	if err != nil {
		problem(w, 404, "扫描不存在")
		return
	}
	out := map[string]any{"state": state, "preview": nil}
	if msg != "" {
		out["error"] = map[string]string{"message": msg}
	}
	if state == "succeeded" {
		gaps, err := s.manualGaps(r.Context(), snap.Sub)
		if err != nil {
			problem(w, 503, "无法读取缺集")
			return
		}
		rows := []map[string]any{}
		matches := 0
		for _, g := range gaps {
			opts := []map[string]any{}
			for _, f := range snap.Files[g.ID] {
				opts = append(opts, map[string]any{"fileId": f.RemoteID, "name": f.Name, "path": f.Name, "size": f.SizeBytes})
			}
			row := map[string]any{"taskId": g.ID, "season": g.Season, "episode": g.Episode, "options": opts, "selected": len(opts) == 1, "status": "missing"}
			if len(opts) > 0 {
				row["status"] = "matched"
				row["fileId"] = opts[0]["fileId"]
				row["fileName"] = opts[0]["name"]
				row["size"] = opts[0]["size"]
				matches++
			}
			rows = append(rows, row)
		}
		out["preview"] = map[string]any{"url": snap.URL, "rows": rows, "wantedCount": len(rows), "matchedCount": matches}
	}
	WriteJSON(w, 200, out)
}

func opKey(prefix, op string) string { return fmt.Sprintf("%s_%x", prefix, sha256.Sum256([]byte(op))) }

func (s *Server) handleV6PackCommit(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		problem(w, 409, "影子模式禁止提交转存")
		return
	}
	var req struct {
		URL, ScanID, OperationID string
		Selections               []struct{ TaskID, FileID, FileName string }
	}
	if json.NewDecoder(r.Body).Decode(&req) != nil || len(req.Selections) == 0 || len(req.Selections) > 100 || req.ScanID == "" || strings.TrimSpace(req.OperationID) == "" {
		problem(w, 422, "请先扫描并确认文件")
		return
	}
	ctx := r.Context()
	sub := r.PathValue("id")
	snap, state, _, err := s.loadScan(ctx, sub, req.ScanID)
	exec, binding := s.orch.ManualProvider()
	if err != nil || exec == nil || state != "succeeded" || binding != snap.Binding || snap.URL != req.URL {
		problem(w, 422, "原扫描、订阅或账号已变化，请重新扫描")
		return
	}
	gaps, err := s.manualGaps(ctx, sub)
	if err != nil {
		problem(w, 503, "缺集暂时不可用")
		return
	}
	available := map[string]bool{}
	for _, g := range gaps {
		available[g.ID] = true
	}
	files := map[string]storage.RemoteFile{}
	for _, sel := range req.Selections {
		if !available[sel.TaskID] {
			problem(w, 422, "分集重复、已在处理或已不再缺失")
			return
		}
		delete(available, sel.TaskID)
		for _, f := range snap.Files[sel.TaskID] {
			if sel.FileID == f.RemoteID && sel.FileName == f.Name {
				files[sel.TaskID] = f
			}
		}
	}
	if len(files) != len(req.Selections) {
		problem(w, 422, "所选文件与扫描结果不符")
		return
	}
	id := opKey("packop", req.OperationID)
	tr := "tr_" + randomHex(12)
	m := orchestrator.ManualSelection{TransferID: tr, SubscriptionID: sub, Link: snap.URL, WorkID: snap.Work, Binding: binding, Files: files}
	j := orchestrator.ManualJob{ID: id, Kind: "pack_delivery", Key: req.ScanID, Input: map[string]string{"subscriptionId": sub, "transferId": tr}, Run: func(c context.Context) (any, error) { return s.orch.DeliverSelection(c, m) }}
	if err := s.orch.EnqueueManual(ctx, j); err != nil {
		problem(w, 409, "未重复提交，请核对原操作")
		return
	}
	// Wait only for the durable order links, never for the remote transfer.
	timer := time.NewTimer(8 * time.Second)
	defer timer.Stop()
	tick := time.NewTicker(75 * time.Millisecond)
	defer tick.Stop()
	for {
		if s.packReceipt(ctx, w, sub, id) {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			problem(w, 409, "仍在排队，请核对原操作")
			return
		case <-tick.C:
		}
	}
}

func (s *Server) packReceipt(ctx context.Context, w http.ResponseWriter, sub, id string) bool {
	var tr, state, msg string
	var n int
	err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT json_extract(payload_json,'$.transferId'),status,last_error,(SELECT COUNT(*) FROM order_transfer_link WHERE transfer_id=json_extract(j.payload_json,'$.transferId')) FROM job_run j WHERE id=? AND job_kind='pack_delivery' AND json_extract(payload_json,'$.subscriptionId')=?`, id, sub).Scan(&tr, &state, &msg, &n)
	if err != nil {
		return false
	}
	if n > 0 {
		WriteJSON(w, 200, map[string]any{"transferId": tr, "episodeCount": n, "fileCount": n, "state": state, "error": emptyToNil(msg)})
		return true
	}
	if state == "failed" {
		problem(w, 422, msg)
		return true
	}
	return false
}
func (s *Server) handleV6PackOperationStatus(w http.ResponseWriter, r *http.Request) {
	if !s.packReceipt(r.Context(), w, r.PathValue("id"), opKey("packop", r.PathValue("operationId"))) {
		problem(w, 404, "暂无已登记的转存订单")
	}
}

func (s *Server) messageReceipt(ctx context.Context, key string) map[string]any {
	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `SELECT id,json_extract(payload_json,'$.subscriptionId') FROM job_run WHERE job_kind='pack_scan' AND dedupe_key=? ORDER BY rowid`, key)
	if err != nil {
		return nil
	}
	defer rows.Close()
	jobs := []map[string]string{}
	for rows.Next() {
		var id, sub string
		if rows.Scan(&id, &sub) != nil {
			return nil
		}
		jobs = append(jobs, map[string]string{"jobId": id, "subscriptionId": sub})
	}
	if rows.Err() != nil || len(jobs) == 0 {
		return nil
	}
	return map[string]any{"scanJobs": jobs, "attachedTaskCount": 0, "attachedTasks": []any{}}
}

func (s *Server) handleV6MessageOperationDetail(w http.ResponseWriter, r *http.Request) {
	receipt := s.messageReceipt(r.Context(), opKey("message", r.PathValue("id")))
	if receipt == nil {
		problem(w, 404, "没有找到原消息操作")
		return
	}
	WriteJSON(w, 200, receipt)
}

func (s *Server) handleMessageCommit(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		problem(w, 409, "影子模式不访问 115")
		return
	}
	var req struct {
		Text, OperationID string
		Selections        []struct{ URL, SubscriptionID, Action string }
	}
	if json.NewDecoder(r.Body).Decode(&req) != nil || strings.TrimSpace(req.OperationID) == "" || len(req.Selections) == 0 || len(req.Selections) > 50 {
		problem(w, 422, "请选择待扫描的分享")
		return
	}
	key := opKey("message", req.OperationID)
	jobs := []orchestrator.ManualJob{}
	links := map[string]bool{}
	for _, v := range intakeURLRe.FindAllString(req.Text, 50) {
		links[strings.TrimRight(v, ".,);]\"'")] = true
	}
	for i, p := range req.Selections {
		if p.Action != "scan_share" || !links[p.URL] {
			problem(w, 422, "仅支持扫描消息中的 115 分享")
			return
		}
		j, err := s.scanJob(r.Context(), fmt.Sprintf("%s_%d", key, i), key, p.SubscriptionID, p.URL)
		if err != nil {
			problem(w, 422, err.Error())
			return
		}
		jobs = append(jobs, j)
	}
	if err := s.orch.EnqueueManual(r.Context(), jobs...); err != nil {
		problem(w, 409, "请核对原扫描操作")
		return
	}
	receipt := s.messageReceipt(r.Context(), key)
	if receipt == nil {
		problem(w, 503, "请核对原扫描操作")
		return
	}
	WriteJSON(w, 202, receipt)
}
