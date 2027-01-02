package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type persistedUpgradeRule struct {
	ID        string         `json:"id"`
	Version   int            `json:"version"`
	Enabled   int            `json:"enabled"`
	Policy    map[string]any `json:"policy"`
	CreatedAt string         `json:"createdAt"`
	UpdatedAt string         `json:"updatedAt"`
}

type persistedUpgradeRun struct {
	ID            string                           `json:"id"`
	Version       int                              `json:"version"`
	RuleID        string                           `json:"ruleId"`
	Title         string                           `json:"title"`
	TMDBID        int                              `json:"tmdbId"`
	Season        *int                             `json:"season"`
	State         string                           `json:"state"`
	Policy        map[string]any                   `json:"policy"`
	Items         []map[string]any                 `json:"items"`
	Delivered     int                              `json:"delivered"`
	Skipped       int                              `json:"skipped"`
	Review        int                              `json:"review"`
	Uncertain     int                              `json:"uncertain"`
	WritesEnabled bool                             `json:"writesEnabled"`
	CancelOps     map[string]organizeCancelReceipt `json:"cancelOps,omitempty"`
	CreatedAt     string                           `json:"createdAt"`
	UpdatedAt     string                           `json:"updatedAt"`
}

type persistedRecycleMeta struct {
	State     string `json:"state"`
	Version   int    `json:"version"`
	UpdatedAt string `json:"updatedAt"`
}

type persistedRecycleOp struct {
	ID        string `json:"id"`
	EntryID   string `json:"entryId"`
	Verb      string `json:"verb"`
	State     string `json:"state"`
	Version   int    `json:"version"`
	UpdatedAt string `json:"updatedAt"`
}

func (s *Server) registerV6UpgradeAndStorageRoutes() {
	// Upgrades: Capabilities, Assets, Rules, Checks, Runs
	s.mux.HandleFunc("GET /api/v1/upgrade-capabilities", s.withV6Auth(s.handleV6UpgradeCapabilities))
	s.mux.HandleFunc("GET /api/v1/upgrade-assets", s.withV6Auth(s.handleV6UpgradeAssets))
	s.mux.HandleFunc("POST /api/v1/upgrade-assets/{key}/bind", s.withV6Auth(s.handleV6UpgradeAssetBind))
	s.registerAssetGrantRoutes()
	s.registerVersionRestoreRoutes()
	s.registerVersionCandidateRoutes()
	s.mux.HandleFunc("GET /api/v1/upgrade-rules", s.withV6Auth(s.handleV6UpgradeRulesList))
	s.mux.HandleFunc("POST /api/v1/upgrade-rules", s.withV6Auth(s.handleV6UpgradeRuleCreate))
	s.mux.HandleFunc("PATCH /api/v1/upgrade-rules/{key}", s.withV6Auth(s.handleV6UpgradeRulePatch))
	s.mux.HandleFunc("DELETE /api/v1/upgrade-rules/{key}", s.withV6Auth(s.handleV6UpgradeRuleDelete))
	s.mux.HandleFunc("POST /api/v1/upgrade-rules/{key}/check", s.withV6Auth(s.handleV6UpgradeRuleCheck))
	s.mux.HandleFunc("GET /api/v1/upgrade-rules/{key}/checks/{check_id}", s.withV6Auth(s.handleV6UpgradeRuleCheckReceipt))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/page", s.withV6Auth(s.handleV6UpgradeRunsPage))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs", s.withV6Auth(s.handleV6UpgradeRunsLegacy))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs", s.withV6Auth(s.handleV6UpgradeRunCreate))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/{id}", s.withV6Auth(s.handleV6UpgradeRunDetail))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/{key}/items/{item_id}/catalog-candidates", s.withV6Auth(s.handleV6UpgradeItemCatalogCandidates))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/items/{item_id}/acquisition-preview", s.withV6Auth(s.handleV6UpgradeItemAcquisitionPreview))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/items/{item_id}/acquisition-confirm", s.withV6Auth(s.handleV6UpgradeItemAcquisitionConfirm))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/{key}/acquisition-operations/{operation_id}", s.withV6Auth(s.handleV6UpgradeAcquisitionOperationReceipt))
	s.mux.HandleFunc("GET /api/v1/upgrade-runs/{key}/acquisition-groups", s.withV6Auth(s.handleV6UpgradeAcquisitionGroups))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/acquisition-group-preview", s.withV6Auth(s.handleV6UpgradeAcquisitionGroupPreview))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/acquisition-group-confirm", s.withV6Auth(s.handleV6UpgradeAcquisitionGroupConfirm))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/items/{item_id}/inspect-tracks", s.withV6Auth(s.handleV6UpgradeItemInspectTracks))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/cancel", s.withV6Auth(s.handleV6UpgradeRunCancel))
	s.mux.HandleFunc("POST /api/v1/upgrade-runs/{key}/confirm", s.withV6Auth(s.handleV6UpgradeRunConfirm))
	s.mux.HandleFunc("GET /api/v1/organize-plans/{key}", s.withV6Auth(s.handleV6OrganizePlanGet))
	s.mux.HandleFunc("POST /api/v1/organize-plans/{key}/cancel", s.withV6Auth(s.handleV6OrganizePlanCancel))

	// Storage Resources & Recycle Bin
	s.mux.HandleFunc("GET /api/v1/storage/resources", s.withV6Auth(s.handleV6StorageResources))
	s.mux.HandleFunc("GET /api/v1/recycle-entries", s.withV6Auth(s.handleV6RecycleEntriesList))
	s.mux.HandleFunc("POST /api/v1/recycle-entries/{key}/keep", s.withV6Auth(s.handleV6RecycleDecision("keep")))
	s.mux.HandleFunc("POST /api/v1/recycle-entries/{key}/restore", s.withV6Auth(s.handleV6RecycleDecision("restore")))
	s.mux.HandleFunc("POST /api/v1/recycle-entries/{key}/confirm", s.withV6Auth(s.handleV6RecycleDecision("confirm")))
	s.mux.HandleFunc("GET /api/v1/recycle-entries/{key}/operations/{operation_id}", s.withV6Auth(s.handleV6RecycleOperationReceipt))

	// Temp Import (Read-only status + shadow-guarded trigger)
	s.mux.HandleFunc("GET /api/v1/temp-import/previews/{preview_id}", s.withV6Auth(s.handleHistoricalImportPreview))
	s.mux.HandleFunc("POST /api/v1/temp-import/previews", s.withV6Auth(s.unavailableHistoricalImportPreview))
	s.mux.HandleFunc("POST /api/v1/temp-import/previews/{preview_id}/apply", s.withV6Auth(s.unavailableHistoricalImportPreview))
	s.mux.HandleFunc("GET /api/v1/temp-import/runs/latest", s.withV6Auth(s.handleV6TempImportLatest))
	s.mux.HandleFunc("GET /api/v1/temp-import/sources", s.withV6Auth(s.handleV6TempImportSources))
	s.mux.HandleFunc("POST /api/v1/temp-import/runs", s.withV6Auth(s.handleV6TempImportStart))
	s.mux.HandleFunc("GET /api/v1/temp-import/runs/{run_id}", s.withV6Auth(s.handleV6TempImportRunDetail))
	s.mux.HandleFunc("GET /api/v1/temp-import/runs/{run_id}/groups", s.withV6Auth(s.handleV6TempImportRunGroups))
	s.mux.HandleFunc("GET /api/v1/temp-import/runs/{run_id}/groups/{group_id}", s.withV6Auth(s.handleImportGroupDetail))
	s.mux.HandleFunc("POST /api/v1/temp-import/runs/{run_id}/groups/{group_id}/plan", s.withV6Auth(s.handleImportGroupPlan))
	s.mux.HandleFunc("POST /api/v1/temp-import/runs/{run_id}/groups/{group_id}/import", s.withV6Auth(s.handleImportGroupSubmit))
	s.mux.HandleFunc("POST /api/v1/temp-import/runs/{run_id}/groups/{group_id}/retry", s.withV6Auth(s.handleImportGroupRetry))

}

