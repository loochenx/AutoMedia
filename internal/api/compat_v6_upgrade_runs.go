package api

import (
	"automedia/internal/resourcehealth"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type persistedUpgradeAcqTicket struct {
	PreviewID  string                     `json:"previewId"`
	RunID      string                     `json:"runId"`
	Kind       string                     `json:"kind"` // "single" | "group"
	ItemID     string                     `json:"itemId,omitempty"`
	GroupID    string                     `json:"groupId,omitempty"`
	ResourceID string                     `json:"resourceId"`
	ShareURL   string                     `json:"shareUrl"`
	AccessCode string                     `json:"accessCode"`
	Name       string                     `json:"name"`
	Size       int64                      `json:"size"`
	Items      []upgradeAcqGroupTicketRow `json:"items,omitempty"`
	ExpiresAt  string                     `json:"expiresAt"`
	Consumed   bool                       `json:"consumed"`
	CreatedAt  string                     `json:"createdAt"`
}

type upgradeAcqGroupTicketRow struct {
	ItemID string `json:"itemId"`
	Name   string `json:"name"`
	Size   int64  `json:"size"`
}

type persistedUpgradeAcqReceipt struct {
	OperationID   string `json:"operationId"`
	RunID         string `json:"runId"`
	ItemID        string `json:"itemId,omitempty"`
	PreviewID     string `json:"previewId"`
	Version       int    `json:"version"`
	AcquisitionID string `json:"acquisitionId"`
	State         string `json:"state"`
	CreatedAt     string `json:"createdAt"`
}

type persistedUpgradeRunOp struct {
	OperationID string `json:"operationId"`
	RunID       string `json:"runId"`
	Verb        string `json:"verb"`
	Version     int    `json:"version"`
	CreatedAt   string `json:"createdAt"`
}

type discoveredCatalogCandidate struct {
	ID         string
	Title      string
	ShareURL   string
	AccessCode string
	LinkType   string
	SourceName string
	LinkState  string
	Matched    int
}

var (
	reHint2160  = regexp.MustCompile(`(?i)(2160p|4k|uhd)`)
	reHint1080  = regexp.MustCompile(`(?i)(1080p|1080i|fhd)`)
	reHint720   = regexp.MustCompile(`(?i)720p`)
	reHint10Bit = regexp.MustCompile(`(?i)(10bit|10-bit|hi10p)`)
	reHintDV    = regexp.MustCompile(`(?i)(\bdv\b|dovi|dolby[ ._-]*vision|杜比视界)`)
	reHintHDR10 = regexp.MustCompile(`(?i)(hdr10\+|hdr10|hdr)`)
	reHintHEVC  = regexp.MustCompile(`(?i)(hevc|h\.?265|x265)`)
	reHintAVC   = regexp.MustCompile(`(?i)(avc|h\.?264|x264)`)
	reHintAV1   = regexp.MustCompile(`(?i)\bav1\b`)
	reHintAtmos = regexp.MustCompile(`(?i)(atmos|truehd|全景声)`)
	reHintDTS   = regexp.MustCompile(`(?i)(dts-hd|dts:x|dts)`)
	reHintDDP   = regexp.MustCompile(`(?i)(ddp|eac3|dd\+)`)
)

func newUUIDv4() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x",
		b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}

func parseSpecHints(title string) map[string]any {
	var res any
	switch {
	case reHint2160.MatchString(title):
		res = 2160
	case reHint1080.MatchString(title):
		res = 1080
	case reHint720.MatchString(title):
		res = 720
	}
	var depth any
	if reHint10Bit.MatchString(title) {
		depth = 10
	}
	var dynamic any
	switch {
	case reHintDV.MatchString(title):
		dynamic = "DV"
	case reHintHDR10.MatchString(title):
		dynamic = "HDR10"
	}
	var codec any
	switch {
	case reHintAV1.MatchString(title):
		codec = "AV1"
	case reHintHEVC.MatchString(title):
		codec = "HEVC"
	case reHintAVC.MatchString(title):
		codec = "AVC"
	}
	var audio any
	switch {
	case reHintAtmos.MatchString(title):
		audio = "Atmos"
	case reHintDTS.MatchString(title):
		audio = "DTS-HD"
	case reHintDDP.MatchString(title):
		audio = "DDP"
	}
	return map[string]any{
		"resolution": res,
		"depth":      depth,
		"dynamic":    dynamic,
		"codec":      codec,
		"audio":      audio,
	}
}

