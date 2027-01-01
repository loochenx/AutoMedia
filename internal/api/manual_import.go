package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"sort"
	"strconv"
	"strings"

	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/orchestrator"
)

type importGroup struct {
	ID        string `json:"groupId"`
	Folder    string `json:"folder"`
	Status    string `json:"status"`
	Reason    string `json:"reason"`
	FileCount int    `json:"fileCount"`
	Transfer  string `json:"transferId,omitempty"`
	ReadOnly  bool   `json:"readOnly"`
	// Only a new witnessed, non-submitted leaf may be assigned by a user.
	Assignable bool             `json:"assignable,omitempty"`
	Evidence   *importCandidate `json:"candidateEvidence,omitempty"`
}

func (s *Server) inboxSnapshot(c context.Context) (string, string, string, []storage.RemoteFile, error) {
	exec, binding := s.orch.ManualProvider()
	if exec == nil || s.isShadowMode() {
		return "", "", "", nil, errors.New("请先配置并启用 115 账号")
	}
	files, err := exec.InspectInbox(c)
	if err != nil {
		return "", "", "", nil, errors.New("无法核对人工入库目录，请检查路径及账号，单次最多 1000 项")
	}
	sort.Slice(files, func(i, j int) bool { return files[i].RemoteID < files[j].RemoteID })
	raw, _ := json.Marshal(files)
	root := exec.InboxPath()
	return root, binding, opKey("scope", binding+"\x00"+root+"\x00"+string(raw)), files, nil
}