func (s *Server) handleV6UpgradeCapabilities(w http.ResponseWriter, _ *http.Request) {
	canAuto := s.washAvailable()
	WriteJSON(w, http.StatusOK, map[string]any{
		"automaticAcquisition": canAuto,
		"automaticReplacement": canAuto,
	})
}

// A receipt attests to delivery at a point in time, not current possession,
// bind permission, or authority to replace a user's file. Match the recorded
// immutable file coordinates; an edited or re-used catalog row is not proof.
const assetReceiptExistsSQL = `EXISTS(SELECT 1 FROM asset_delivery_receipt d
    WHERE d.asset_id=a.id AND d.work_id=a.work_id AND d.episode_id=a.episode_id
    AND d.provider=a.provider AND d.remote_id=a.remote_id AND d.remote_path=a.remote_path
    AND d.strm_path=a.strm_path AND CASE WHEN json_valid(a.provider_meta_json) THEN
       d.order_id=json_extract(a.provider_meta_json,'$.order_id') AND
       d.transfer_id=json_extract(a.provider_meta_json,'$.transfer_id') AND
       d.account_binding=json_extract(a.provider_meta_json,'$.delivery_account_binding')
    ELSE 0 END)`

func (s *Server) handleV6UpgradeAssets(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, 503, map[string]string{"detail": "资产存储未就绪"})
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `SELECT a.id,a.remote_path,a.strm_path,`+assetReceiptExistsSQL+`,
 CASE WHEN json_valid(a.provider_meta_json) THEN COALESCE(json_extract(a.provider_meta_json,'$.ownership'),'') ELSE '' END,
 w.media_type,w.primary_tmdb_id,COALESCE(e.season_number,0),
 CASE WHEN json_valid(a.provider_meta_json) THEN COALESCE(json_extract(a.provider_meta_json,'$.delivery_account_binding'),'') ELSE '' END,
 COALESCE(g.version,0),COALESCE(g.state,'')
 FROM media_asset a JOIN media_work w ON w.id=a.work_id LEFT JOIN media_episode e ON e.id=a.episode_id LEFT JOIN asset_authority g ON g.asset_id=a.id
 WHERE a.status='active' ORDER BY w.title,e.season_number,e.episode_number LIMIT 2000`)
	if err != nil {
		WriteJSON(w, 503, map[string]string{"detail": "无法读取资产"})
		return
	}
	defer rows.Close()
	for rows.Next() {
		var id, remote, local, kind, declared, originalAccount, grantState string
		var grantVersion int
		var receipt bool
		var tmdbID, sn int
		if err = rows.Scan(&id, &remote, &local, &receipt, &declared, &kind, &tmdbID, &sn, &originalAccount, &grantVersion, &grantState); err != nil {
			WriteJSON(w, 503, map[string]string{"detail": "无法读取资产"})
			return
		}
		path := strings.TrimSpace(local)
		if path == "" {
			path = strings.TrimSpace(remote)
		}
		var season any
		if kind == "tv" {
			season = sn
		}
		if declared != "user" && declared != "external" {
			declared = ""
		}
		item := map[string]any{"declaredOwnership": emptyToNil(declared), "id": id, "versionId": id, "bindingVersion": nil, "hasReceipt": receipt, "canBind": false, "ownership": "unknown", "path": path,
			"identity": map[string]any{"kind": kind, "tmdb_id": tmdbID, "season": season}}
		s.addAssetAuthorityView(item, originalAccount, grantVersion, grantState)
		if grantState == "granted" && grantVersion >= 2 && s.assetGrant.verifier != nil && consoleOwner(r) == consoleOwnerID {
			if _, _, e := s.candidateCurrent(r.Context(), s.store.Core.ReadDB(), id, grantVersion); e == nil {
				item["canRegisterVersion"] = true
			} else {
				item["bindingReason"] = "当前授权或文件证据需重新核验；可撤销后重新授权"
			}
		}
		items = append(items, item)
	}
	if rows.Err() != nil {
		WriteJSON(w, 503, map[string]string{"detail": "无法读取资产"})
		return
	}
	WriteJSON(w, 200, items)
}