func canonicalGroupID(workID, shareURL string) string {
	norm := strings.ToLower(strings.TrimSpace(shareURL))
	sum := sha256.Sum256([]byte(workID + "|" + norm))
	return hex.EncodeToString(sum[:])
}

func upgradeRunWorkID(run persistedUpgradeRun) string {
	kind, _ := run.Policy["kind"].(string)
	if kind == "" {
		kind = "tv"
	}
	return fmt.Sprintf("%s:%d", kind, run.TMDBID)
}

func (s *Server) loadUpgradeRunByID(ctx context.Context, runID string) (persistedUpgradeRun, bool) {
	if strings.TrimSpace(runID) == "" || s.store == nil || s.store.Runtime == nil {
		return persistedUpgradeRun{}, false
	}
	var raw string
	err := s.store.Runtime.ReadDB().QueryRowContext(ctx,
		`SELECT payload_json FROM job_run WHERE id = ? AND job_kind = 'upgrade_run'`, runID,
	).Scan(&raw)
	if err != nil {
		return persistedUpgradeRun{}, false
	}
	var run persistedUpgradeRun
	if json.Unmarshal([]byte(raw), &run) != nil || run.ID == "" {
		return persistedUpgradeRun{}, false
	}
	return run, true
}

func (s *Server) saveUpgradeRun(ctx context.Context, run persistedUpgradeRun, jobStatus string) error {
	if s.store == nil || s.store.Runtime == nil {
		return fmt.Errorf("runtime store unavailable")
	}
	raw, _ := json.Marshal(run)
	if jobStatus == "" {
		jobStatus = "succeeded"
	}
	return s.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			UPDATE job_run SET payload_json = ?, status = ?, updated_at = ?
			WHERE id = ? AND job_kind = 'upgrade_run'
		`, string(raw), jobStatus, run.UpdatedAt, run.ID)
		return err
	})
}

func findUpgradeRunItem(run *persistedUpgradeRun, itemID string) (int, map[string]any, bool) {
	for idx, it := range run.Items {
		if id, _ := it["id"].(string); id == itemID {
			return idx, it, true
		}
	}
	return -1, nil, false
}

func isUpgradeItemStale(item map[string]any) bool {
	switch v := item["stale"].(type) {
	case float64:
		return v != 0
	case int:
		return v != 0
	case bool:
		return v
	default:
		return false
	}
}

func (s *Server) queryCatalogCandidatesForWork(ctx context.Context, workID string) []discoveredCatalogCandidate {
	out := make([]discoveredCatalogCandidate, 0)
	if s.store == nil || s.store.Runtime == nil || strings.TrimSpace(workID) == "" {
		return out
	}
	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `
		SELECT id, title, share_url, access_code, link_type, source_name, `+resourcehealth.StateExpr+`, matched
		FROM discovered_resource
		WHERE work_id = ? AND blocked = 0 AND `+resourcehealth.StateExpr+` NOT IN ('invalid', 'expired', 'dead')
		ORDER BY matched DESC, updated_at DESC
		LIMIT 50
	`, workID)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var c discoveredCatalogCandidate
		if rows.Scan(&c.ID, &c.Title, &c.ShareURL, &c.AccessCode, &c.LinkType, &c.SourceName, &c.LinkState, &c.Matched) == nil {
			out = append(out, c)
		}
	}
	return out
}

func (s *Server) loadUpgradeAcqTicket(ctx context.Context, runID, previewID string) (persistedUpgradeAcqTicket, bool) {
	if s.store == nil || s.store.Core == nil || runID == "" || previewID == "" {
		return persistedUpgradeAcqTicket{}, false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'upgrade_acq_tickets' AND key = ?`,
		runID+":"+previewID,
	).Scan(&raw)
	if err != nil {
		return persistedUpgradeAcqTicket{}, false
	}
	var t persistedUpgradeAcqTicket
	if json.Unmarshal([]byte(raw), &t) != nil || t.PreviewID == "" {
		return persistedUpgradeAcqTicket{}, false
	}
	return t, true
}