func (s *Server) resumableImport(ctx context.Context, key string) string {
	var id string
	if key == "" || s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT id FROM job_run WHERE rowid=(SELECT max(rowid) FROM job_run WHERE job_kind='temp_import_run') AND dedupe_key=? AND status='failed' AND payload_json='null'`, key).Scan(&id) != nil {
		return ""
	}
	return id
}

func (s *Server) handleV6TempImportSources(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, 200, map[string]any{"root": s.effectiveConfig.String("tempDir"), "scopeToken": nil, "unavailableReason": "影子模式不读取 115"})
		return
	}
	root, _, key, files, err := s.inboxSnapshot(r.Context())
	if err != nil {
		problem(w, 409, err.Error())
		return
	}
	dirs := 0
	for _, f := range files {
		if f.IsDir {
			dirs++
		}
	}
	if len(files) == dirs {
		key = ""
	}
	WriteJSON(w, 200, map[string]any{"root": root, "scopeToken": key, "total": len(files), "sampleFolders": dirs, "sampleFiles": len(files) - dirs, "partial": false, "startFresh": false, "resumeExisting": s.resumableImport(r.Context(), key) != ""})
}

func (s *Server) handleV6TempImportStart(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		problem(w, 409, "影子模式禁止入库")
		return
	}
	var p struct {
		ScopeToken string
		StartFresh bool
		ReviewOnly bool
	}
	if json.NewDecoder(r.Body).Decode(&p) != nil || !strings.HasPrefix(p.ScopeToken, "scope_") {
		problem(w, 422, "请先检查目录范围")
		return
	}
	runKey := p.ScopeToken
	if p.ReviewOnly {
		runKey = opKey("review_scope", p.ScopeToken)
	}
	id := s.resumableImport(r.Context(), runKey)
	resume := id != "" && !p.StartFresh
	if !resume {
		id = "ti_" + randomHex(12)
	}
	job := orchestrator.ManualJob{ID: id, ResumeImport: resume, Kind: "temp_import_run", Key: runKey, Run: func(c context.Context) (any, error) {
		root, binding, key, files, err := s.inboxSnapshot(c)
		if err != nil || key != p.ScopeToken {
			return nil, errors.New("账号、目录或文件已变化，请重新检查范围")
		}
		return s.runImport(c, files, binding, root, p.ReviewOnly)
	}}
	if s.orch.EnqueueManual(r.Context(), job) != nil {
		problem(w, 503, "人工入库未能排队")
		return
	}
	WriteJSON(w, 202, map[string]string{"jobId": id, "state": "queued"})
}

func (s *Server) runImport(c context.Context, files []storage.RemoteFile, binding, root string, reviewOnly bool) (any, error) {
	executor, currentBinding := s.orch.ManualProvider()
	if executor == nil || binding == "" || currentBinding != binding || executor.InboxPath() != root {
		return nil, errors.New("账号未绑定")
	}
	rows, err := s.store.Core.ReadDB().QueryContext(c, "SELECT id FROM subscription WHERE status='active'")
	if err != nil {
		return nil, errors.New("读取订阅失败")
	}
	var subs []string
	defer rows.Close()
	for rows.Next() {
		var sub string
		if rows.Scan(&sub) != nil {
			return nil, errors.New("读取订阅失败")
		}
		subs = append(subs, sub)
	}
	if rows.Err() != nil {
		return nil, errors.New("读取订阅失败")
	}
	failed := false
	groups := make([]importGroup, len(files))
	matches := make([][]orchestrator.ManualSelection, len(files))
	counts := map[string]int{}
	fileIDs := map[string]int{}
	for _, f := range files {
		fileIDs[f.RemoteID]++
	}
	for _, sub := range subs {
		w, _, err := s.orch.ManualWork(c, sub)
		if err != nil {
			return nil, errors.New("订阅已变化，请重新检查范围")
		}
		gaps, err := s.manualGaps(c, sub)
		if err != nil {
			return nil, errors.New("读取缺集失败")
		}
		byID := map[string]bool{}
		for _, g := range gaps {
			byID[g.ID] = true
		}
		for i, f := range files {
			if f.IsDir || f.SizeBytes <= 0 || f.RemoteID == "" || fileIDs[f.RemoteID] != 1 || f.ProviderMeta["pickcode"] == "" {
				continue
			}
			if ep, ok := pipeline.ManualCoordinate(w, f); ok && byID[ep] {
				matches[i] = append(matches[i], orchestrator.ManualSelection{TransferID: "tr_" + randomHex(12), SubscriptionID: sub, WorkID: w.WorkID, Link: f.RemoteID, Binding: binding, Inbox: true, Files: map[string]storage.RemoteFile{ep: f}})
				counts[ep]++
			}
		}
	}
	for i, f := range files {
		g := importGroup{ID: strconv.Itoa(i + 1), Folder: f.Name, Status: "unsupported", FileCount: 1, Reason: "未能唯一对应已播缺集，文件保留在原处", ReadOnly: true}
		if f.IsDir {
			g.FileCount = 0
			g.Reason = "仅处理直属文件，未进入子目录"
		}
		// Keep evidence even when no parser candidate exists. Never retain a new
		// executable candidate for any already claimed file or non-leaf.
		if fileIDs[f.RemoteID] == 1 && pipeline.IsManualVideoLeaf(f) {
			e := &importCandidate{Binding: binding, Root: root, File: f}
			if s.cleanInboxSource(c, s.store.Runtime.ReadDB(), e) == nil {
				g.Evidence = e
				g.Assignable = true
				g.Status = "selection_required"
				g.ReadOnly = false
				g.Reason = "请指定此文件对应的作品和集数"
			}
		}
		if len(matches[i]) == 1 {
			m := matches[i][0]
			for ep := range m.Files {
				held, historyErr := s.importWorkHasHistory(c, m.WorkID)
				if counts[ep] != 1 || reviewOnly || held || historyErr != nil {
					g.Reason = "请核对已识别文件"
					if counts[ep] != 1 {
						g.Reason = "存在多个版本；选择一个已核对文件"
					}
					if g.Assignable {
						g.Evidence = &importCandidate{Binding: binding, Root: root, File: f, SubscriptionID: m.SubscriptionID, WorkID: m.WorkID, EpisodeID: ep}
						g.Status = "selection_required"
						g.ReadOnly = false
					}
					continue
				}
				// A failed or attempted automatic delivery never exposes a fresh
				// correction permit; the retained receipt is still readable.
				g.Assignable = false
				g.Evidence = nil
				candidate := &importCandidate{Binding: binding, Root: root, File: f, SubscriptionID: m.SubscriptionID, WorkID: m.WorkID, EpisodeID: ep}
				if err := s.cleanInboxSource(c, s.store.Runtime.ReadDB(), candidate); err != nil {
					failed = true
					g.Status = "failed"
					g.Reason = "原文件执行记录无法核实或已存在，未重新提交"
					continue
				}
				if _, err := s.orch.DeliverSelection(c, m); err != nil {
					failed = true
					g.Status = "failed"
					g.Reason = err.Error()
				} else {
					g.Status = "imported"
					g.Reason = "已移动文件并登记入库"
					g.Transfer = m.TransferID
				}
			}
		}
		groups[i] = g
	}
	result := map[string]any{"groups": groups}
	if failed {
		return result, errors.New("有文件入库失败，请查看分组记录")
	}
	return result, nil
}

func (s *Server) handleV6TempImportLatest(w http.ResponseWriter, r *http.Request) {
	var id string
	if s.store == nil || s.store.Runtime == nil {
		jobReadError(w)
		return
	}
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), "SELECT id FROM job_run WHERE job_kind='temp_import_run' ORDER BY rowid DESC LIMIT 1").Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		WriteJSON(w, 200, map[string]any{"runId": nil, "state": "idle"})
		return
	}
	if err != nil {
		importReadProblem(w, err)
		return
	}
	r.SetPathValue("run_id", id)
	s.handleV6TempImportRunDetail(w, r)
}

func (s *Server) readImport(w http.ResponseWriter, r *http.Request, listing bool) {
	id := r.PathValue("run_id")
	rec, err := s.loadImportRun(r.Context(), id)
	if err != nil {
		importReadProblem(w, err)
		return
	}
	counts := map[string]int{}
	filter := r.URL.Query().Get("status")
	groups := []map[string]any{}
	for _, g := range rec.Groups {
		row, err := s.projectImportGroup(r.Context(), rec, g, false)
		if err != nil {
			importReadProblem(w, err)
			return
		}
		counts[row.Status]++
		if filter == "" || filter == "all" || filter == row.Status || filter == "attention" && row.Status != "imported" {
			groups = append(groups, row.public())
		}
	}
	if listing {
		offset, _ := strconv.Atoi(r.URL.Query().Get("offset"))
		offset = max(0, min(offset, len(groups)))
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		if limit < 1 || limit > 100 {
			limit = 30
		}
		WriteJSON(w, 200, map[string]any{"items": groups[offset:min(offset+limit, len(groups))], "total": len(groups), "offset": offset, "limit": limit})
		return
	}
	WriteJSON(w, 200, map[string]any{"runId": id, "state": rec.State, "error": emptyToNil(rec.Error), "counts": counts})
}
func (s *Server) handleV6TempImportRunDetail(w http.ResponseWriter, r *http.Request) {
	s.readImport(w, r, false)
}
func (s *Server) handleV6TempImportRunGroups(w http.ResponseWriter, r *http.Request) {
	s.readImport(w, r, true)
}