func (s *Server) loadUpgradeRules(ctx context.Context) []persistedUpgradeRule {
	out := make([]persistedUpgradeRule, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'upgrade_rules' ORDER BY updated_at DESC, key ASC`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var rule persistedUpgradeRule
			if json.Unmarshal([]byte(raw), &rule) == nil && rule.ID != "" {
				out = append(out, rule)
			}
		}
	}
	return out
}

func (s *Server) loadUpgradeRuleByID(ctx context.Context, id string) (persistedUpgradeRule, bool) {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(id) == "" {
		return persistedUpgradeRule{}, false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'upgrade_rules' AND key = ?`, id,
	).Scan(&raw)
	if err != nil {
		return persistedUpgradeRule{}, false
	}
	var rule persistedUpgradeRule
	if json.Unmarshal([]byte(raw), &rule) != nil || rule.ID == "" {
		return persistedUpgradeRule{}, false
	}
	return rule, true
}

func (s *Server) saveUpgradeRule(ctx context.Context, rule persistedUpgradeRule) error {
	raw, _ := json.Marshal(rule)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if e := rejectPendingVersionRestore(wctx, tx); e != nil {
			return e
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('upgrade_rules', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, rule.ID, string(raw), rule.UpdatedAt)
		return err
	})
}

func (s *Server) handleV6UpgradeRulesList(w http.ResponseWriter, r *http.Request) {
	rules := s.loadUpgradeRules(r.Context())
	out := make([]map[string]any, 0, len(rules))
	for _, rule := range rules {
		out = append(out, map[string]any{
			"id":      rule.ID,
			"version": rule.Version,
			"enabled": rule.Enabled,
			"policy":  rule.Policy,
		})
	}
	WriteJSON(w, http.StatusOK, out)
}

func policyHasAutoAction(policy map[string]any) bool {
	if policy == nil {
		return false
	}
	acq, _ := policy["autoAcquire"].(bool)
	rep, _ := policy["autoReplace"].(bool)
	return acq || rep
}