func (s *Server) saveUpgradeAcqTicket(ctx context.Context, ticket persistedUpgradeAcqTicket) error {
	raw, _ := json.Marshal(ticket)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('upgrade_acq_tickets', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, ticket.RunID+":"+ticket.PreviewID, string(raw), time.Now().UTC().Format(time.RFC3339))
		return err
	})
}

func (s *Server) loadUpgradeAcqReceipt(ctx context.Context, runID, operationID string) (persistedUpgradeAcqReceipt, bool) {
	if s.store == nil || s.store.Core == nil || runID == "" || operationID == "" {
		return persistedUpgradeAcqReceipt{}, false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'upgrade_acq_receipts' AND key = ?`,
		runID+":"+operationID,
	).Scan(&raw)
	if err != nil {
		return persistedUpgradeAcqReceipt{}, false
	}
	var rec persistedUpgradeAcqReceipt
	if json.Unmarshal([]byte(raw), &rec) != nil || rec.OperationID == "" {
		return persistedUpgradeAcqReceipt{}, false
	}
	return rec, true
}

func (s *Server) saveUpgradeAcqReceipt(ctx context.Context, rec persistedUpgradeAcqReceipt) error {
	raw, _ := json.Marshal(rec)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('upgrade_acq_receipts', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, rec.RunID+":"+rec.OperationID, string(raw), rec.CreatedAt)
		return err
	})
}

func (s *Server) loadUpgradeRunOp(ctx context.Context, runID, verb, operationID string) (persistedUpgradeRunOp, bool) {
	if s.store == nil || s.store.Core == nil || runID == "" || operationID == "" {
		return persistedUpgradeRunOp{}, false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'upgrade_run_ops' AND key = ?`,
		runID+":"+verb+":"+operationID,
	).Scan(&raw)
	if err != nil {
		return persistedUpgradeRunOp{}, false
	}
	var op persistedUpgradeRunOp
	if json.Unmarshal([]byte(raw), &op) != nil || op.OperationID == "" {
		return persistedUpgradeRunOp{}, false
	}
	return op, true
}

func (s *Server) saveUpgradeRunOp(ctx context.Context, op persistedUpgradeRunOp) error {
	raw, _ := json.Marshal(op)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('upgrade_run_ops', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, op.RunID+":"+op.Verb+":"+op.OperationID, string(raw), op.CreatedAt)
		return err
	})
}

// 1. GET /api/v1/upgrade-runs/{key}/items/{item_id}/catalog-candidates
func (s *Server) handleV6UpgradeItemCatalogCandidates(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	itemID := strings.TrimSpace(r.PathValue("item_id"))
	run, ok := s.loadUpgradeRunByID(r.Context(), runID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	_, item, found := findUpgradeRunItem(&run, itemID)
	if !found {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版处理项不存在"})
		return
	}
	if run.State != "preview" || isUpgradeItemStale(item) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "计划或文件状态已变化，请重新预览"})
		return
	}

	candidates := s.queryCatalogCandidatesForWork(r.Context(), upgradeRunWorkID(run))
	out := make([]map[string]any, 0, len(candidates))
	for _, c := range candidates {
		src := strings.TrimSpace(c.SourceName)
		if src == "" {
			src = "资源库"
		}
		canCheck := s.washAvailable() && c.LinkState != "permanent_invalid" && strings.TrimSpace(c.ShareURL) != "" && c.LinkState != "invalid"
		out = append(out, map[string]any{
			"title":        c.Title,
			"source":       src,
			"specs":        parseSpecHints(c.Title),
			"reason":       "catalog_candidate",
			"resourceId":   c.ID,
			"canCheckFile": canCheck,
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{"items": out})
}

// 2. POST /api/v1/upgrade-runs/{key}/items/{item_id}/acquisition-preview
func (s *Server) handleV6UpgradeItemAcquisitionPreview(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	itemID := strings.TrimSpace(r.PathValue("item_id"))
	var req struct {
		ResourceID string `json:"resourceId"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.ResourceID) == "" || len(req.ResourceID) > 100 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "resourceId 参数无效"})
		return
	}

	run, ok := s.loadUpgradeRunByID(r.Context(), runID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	_, item, found := findUpgradeRunItem(&run, itemID)
	if !found {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版处理项不存在"})
		return
	}
	if run.State != "preview" || isUpgradeItemStale(item) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "计划或文件状态已变化，请重新预览"})
		return
	}
	if s.store == nil || s.store.Runtime == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}

	var title, shareURL, accessCode, linkState string
	var blocked int
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT title, share_url, access_code, `+resourcehealth.StateExpr+`, blocked
		FROM discovered_resource WHERE id = ?
	`, req.ResourceID).Scan(&title, &shareURL, &accessCode, &linkState, &blocked)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "候选资源不存在"})
		return
	}
	if blocked != 0 || linkState == resourcehealth.Dead || linkState == "invalid" || linkState == "expired" || linkState == "dead" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "候选资源已失效或被屏蔽"})
		return
	}

	now := time.Now().UTC()
	ticket := persistedUpgradeAcqTicket{
		PreviewID:  newUUIDv4(),
		RunID:      run.ID,
		Kind:       "single",
		ItemID:     itemID,
		ResourceID: req.ResourceID,
		ShareURL:   shareURL,
		AccessCode: accessCode,
		Name:       title,
		Size:       0,
		ExpiresAt:  now.Add(15 * time.Minute).Format(time.RFC3339),
		CreatedAt:  now.Format(time.RFC3339),
	}
	if err := s.saveUpgradeAcqTicket(r.Context(), ticket); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"previewId": ticket.PreviewID,
		"expiresAt": ticket.ExpiresAt,
		"name":      ticket.Name,
		"size":      ticket.Size,
	})
}