func (s *Server) handleV6UpgradeRuleCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Enabled *bool          `json:"enabled"`
		Policy  map[string]any `json:"policy"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Policy == nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版规则参数无效"})
		return
	}
	if s.isShadowMode() && policyHasAutoAction(req.Policy) {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：当前实例仅允许创建「仅检查，留待确认」规则，禁止自动获取或替换",
		})
		return
	}
	enabled := 1
	if req.Enabled != nil && !*req.Enabled {
		enabled = 0
	}
	now := time.Now().UTC().Format(time.RFC3339)
	rule := persistedUpgradeRule{
		ID:        "rule_" + randomHex(8),
		Version:   1,
		Enabled:   enabled,
		Policy:    req.Policy,
		CreatedAt: now,
		UpdatedAt: now,
	}
	if err := s.saveUpgradeRule(r.Context(), rule); err != nil {
		if errors.Is(err, errVersionBusy) {
			grantError(w, err)
			return
		}
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("创建洗版规则 %s", rule.ID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":      rule.ID,
		"version": rule.Version,
		"enabled": rule.Enabled,
		"policy":  rule.Policy,
		"state":   "created",
	})
}

func (s *Server) handleV6UpgradeRulePatch(w http.ResponseWriter, r *http.Request) {
	ruleID := strings.TrimSpace(r.PathValue("key"))
	existing, ok := s.loadUpgradeRuleByID(r.Context(), ruleID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版规则不存在"})
		return
	}
	var req struct {
		Version *int           `json:"version"`
		Enabled *bool          `json:"enabled"`
		Policy  map[string]any `json:"policy"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版规则更新参数无效"})
		return
	}
	if req.Version != nil && *req.Version > 0 && *req.Version != existing.Version {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "规则版本已变化，请刷新后重试"})
		return
	}
	newPolicy := existing.Policy
	if req.Policy != nil {
		newPolicy = req.Policy
	}
	if s.isShadowMode() && policyHasAutoAction(newPolicy) {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：禁止开启自动获取或自动替换",
		})
		return
	}
	if req.Enabled != nil {
		if *req.Enabled {
			existing.Enabled = 1
		} else {
			existing.Enabled = 0
		}
	}
	existing.Policy = newPolicy
	existing.Version++
	existing.UpdatedAt = time.Now().UTC().Format(time.RFC3339)

	if err := s.saveUpgradeRule(r.Context(), existing); err != nil {
		if errors.Is(err, errVersionBusy) {
			grantError(w, err)
			return
		}
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("更新洗版规则 %s（v%d, enabled=%d）", existing.ID, existing.Version, existing.Enabled))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":      existing.ID,
		"version": existing.Version,
		"enabled": existing.Enabled,
		"policy":  existing.Policy,
		"state":   "updated",
	})
}