// 3. POST /api/v1/upgrade-runs/{key}/items/{item_id}/acquisition-confirm
func (s *Server) handleV6UpgradeItemAcquisitionConfirm(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	itemID := strings.TrimSpace(r.PathValue("item_id"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
		PreviewID   string `json:"previewId"`
		Confirm     bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || strings.TrimSpace(req.OperationID) == "" || len(req.PreviewID) != 36 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "获取授权参数无效"})
		return
	}

	// Idempotent replay check
	if existing, ok := s.loadUpgradeAcqReceipt(r.Context(), runID, req.OperationID); ok {
		if existing.PreviewID != req.PreviewID || existing.Version != req.Version || existing.ItemID != itemID {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "操作回执参数不匹配"})
			return
		}
		WriteJSON(w, http.StatusAccepted, map[string]any{
			"id":    existing.AcquisitionID,
			"state": "authorized",
		})
		return
	}

	problem(w, 409, "当前仅支持查看候选，未开放洗版获取")
}

// 4. GET /api/v1/upgrade-runs/{key}/acquisition-operations/{operation_id}
func (s *Server) handleV6UpgradeAcquisitionOperationReceipt(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	opID := strings.TrimSpace(r.PathValue("operation_id"))
	previewID := strings.TrimSpace(r.URL.Query().Get("previewId"))
	versionStr := strings.TrimSpace(r.URL.Query().Get("version"))
	itemID := strings.TrimSpace(r.URL.Query().Get("itemId"))

	rec, ok := s.loadUpgradeAcqReceipt(r.Context(), runID, opID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "获取授权回执不存在"})
		return
	}
	if previewID != "" && rec.PreviewID != previewID {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "回执预览凭证不匹配"})
		return
	}
	if versionStr != "" {
		if ver, err := strconv.Atoi(versionStr); err != nil || ver != rec.Version {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "回执版本号不匹配"})
			return
		}
	}
	if itemID != "" && rec.ItemID != itemID {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "回执处理项不匹配"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":    rec.AcquisitionID,
		"state": rec.State,
	})
}

// 5. GET /api/v1/upgrade-runs/{key}/acquisition-groups
func (s *Server) handleV6UpgradeAcquisitionGroups(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	run, ok := s.loadUpgradeRunByID(r.Context(), runID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	if run.State != "preview" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "计划状态已变化，无法查询同分享分组"})
		return
	}

	eligibleCount := 0
	for _, it := range run.Items {
		if !isUpgradeItemStale(it) {
			eligibleCount++
		}
	}
	groups := make([]map[string]any, 0)
	if eligibleCount <= 1 {
		WriteJSON(w, http.StatusOK, groups)
		return
	}

	workID := upgradeRunWorkID(run)
	candidates := s.queryCatalogCandidatesForWork(r.Context(), workID)
	seen := make(map[string]bool)
	for _, c := range candidates {
		if strings.TrimSpace(c.ShareURL) == "" {
			continue
		}
		gid := canonicalGroupID(workID, c.ShareURL)
		if seen[gid] {
			continue
		}
		seen[gid] = true
		groups = append(groups, map[string]any{
			"id":    gid,
			"title": c.Title,
			"count": eligibleCount,
		})
	}
	WriteJSON(w, http.StatusOK, groups)
}

// 6. POST /api/v1/upgrade-runs/{key}/acquisition-group-preview
func (s *Server) handleV6UpgradeAcquisitionGroupPreview(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		GroupID string `json:"groupId"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.GroupID) != 64 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "groupId 参数无效"})
		return
	}

	run, ok := s.loadUpgradeRunByID(r.Context(), runID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	if run.State != "preview" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "计划状态已变化，请重新预览"})
		return
	}

	workID := upgradeRunWorkID(run)
	candidates := s.queryCatalogCandidatesForWork(r.Context(), workID)
	var matched *discoveredCatalogCandidate
	for i := range candidates {
		if canonicalGroupID(workID, candidates[i].ShareURL) == req.GroupID {
			matched = &candidates[i]
			break
		}
	}
	if matched == nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "同分享分组候选已失效或不存在"})
		return
	}

	rows := make([]upgradeAcqGroupTicketRow, 0, len(run.Items))
	for _, it := range run.Items {
		if isUpgradeItemStale(it) {
			continue
		}
		iid, _ := it["id"].(string)
		p, _ := it["path"].(string)
		name := matched.Title
		if idx := strings.LastIndex(p, "/"); idx >= 0 && idx+1 < len(p) {
			name = p[idx+1:]
		}
		rows = append(rows, upgradeAcqGroupTicketRow{
			ItemID: iid,
			Name:   name,
			Size:   0,
		})
	}
	if len(rows) == 0 {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "没有可合并获取的有效分集"})
		return
	}

	now := time.Now().UTC()
	ticket := persistedUpgradeAcqTicket{
		PreviewID:  newUUIDv4(),
		RunID:      run.ID,
		Kind:       "group",
		GroupID:    req.GroupID,
		ResourceID: matched.ID,
		ShareURL:   matched.ShareURL,
		AccessCode: matched.AccessCode,
		Name:       matched.Title,
		Items:      rows,
		ExpiresAt:  now.Add(15 * time.Minute).Format(time.RFC3339),
		CreatedAt:  now.Format(time.RFC3339),
	}
	if err := s.saveUpgradeAcqTicket(r.Context(), ticket); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"previewId": ticket.PreviewID,
		"expiresAt": ticket.ExpiresAt,
		"items":     ticket.Items,
	})
}

// 7. POST /api/v1/upgrade-runs/{key}/acquisition-group-confirm
func (s *Server) handleV6UpgradeAcquisitionGroupConfirm(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
		PreviewID   string `json:"previewId"`
		Confirm     bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || strings.TrimSpace(req.OperationID) == "" || len(req.PreviewID) != 36 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "整批获取授权参数无效"})
		return
	}

	if existing, ok := s.loadUpgradeAcqReceipt(r.Context(), runID, req.OperationID); ok {
		if existing.PreviewID != req.PreviewID || existing.Version != req.Version {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "整批操作回执参数不匹配"})
			return
		}
		WriteJSON(w, http.StatusAccepted, map[string]any{
			"id":    existing.AcquisitionID,
			"state": "authorized",
		})
		return
	}

	problem(w, 409, "当前仅支持查看候选，未开放整批获取")
}

// 8. POST /api/v1/upgrade-runs/{key}/items/{item_id}/inspect-tracks
func (s *Server) handleV6UpgradeItemInspectTracks(w http.ResponseWriter, r *http.Request) {
	problem(w, 409, "当前仅支持查看标题中的规格，未开放文件轨道核验")
}

// 9. POST /api/v1/upgrade-runs/{key}/cancel
func (s *Server) handleV6UpgradeRunCancel(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "取消参数无效"})
		return
	}

	if req.OperationID != "" {
		if existing, ok := s.loadUpgradeRunOp(r.Context(), runID, "cancel", req.OperationID); ok {
			WriteJSON(w, http.StatusOK, map[string]any{
				"id":      runID,
				"version": existing.Version,
			})
			return
		}
	}

	run, ok := s.loadUpgradeRunByID(r.Context(), runID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	if run.State != "preview" || (req.Version > 0 && req.Version != run.Version) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "洗版计划状态或版本已变化，无法取消"})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	run.State = "cancelled"
	run.Version++
	run.UpdatedAt = now
	if err := s.saveUpgradeRun(r.Context(), run, "cancelled"); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if req.OperationID != "" {
		_ = s.saveUpgradeRunOp(r.Context(), persistedUpgradeRunOp{
			OperationID: req.OperationID,
			RunID:       run.ID,
			Verb:        "cancel",
			Version:     run.Version,
			CreatedAt:   now,
		})
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("取消洗版计划 %s（v%d）", run.ID, run.Version))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":      run.ID,
		"version": run.Version,
	})
}

// 10. POST /api/v1/upgrade-runs/{key}/confirm
func (s *Server) handleV6UpgradeRunConfirm(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
		Items       []struct {
			ID           string `json:"id"`
			VersionID    string `json:"versionId"`
			FileID       string `json:"fileId"`
			ConfirmOwned bool   `json:"confirmOwned"`
		} `json:"items"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.Items) == 0 || len(req.Items) > 1000 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "确认洗版项不能为空"})
		return
	}

	if req.OperationID != "" {
		if existing, ok := s.loadUpgradeRunOp(r.Context(), runID, "confirm", req.OperationID); ok {
			WriteJSON(w, http.StatusAccepted, map[string]any{
				"id":      runID,
				"version": existing.Version,
			})
			return
		}
	}

	problem(w, 409, "缺少实际媒体交付凭据，未开放洗版替换")
}