func (s *Server) handleV6UpgradeRuleDelete(w http.ResponseWriter, r *http.Request) {
	ruleID := strings.TrimSpace(r.PathValue("key"))
	existing, ok := s.loadUpgradeRuleByID(r.Context(), ruleID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版规则不存在"})
		return
	}
	var req struct {
		Version *int `json:"version"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)
	if req.Version != nil && *req.Version > 0 && *req.Version != existing.Version {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "规则版本已变化，请刷新后重试"})
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if e := rejectPendingVersionRestore(ctx, tx); e != nil {
			return e
		}
		_, err := tx.ExecContext(ctx, `DELETE FROM app_config WHERE section = 'upgrade_rules' AND key = ?`, ruleID)
		return err
	})
	if err != nil {
		if errors.Is(err, errVersionBusy) {
			grantError(w, err)
			return
		}
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("停止并移除洗版规则 %s", ruleID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":    ruleID,
		"state": "stopped",
	})
}

func (s *Server) buildUpgradePreviewRun(ctx context.Context, ruleID string, policy map[string]any, selectedAssetIDs []string) (persistedUpgradeRun, error) {
	kind, _ := policy["kind"].(string)
	if kind == "" {
		kind = "tv"
	}
	tmdbID := 0
	if v, ok := policy["tmdbId"].(float64); ok {
		tmdbID = int(v)
	}
	var seasonPtr *int
	if v, ok := policy["season"].(float64); ok {
		sn := int(v)
		seasonPtr = &sn
	}
	workID := fmt.Sprintf("%s:%d", kind, tmdbID)
	workTitle := fmt.Sprintf("TMDB %d", tmdbID)
	if s.store != nil && s.store.Core != nil && tmdbID > 0 {
		_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT title FROM media_work WHERE id = ?`, workID).Scan(&workTitle)
	}

	assetSet := make(map[string]bool, len(selectedAssetIDs))
	for _, aid := range selectedAssetIDs {
		assetSet[aid] = true
	}

	items := make([]map[string]any, 0)
	skipped := 0
	review := 0

	// Preload unverified candidate assets and discovered_resource catalog hints for this work
	type candAsset struct {
		id        string
		episodeID string
		path      string
		size      int64
		res       string
		hdr       string
		bitDepth  int
	}
	candByEpisode := make(map[string][]candAsset)
	if s.store != nil && s.store.Core != nil && tmdbID > 0 {
		if crows, cerr := s.store.Core.ReadDB().QueryContext(ctx, `
			SELECT id, COALESCE(episode_id, ''), remote_path, strm_path, COALESCE(file_size_bytes, 0),
			       COALESCE(resolution, ''), COALESCE(hdr_format, ''), COALESCE(bit_depth, 0)
			FROM media_asset
			WHERE work_id = ? AND status = 'unverified'
			ORDER BY updated_at DESC
			LIMIT 200
		`, workID); cerr == nil {
			defer crows.Close()
			for crows.Next() {
				var ca candAsset
				var rp, sp string
				if crows.Scan(&ca.id, &ca.episodeID, &rp, &sp, &ca.size, &ca.res, &ca.hdr, &ca.bitDepth) != nil {
					continue
				}
				ca.path = strings.TrimSpace(sp)
				if ca.path == "" {
					ca.path = strings.TrimSpace(rp)
				}
				candByEpisode[ca.episodeID] = append(candByEpisode[ca.episodeID], ca)
			}
		}
	}
	hasCatalogCandidates := !s.isShadowMode() && len(s.queryCatalogCandidatesForWork(ctx, workID)) > 0

	if s.store != nil && s.store.Core != nil && tmdbID > 0 {
		rows, err := s.store.Core.ReadDB().QueryContext(ctx, `
			SELECT a.id, COALESCE(a.episode_id, ''), a.remote_path, a.strm_path, COALESCE(a.file_size_bytes, 0),
			       COALESCE(a.resolution, ''), COALESCE(a.hdr_format, ''), COALESCE(a.bit_depth, 0),
			       COALESCE(e.season_number, 0)
			FROM media_asset a
			LEFT JOIN media_episode e ON e.id = a.episode_id
			WHERE a.work_id = ? AND a.status = 'active'
			ORDER BY COALESCE(e.season_number, 0) ASC, COALESCE(e.episode_number, 0) ASC
			LIMIT 200
		`, workID)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var aid, epID, rPath, sPath, res, hdr string
				var sizeBytes int64
				var bitDepth, sn int
				if rows.Scan(&aid, &epID, &rPath, &sPath, &sizeBytes, &res, &hdr, &bitDepth, &sn) != nil {
					continue
				}
				if len(assetSet) > 0 && !assetSet[aid] {
					continue
				}
				if seasonPtr != nil && kind == "tv" && sn != *seasonPtr {
					continue
				}
				displayPath := strings.TrimSpace(sPath)
				if displayPath == "" {
					displayPath = strings.TrimSpace(rPath)
				}
				var resNum any
				if strings.Contains(res, "2160") || strings.Contains(strings.ToUpper(res), "4K") {
					resNum = 2160
				} else if strings.Contains(res, "1080") {
					resNum = 1080
				} else if strings.Contains(res, "720") {
					resNum = 720
				}
				var depthVal any
				if bitDepth > 0 {
					depthVal = bitDepth
				}
				var sizeVal any
				if sizeBytes > 0 {
					sizeVal = sizeBytes
				}

				options := make([]any, 0)
				var candidatePath any
				for _, ca := range candByEpisode[epID] {
					if candidatePath == nil {
						candidatePath = ca.path
					}
					specs := parseSpecHints(ca.path)
					if strings.Contains(ca.res, "2160") || strings.Contains(strings.ToUpper(ca.res), "4K") {
						specs["resolution"] = 2160
					} else if strings.Contains(ca.res, "1080") {
						specs["resolution"] = 1080
					}
					if ca.bitDepth > 0 {
						specs["depth"] = ca.bitDepth
					}
					if ca.hdr != "" {
						specs["dynamic"] = ca.hdr
					}
					options = append(options, map[string]any{
						"fileId":     ca.id,
						"path":       ca.path,
						"size":       ca.size,
						"specs":      specs,
						"reason":     "candidate_available",
						"selectable": true,
						"evidence":   "filename",
					})
				}

				itemState := "skipped"
				itemReason := "already_satisfied"
				if s.isShadowMode() {
					itemReason = "影子只读预览：已核对当前入库规格，暂未发现待替换候选"
				}
				if len(options) > 0 {
					itemState = "review"
					itemReason = "candidate_available"
					review++
				} else if hasCatalogCandidates {
					itemState = "search"
					itemReason = "catalog_candidate_available"
					review++
				} else {
					skipped++
				}

				item := map[string]any{
					"id":         "item_" + aid,
					"asset_id":   aid,
					"path":       displayPath,
					"candidate":  candidatePath,
					"file_id":    aid,
					"version_id": aid,
					"reason":     itemReason,
					"state":      itemState,
					"stale":      0,
					"current": map[string]any{
						"path": displayPath,
						"specs": map[string]any{
							"resolution": resNum,
							"depth":      depthVal,
							"dynamic":    emptyToNil(hdr),
						},
						"size":      sizeVal,
						"ownership": "unknown",
						"evidence":  "filename",
					},
					"options":      options,
					"acquisitions": []any{},
				}
				if !s.isShadowMode() && (itemState == "review" || itemState == "search") {
					// Only this persisted, unused preview item can be cancelled;
					// cancellation cannot authorize a replacement.
					item["cancellablePlanVersion"] = 1
				}
				items = append(items, item)
			}
		}
	}

	now := time.Now().UTC().Format(time.RFC3339)
	runState := "preview"
	if len(items) > 0 && review == 0 {
		runState = "satisfied"
	}
	run := persistedUpgradeRun{
		ID:            "urun_" + randomHex(8),
		Version:       1,
		RuleID:        ruleID,
		Title:         workTitle,
		TMDBID:        tmdbID,
		Season:        seasonPtr,
		State:         runState,
		Policy:        policy,
		Items:         items,
		Delivered:     0,
		Skipped:       skipped,
		Review:        review,
		Uncertain:     0,
		WritesEnabled: s.washAvailable(),
		CreatedAt:     now,
		UpdatedAt:     now,
	}

	if s.store != nil && s.store.Runtime != nil {
		raw, _ := json.Marshal(run)
		if err := s.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at)
				VALUES (?, 'express', 'upgrade_run', ?, 'succeeded', 60, ?, ?)
			`, run.ID, string(raw), now, now)
			return err
		}); err != nil {
			return persistedUpgradeRun{}, err
		}
	}
	return run, nil
}

func (s *Server) handleV6UpgradeRuleCheck(w http.ResponseWriter, r *http.Request) {
	ruleID := strings.TrimSpace(r.PathValue("key"))
	rule, ok := s.loadUpgradeRuleByID(r.Context(), ruleID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版规则不存在"})
		return
	}
	var req struct {
		OperationID string `json:"operationId"`
		Version     *int   `json:"version"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)
	if req.Version != nil && *req.Version > 0 && *req.Version != rule.Version {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "规则版本已变化，请刷新后重试"})
		return
	}
	checkID := strings.TrimSpace(req.OperationID)
	if checkID == "" {
		checkID = "chk_" + randomHex(8)
	}

	run, err := s.buildUpgradePreviewRun(r.Context(), rule.ID, rule.Policy, nil)
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	receipt := map[string]any{
		"id":             checkID,
		"ruleId":         rule.ID,
		"state":          "checked",
		"runId":          run.ID,
		"executionRunId": nil,
		"createdAt":      now,
	}
	if s.store != nil && s.store.Core != nil {
		raw, _ := json.Marshal(receipt)
		_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(ctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('upgrade_check_receipts', ?, ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, rule.ID+":"+checkID, string(raw), now)
			return err
		})
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("执行洗版规则 %s 检查 -> 计划 %s", rule.ID, run.ID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":    run.ID,
		"runId": run.ID,
		"state": "checked",
	})
}

func (s *Server) handleV6UpgradeRuleCheckReceipt(w http.ResponseWriter, r *http.Request) {
	ruleID := strings.TrimSpace(r.PathValue("key"))
	checkID := strings.TrimSpace(r.PathValue("check_id"))
	if s.store == nil || s.store.Core == nil || ruleID == "" || checkID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "检查回执不存在"})
		return
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT value_json FROM app_config WHERE section = 'upgrade_check_receipts' AND key = ?`,
		ruleID+":"+checkID,
	).Scan(&raw)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "检查回执不存在"})
		return
	}
	var receipt map[string]any
	_ = json.Unmarshal([]byte(raw), &receipt)
	WriteJSON(w, http.StatusOK, receipt)
}

func (s *Server) loadUpgradeRuns(ctx context.Context, ruleFilter, stateFilter string, limit int) []persistedUpgradeRun {
	out := make([]persistedUpgradeRun, 0)
	if s.store == nil || s.store.Runtime == nil {
		return out
	}
	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `
		SELECT payload_json FROM job_run
		WHERE job_kind = 'upgrade_run'
		ORDER BY created_at DESC
		LIMIT ?
	`, limit)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var run persistedUpgradeRun
			if json.Unmarshal([]byte(raw), &run) == nil && run.ID != "" {
				if ruleFilter != "" && run.RuleID != ruleFilter {
					continue
				}
				if stateFilter != "" && run.State != stateFilter {
					continue
				}
				out = append(out, run)
			}
		}
	}
	return out
}

func (s *Server) handleV6UpgradeRunsPage(w http.ResponseWriter, r *http.Request) {
	ruleFilter := strings.TrimSpace(r.URL.Query().Get("ruleId"))
	stateFilter := strings.TrimSpace(r.URL.Query().Get("state"))
	limit := 30
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	runs := s.loadUpgradeRuns(r.Context(), ruleFilter, stateFilter, 200)
	total := len(runs)
	if len(runs) > limit {
		runs = runs[:limit]
	}
	items := make([]map[string]any, 0, len(runs))
	for _, run := range runs {
		var ruleIDVal any
		if run.RuleID != "" {
			ruleIDVal = run.RuleID
		}
		items = append(items, map[string]any{
			"id":        run.ID,
			"ruleId":    ruleIDVal,
			"title":     run.Title,
			"tmdbId":    run.TMDBID,
			"season":    run.Season,
			"state":     run.State,
			"items":     len(run.Items),
			"delivered": run.Delivered,
			"skipped":   run.Skipped,
			"review":    run.Review,
			"uncertain": run.Uncertain,
			"createdAt": run.CreatedAt,
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"total":      total,
		"newer":      nil,
		"older":      nil,
		"nextCursor": nil,
	})
}

func (s *Server) handleV6UpgradeRunsLegacy(w http.ResponseWriter, r *http.Request) {
	runs := s.loadUpgradeRuns(r.Context(), "", "", 100)
	items := make([]map[string]any, 0, len(runs))
	for _, run := range runs {
		items = append(items, map[string]any{
			"id":         run.ID,
			"created_at": run.CreatedAt,
			"state":      run.State,
			"items":      len(run.Items),
		})
	}
	WriteJSON(w, http.StatusOK, items)
}

func (s *Server) handleV6UpgradeRunCreate(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Policy    map[string]any `json:"policy"`
		ScopeMode string         `json:"scopeMode"`
		Assets    []string       `json:"assets"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Policy == nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版预览参数无效"})
		return
	}
	run, err := s.buildUpgradePreviewRun(r.Context(), "", req.Policy, req.Assets)
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "upgrade", fmt.Sprintf("生成手动洗版预览计划 %s（%d 项）", run.ID, len(run.Items)))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":    run.ID,
		"state": run.State,
	})
}