func (s *Server) findOrganizePlan(ctx context.Context, key string) (persistedUpgradeRun, int, bool) {
	runs := s.loadUpgradeRuns(ctx, "", "", 200)
	for _, run := range runs {
		if run.ID == key {
			return run, -1, true
		}
		if idx, _, ok := findUpgradeRunItem(&run, key); ok {
			return run, idx, true
		}
	}
	return persistedUpgradeRun{}, -1, false
}

func (s *Server) handleV6OrganizePlanGet(w http.ResponseWriter, r *http.Request) {
	key := strings.TrimSpace(r.PathValue("key"))
	run, idx, ok := s.findOrganizePlan(r.Context(), key)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "整理计划不存在"})
		return
	}
	var item any
	state := run.State
	if idx >= 0 {
		item = run.Items[idx]
		if st, _ := run.Items[idx]["state"].(string); st != "" {
			state = st
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":      key,
		"runId":   run.ID,
		"state":   state,
		"version": run.Version,
		"item":    item,
	})
}

func (s *Server) handleV6OrganizePlanCancel(w http.ResponseWriter, r *http.Request) {
	key := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "取消参数无效"})
		return
	}
	if req.OperationID != "" {
		if existing, ok := s.loadUpgradeRunOp(r.Context(), "orgplan:"+key, "cancel", req.OperationID); ok {
			WriteJSON(w, http.StatusOK, map[string]any{
				"id":      key,
				"version": existing.Version,
			})
			return
		}
	}
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式不可取消整理计划"})
		return
	}
	run, idx, ok := s.findOrganizePlan(r.Context(), key)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "整理计划不存在"})
		return
	}
	if run.State != "preview" || (req.Version > 0 && req.Version != run.Version) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "整理计划状态或版本已变化，无法取消"})
		return
	}
	jobStatus := "succeeded"
	if idx >= 0 {
		itemState, _ := run.Items[idx]["state"].(string)
		if itemState == "cancelled" || itemState == "succeeded" || itemState == "running" || itemState == "executing" {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "该整理项已执行或已结束，无法取消"})
			return
		}
		run.Items[idx]["state"] = "cancelled"
		delete(run.Items[idx], "cancellablePlanVersion")
	} else {
		run.State = "cancelled"
		jobStatus = "cancelled"
	}
	now := time.Now().UTC().Format(time.RFC3339)
	run.Version++
	run.UpdatedAt = now
	if err := s.saveUpgradeRun(r.Context(), run, jobStatus); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if req.OperationID != "" {
		_ = s.saveUpgradeRunOp(r.Context(), persistedUpgradeRunOp{
			OperationID: req.OperationID,
			RunID:       "orgplan:" + key,
			Verb:        "cancel",
			Version:     run.Version,
			CreatedAt:   now,
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":      key,
		"version": run.Version,
	})
}