func (s *Server) handleV6UpgradeRunDetail(w http.ResponseWriter, r *http.Request) {
	runID := strings.TrimSpace(r.PathValue("id"))
	if runID == "" || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	var raw string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT payload_json FROM job_run WHERE id = ? AND job_kind = 'upgrade_run'`, runID,
	).Scan(&raw)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版计划不存在"})
		return
	}
	var run persistedUpgradeRun
	if json.Unmarshal([]byte(raw), &run) != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": "洗版计划数据损坏"})
		return
	}
	// A persisted v6 preview may have embedded a constant "system" owner.
	// Keep the original snapshot untouched; never expose that hint as authorization.
	for _, item := range run.Items {
		if current, ok := item["current"].(map[string]any); ok {
			current["ownership"] = "unknown"
		}
	}
	var ruleIDVal any
	if run.RuleID != "" {
		ruleIDVal = run.RuleID
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                     run.ID,
		"version":                run.Version,
		"writesEnabled":          run.WritesEnabled && s.washAvailable(),
		"acquisitionEnabled":     s.washAvailable(),
		"trackInspectionEnabled": false,
		"policy":                 run.Policy,
		"rule_id":                ruleIDVal,
		"items":                  run.Items,
		"state":                  run.State,
		"catalogReview":          nil,
	})
}

func (s *Server) queryRecycleItems(ctx context.Context, keyword, stateFilter, entryFilter string) ([]map[string]any, error) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		return nil, fmt.Errorf("asset store unavailable")
	}

	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `
		SELECT a.id, a.remote_path, a.strm_path, COALESCE(a.file_size_bytes, 0), a.status, CASE WHEN c.key IS NULL THEN '' WHEN c.value_json='' THEN '{}' ELSE c.value_json END, w.title
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
 LEFT JOIN app_config c ON c.section='recycle_state' AND c.key=a.id
		WHERE a.status IN ('replaced', 'recycled') AND (?='' OR a.id=?)
		ORDER BY a.updated_at DESC
		LIMIT 500
	`, entryFilter, entryFilter)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	kwLower := strings.ToLower(strings.TrimSpace(keyword))
	for rows.Next() {
		var id, rPath, sPath, status, rawMeta, wTitle string
		var sizeBytes int64
		if err := rows.Scan(&id, &rPath, &sPath, &sizeBytes, &status, &rawMeta, &wTitle); err != nil {
			return nil, err
		}
		if entryFilter != "" && id != entryFilter {
			continue
		}
		displayPath := strings.TrimSpace(rPath)
		if displayPath == "" {
			displayPath = strings.TrimSpace(sPath)
		}
		if kwLower != "" && !strings.Contains(strings.ToLower(displayPath), kwLower) && !strings.Contains(strings.ToLower(wTitle), kwLower) {
			continue
		}
		st, ver := recycleState(status, rawMeta)
		if stateFilter != "" {
			switch stateFilter {
			case "needs_decision":
				if st != "review" && st != "uncertain" {
					continue
				}
			case "finished":
				if st != "kept" && st != "restored" && st != "recycled" && st != "legacy_unverified" {
					continue
				}
			default:
				if st != stateFilter {
					continue
				}
			}
		}
		canKeep := st == "protected" || st == "review"
		item := map[string]any{
			"id":            id,
			"path":          displayPath,
			"original_path": displayPath,
			"asset_path":    strings.TrimSpace(sPath),
			"work_title":    wTitle,
			"ownership":     "unknown",
			"state":         st,
			"version":       ver,
			"size":          sizeBytes,
			"due_at":        nil,
			"canKeep":       canKeep,
			"canRestore":    false,
		}
		if status == "replaced" && ver > 0 && (st == "protected" || st == "kept" || st == "review") {
			s.addVersionRestoreChoice(ctx, item, id)
			var pending, owner string
			if e := s.store.Core.ReadDB().QueryRowContext(ctx, "SELECT id,owner_id FROM asset_restore_operation WHERE old_asset=? AND state IN('executing','review') ORDER BY updated DESC LIMIT 1", id).Scan(&pending, &owner); e == nil && pending != "" {
				if owner != "" && owner == consoleOwnerContext(ctx) {
					item["pendingVersionOperation"] = pending
				} else {
					delete(item, "restoreChoice")
					item["restoreReason"] = "存在无法核实所有者的历史恢复操作，原文件受保护"
				}
				item["canKeep"] = false
				item["canRestore"] = false
			}
		}
		items = append(items, item)
	}
	return items, rows.Err()
}

func (s *Server) handleV6StorageResources(w http.ResponseWriter, r *http.Request) {
	view := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("view")))
	if view == "" {
		view = "files"
	}
	keyword := strings.TrimSpace(r.URL.Query().Get("query"))
	stateFilter := strings.TrimSpace(r.URL.Query().Get("state"))
	entryFilter := strings.TrimSpace(r.URL.Query().Get("entry"))
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}

	allItems := make([]map[string]any, 0)
	switch view {
	case "recycle":
		var err error
		allItems, err = s.queryRecycleItems(r.Context(), keyword, stateFilter, entryFilter)
		if err != nil {
			recycleError(w, err)
			return
		}
	case "transfers":
		if s.store != nil && s.store.Runtime != nil {
			rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
				SELECT id, isolated_dir_path, state, error_code, received_files_json
				FROM transfer_execution
				ORDER BY updated_at DESC
				LIMIT 500
			`)
			if err == nil {
				defer rows.Close()
				kwLower := strings.ToLower(keyword)
				for rows.Next() {
					var id, dirPath, st, errCode, rawFiles string
					if rows.Scan(&id, &dirPath, &st, &errCode, &rawFiles) != nil {
						continue
					}
					if entryFilter != "" && id != entryFilter {
						continue
					}
					mappedState := mapTransferStateToV6(st)
					if stateFilter != "" && mappedState != stateFilter && st != stateFilter {
						continue
					}
					if kwLower != "" && !strings.Contains(strings.ToLower(dirPath), kwLower) && !strings.Contains(strings.ToLower(id), kwLower) {
						continue
					}
					var filesArr []any
					_ = json.Unmarshal([]byte(rawFiles), &filesArr)
					allItems = append(allItems, map[string]any{
						"id":           id,
						"transfer_id":  id,
						"path":         dirPath,
						"state":        mappedState,
						"files":        len(filesArr),
						"failure_code": emptyToNil(errCode),
					})
				}
			}
		}
	default: // "files"
		if s.store != nil && s.store.Core != nil {
			rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
				SELECT a.id, a.remote_path, a.strm_path, COALESCE(a.file_size_bytes, 0), a.status, w.title,
				       COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0)
				FROM media_asset a
				JOIN media_work w ON w.id = a.work_id
				LEFT JOIN media_episode e ON e.id = a.episode_id
				ORDER BY a.updated_at DESC
				LIMIT 1000
			`)
			if err == nil {
				defer rows.Close()
				kwLower := strings.ToLower(keyword)
				for rows.Next() {
					var id, rPath, sPath, status, wTitle string
					var sizeBytes int64
					var sn, en int
					if rows.Scan(&id, &rPath, &sPath, &sizeBytes, &status, &wTitle, &sn, &en) != nil {
						continue
					}
					if entryFilter != "" && id != entryFilter {
						continue
					}
					mappedState := "delivered"
					switch status {
					case "replaced":
						mappedState = "protected"
					case "recycled":
						mappedState = "recycled"
					case "unverified":
						mappedState = "candidate"
					}
					if stateFilter != "" && mappedState != stateFilter {
						continue
					}
					displayPath := strings.TrimSpace(rPath)
					if displayPath == "" {
						displayPath = strings.TrimSpace(sPath)
					}
					if kwLower != "" && !strings.Contains(strings.ToLower(displayPath), kwLower) && !strings.Contains(strings.ToLower(wTitle), kwLower) {
						continue
					}
					allItems = append(allItems, map[string]any{
						"id":             id,
						"path":           displayPath,
						"asset_path":     strings.TrimSpace(sPath),
						"work_title":     wTitle,
						"single_season":  sn,
						"single_episode": en,
						"ownership":      "unknown",
						"state":          mappedState,
						"size":           sizeBytes,
					})
				}
			}
		}
	}

	total := len(allItems)
	if offset > total {
		offset = total
	}
	end := offset + limit
	if end > total {
		end = total
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items": allItems[offset:end],
		"total": total,
	})
}

func mapTransferStateToV6(st string) string {
	switch st {
	case "preparing":
		return "pending"
	case "submitting":
		return "submitting"
	case "polling":
		return "transferring"
	case "ready", "cleaned":
		return "completed"
	case "failed":
		return "failed"
	case "cancelled":
		return "cancelled"
	default:
		return "unconfirmed"
	}
}

func (s *Server) handleV6RecycleEntriesList(w http.ResponseWriter, r *http.Request) {
	items, err := s.queryRecycleItems(
		r.Context(),
		r.URL.Query().Get("query"),
		r.URL.Query().Get("state"),
		r.URL.Query().Get("entry"),
	)
	if err != nil {
		recycleError(w, err)
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nil,
		"total":      len(items),
	})
}
