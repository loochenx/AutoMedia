package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/orchestrator"
)

// Evidence is durable and internal only. Old receipts without this evidence
// remain readable, but can never grant authority to move a file.
type importCandidate struct {
	Binding, Root, SubscriptionID, WorkID, EpisodeID string
	File                                             storage.RemoteFile
}
type importRunRecord struct {
	ID, State, Error, Raw, Updated, Digest string
	Groups                                 []importGroup
}
type groupActionReceipt struct {
	RunID       string                          `json:"runId"`
	GroupID     string                          `json:"groupId"`
	Phase       string                          `json:"phase"`
	TransferID  string                          `json:"transferId,omitempty"`
	Assignment  *importAssignment               `json:"assignment,omitempty"`
	PlanID      string                          `json:"planId,omitempty"`
	Destination *orchestrator.ManualDestination `json:"destination,omitempty"`
}
type groupActionRecord struct {
	ID, State, Raw, Updated, Error string
	groupActionReceipt
}
type importGroupView struct {
	importGroup
	Revision                uint64
	Job                     groupActionRecord
	WorkTitle, Kind         string
	TMDBID, Season, Episode int
	CanImport, CanRetry     bool
	CanChoose               bool
	Options                 []map[string]any
	ReceiptPath             string
	Destination             *orchestrator.ManualDestination
}

func importReadProblem(w http.ResponseWriter, err error) {
	if errors.Is(err, sql.ErrNoRows) {
		problem(w, 404, "人工入库记录不存在")
		return
	}
	problem(w, 503, "无法读取人工入库记录")
}
func (s *Server) loadImportRun(c context.Context, id string) (importRunRecord, error) {
	out := importRunRecord{ID: id}
	if s.store == nil || s.store.Runtime == nil {
		return out, errJobStoreUnavailable
	}
	err := s.store.Runtime.ReadDB().QueryRowContext(c, `SELECT payload_json,status,last_error,updated_at FROM job_run WHERE id=? AND job_kind='temp_import_run'`, id).Scan(&out.Raw, &out.State, &out.Error, &out.Updated)
	if err != nil {
		return out, err
	}
	var data struct{ Groups []importGroup }
	if err = json.Unmarshal([]byte(out.Raw), &data); err != nil {
		return out, err
	}
	out.Groups = data.Groups
	hash := sha256.Sum256([]byte(out.Raw))
	out.Digest = hex.EncodeToString(hash[:])
	return out, nil
}
func importGroupKey(run, group string) string { return opKey("import_group", run+"\x00"+group) }
func (s *Server) latestGroupAction(c context.Context, run, group string) (groupActionRecord, error) {
	out := groupActionRecord{}
	err := s.store.Runtime.ReadDB().QueryRowContext(c, `SELECT id,status,payload_json,updated_at,last_error FROM job_run WHERE job_kind='temp_import_group_action' AND dedupe_key=? ORDER BY rowid DESC LIMIT 1`, importGroupKey(run, group)).Scan(&out.ID, &out.State, &out.Raw, &out.Updated, &out.Error)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	if err = json.Unmarshal([]byte(out.Raw), &out.groupActionReceipt); err != nil {
		return out, err
	}
	if out.RunID != run || out.GroupID != group {
		return out, errors.New("group operation receipt mismatch")
	}
	return out, nil
}
func groupRevision(rec importRunRecord, g importGroup, job groupActionRecord) uint64 {
	hash := sha256.Sum256([]byte(rec.ID + "\x00" + rec.Updated + "\x00" + rec.Digest + "\x00" + g.ID + "\x00" + job.ID + "\x00" + job.Updated + "\x00" + job.Raw + "\x00" + job.State))
	return binary.BigEndian.Uint64(hash[:8]) >> 12 // exact in JavaScript Number.
}
func inboxSourceKey(e *importCandidate) string {
	hash := sha256.Sum256([]byte(e.Binding + "\x00" + strings.TrimSpace(e.File.RemoteID)))
	return "inbox:res_" + hex.EncodeToString(hash[:8])
}
func (s *Server) importWorkHasHistory(c context.Context, workID string) (bool, error) {
	var held bool
	err := s.store.Core.ReadDB().QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id=?)`, workID).Scan(&held)
	return held, err
}
func (s *Server) verifiedImportCandidate(c context.Context, e *importCandidate) (importGroupView, error) {
	var v importGroupView
	if e == nil || e.Binding == "" || e.Root == "" || e.File.RemoteID == "" || e.File.ParentID == "" || e.File.IsDir || e.File.SizeBytes <= 0 || e.File.ProviderMeta["pickcode"] == "" {
		return v, errors.New("未保留完整原文件证据")
	}
	exec, binding := s.orch.ManualProvider()
	if exec == nil || binding != e.Binding || exec.InboxPath() != e.Root {
		return v, errors.New("原账号、目录或执行器不可用")
	}
	work, _, err := s.orch.ManualWork(c, e.SubscriptionID)
	if err != nil || work.WorkID != e.WorkID {
		return v, errors.New("订阅或作品已变化")
	}
	if held, err := s.importWorkHasHistory(c, work.WorkID); err != nil || held {
		return v, errors.New("该作品需逐文件明确确认")
	}
	ep, ok := pipeline.ManualCoordinate(work, e.File)
	if !ok || ep != e.EpisodeID {
		return v, errors.New("文件无法唯一对应原生季集")
	}
	gaps, err := s.manualGaps(c, e.SubscriptionID)
	if err != nil {
		return v, err
	}
	for _, gap := range gaps {
		if gap.ID == ep {
			v.Season, v.Episode = gap.Season, gap.Episode
			v.WorkTitle, v.Kind, v.TMDBID = work.Title, work.MediaType, work.PrimaryTMDBID
			if v.TMDBID > 0 {
				destination, err := s.orch.PreviewManualDestination(c, e.SubscriptionID, e.WorkID, e.EpisodeID, e.Binding, e.File)
				if err != nil {
					return v, err
				}
				v.Destination = &destination
				return v, nil
			}
		}
	}
	return v, errors.New("目标不再是可补的已播缺集")
}

var errInboxClaim = errors.New("已有转存或移动事实，禁止重试")

type inboxQuery interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func noInboxClaim(c context.Context, q inboxQuery, e *importCandidate) error {
	return inboxClaimExcept(c, q, e, "")
}
func inboxClaimExcept(c context.Context, q inboxQuery, e *importCandidate, self string) error {
	key := inboxSourceKey(e)
	var used bool
	// A historical share/unknown request can also own this leaf. Its original
	// account may be absent; never assume a matching ID belongs to the new account.
	err := q.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM transfer_execution t WHERE t.id<>? AND (
	canonical_link_key=? OR idempotency_key=? OR substr(idempotency_key,1,length(?)+9)=?||'/history/'
	OR EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(t.received_files_json) THEN t.received_files_json ELSE '[]' END) f
	WHERE CASE WHEN f.type='object' THEN CAST(json_extract(f.value,'$.id') AS TEXT) ELSE '' END=?)))`, self, key, key, key, key, e.File.RemoteID).Scan(&used)
	if err != nil {
		return err
	}
	if used {
		return errInboxClaim
	}
	return nil
}
func (s *Server) noInboxAsset(c context.Context, e *importCandidate) error {
	return noInboxAssetFrom(c, s.store.Core.ReadDB(), e)
}
func noInboxAssetFrom(c context.Context, q inboxQuery, e *importCandidate) error {
	var exists bool
	err := q.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM media_asset WHERE provider='pan115' AND remote_id=? UNION ALL SELECT 1 FROM asset_delivery_receipt WHERE provider='pan115' AND remote_id=?)`, e.File.RemoteID, e.File.RemoteID).Scan(&exists)
	if err != nil {
		return err
	}
	if exists {
		return errInboxClaim
	}
	return nil
}
func (s *Server) cleanInboxSource(c context.Context, q inboxQuery, e *importCandidate) error {
	if err := s.noInboxAsset(c, e); err != nil {
		return err
	}
	return noInboxClaim(c, q, e)
}
func (s *Server) projectImportGroup(c context.Context, rec importRunRecord, g importGroup, detail bool) (importGroupView, error) {
	job, err := s.latestGroupAction(c, rec.ID, g.ID)
	if err != nil {
		return importGroupView{}, err
	}
	v := importGroupView{importGroup: g, Revision: groupRevision(rec, g, job), Job: job}
	if job.ID != "" {
		switch job.State {
		case "succeeded":
			v.Status = "imported"
			v.Reason = "指定文件已入库"
			v.Transfer = job.TransferID
			if g.Evidence != nil {
				var count int
				var expectedEpisode = g.Evidence.EpisodeID
				if job.Assignment != nil {
					expectedEpisode = job.Assignment.EpisodeID
				}
				err := s.store.Core.ReadDB().QueryRowContext(c, `SELECT COUNT(*),COALESCE(MAX(remote_path),'') FROM asset_delivery_receipt WHERE transfer_id=? AND episode_id=? AND provider='pan115' AND account_binding=? AND remote_id=?`, job.TransferID, expectedEpisode, g.Evidence.Binding, g.Evidence.File.RemoteID).Scan(&count, &v.ReceiptPath)
				if err != nil {
					return importGroupView{}, err
				}
				if count != 1 || v.ReceiptPath == "" {
					v.Status = "failed"
					v.Reason = "缺少对应交付回执，请核对原记录"
					v.ReceiptPath = ""
				}
			}
		case "queued", "running":
			v.Status = "queued"
			v.Reason = "指定文件处理中"
		default:
			v.Status = "failed"
			v.Reason = job.Error
			if job.TransferID != "" {
				var tr string
				e := s.store.Runtime.ReadDB().QueryRowContext(c, `SELECT id FROM transfer_execution WHERE id=?`, job.TransferID).Scan(&tr)
				if e == nil {
					v.Transfer = tr
				} else if !errors.Is(e, sql.ErrNoRows) {
					return v, e
				}
			}
		}
	}
	if detail && g.Evidence != nil && g.Status == "selection_required" && (rec.State == "succeeded" || rec.State == "failed") {
		found, err := s.verifiedImportCandidate(c, g.Evidence)
		if err == nil {
			err = s.cleanInboxSource(c, s.store.Runtime.ReadDB(), g.Evidence)
		}
		if err == nil {
			v.WorkTitle, v.Kind, v.TMDBID, v.Season, v.Episode = found.WorkTitle, found.Kind, found.TMDBID, found.Season, found.Episode
			v.Destination = found.Destination
			// The precisely identified compatibility command also binds its
			// confirmation revision to the destination witness; it cannot
			// bypass the new reviewed-plan mount fence.
			raw, _ := json.Marshal([]any{v.Revision, v.Destination})
			h := sha256.Sum256(raw)
			v.Revision = binary.BigEndian.Uint64(h[:8]) >> 12
			v.CanImport = job.ID == ""
			v.CanRetry = job.State == "failed" && job.Phase == "not_started" && job.Assignment == nil && job.Destination != nil && v.Destination != nil && *job.Destination == *v.Destination
		} else if job.ID == "" {
			v.Reason = "原账号、文件归属或缺集范围不能核实，禁止入库"
		}
	}
	if v.Job.Assignment != nil {
		a := v.Job.Assignment
		v.TMDBID, v.Season, v.Episode, v.WorkTitle, v.Kind = a.TMDB, a.Season, a.Episode, a.Title, a.Choice.Kind
	}
	if s.assignableGroup(c, rec, v) {
		v.CanChoose = true
		if v.Job.ID == "" && !v.CanImport {
			v.Reason = "文件来源已记录，请指定作品与集数"
		}
		if detail {
			options, err := s.importOptions(c)
			if err != nil {
				return importGroupView{}, err
			}
			v.Options = options
		}
	}
	// All persisted groups may be opened read-only, including old failures.
	v.ReadOnly = false
	return v, nil
}
func (v importGroupView) public() map[string]any {
	candidates := []any{}
	var selection any
	if v.TMDBID > 0 {
		category := "剧集"
		if v.Kind == "movie" {
			category = "电影"
		}
		candidates = append(candidates, map[string]any{"id": v.TMDBID, "kind": v.Kind, "title": v.WorkTitle})
		selection = map[string]any{"tmdbId": v.TMDBID, "kind": v.Kind, "title": v.WorkTitle, "category": category, "targetSeason": v.Season}
	}
	files := []any{}
	if e := v.Evidence; e != nil {
		entry := map[string]any{"fileId": v.ID, "source": map[string]any{"name": e.File.Name, "path": e.File.Path, "size": e.File.SizeBytes}, "season": v.Season, "episode": v.Episode, "status": v.Status, "sameEpisode": []any{}, "recycle": []any{}}
		if v.ReceiptPath != "" {
			entry["result"] = map[string]any{"status": "imported", "actualPath": v.ReceiptPath, "strmDone": true}
		}
		files = append(files, entry)
	}
	var retryChoice any
	if v.CanChoose && v.Job.Assignment != nil && v.Job.Phase == "not_started" {
		retryChoice = v.Job.Assignment.Choice
	}
	return map[string]any{"retryChoice": retryChoice, "groupId": v.ID, "folder": v.Folder, "query": v.Folder, "status": v.Status, "reason": v.Reason, "fileCount": v.FileCount, "readOnly": false, "revision": v.Revision, "canImport": v.CanImport, "canRetry": v.CanRetry, "canChoose": v.CanChoose, "options": v.Options, "jobId": emptyToNil(v.Job.ID), "transferId": emptyToNil(v.Transfer), "selection": selection, "files": files, "candidates": candidates}
}
func (s *Server) findImportGroup(r *http.Request) (importRunRecord, importGroupView, error) {
	rec, err := s.loadImportRun(r.Context(), r.PathValue("run_id"))
	if err != nil {
		return rec, importGroupView{}, err
	}
	for _, g := range rec.Groups {
		if g.ID == r.PathValue("group_id") {
			v, err := s.projectImportGroup(r.Context(), rec, g, true)
			return rec, v, err
		}
	}
	return rec, importGroupView{}, sql.ErrNoRows
}
func (s *Server) handleImportGroupDetail(w http.ResponseWriter, r *http.Request) {
	_, v, err := s.findImportGroup(r)
	if err != nil {
		importReadProblem(w, err)
		return
	}
	WriteJSON(w, 200, v.public())
}

type importGroupCommand struct {
	Revision  uint64 `json:"revision"`
	TMDBID    int    `json:"tmdbId"`
	Kind      string `json:"kind"`
	Season    int    `json:"season"`
	Episode   int    `json:"episode"`
	FileID    string `json:"fileId"`
	PlanToken string `json:"planToken,omitempty"`
}

func (s *Server) handleImportGroupSubmit(w http.ResponseWriter, r *http.Request) {
	s.submitImportGroup(w, r, false)
}
func (s *Server) handleImportGroupRetry(w http.ResponseWriter, r *http.Request) {
	s.submitImportGroup(w, r, true)
}
func (s *Server) submitImportGroup(w http.ResponseWriter, r *http.Request, retry bool) {
	var cmd importGroupCommand
	if !readImportCommand(w, r, &cmd) {
		return
	}
	if cmd.PlanToken != "" {
		if cmd.Revision != 0 || cmd.TMDBID != 0 || cmd.Kind != "" || cmd.Season != 0 || cmd.Episode != 0 || cmd.FileID != "" {
			problem(w, 422, "只能提交已确认计划")
			return
		}
		s.submitImportPlan(w, r, cmd.PlanToken, retry)
		return
	}
	if cmd.Revision == 0 {
		problem(w, 422, "请重新核对分组并确认指定文件")
		return
	}
	rec, v, err := s.findImportGroup(r)
	if err != nil {
		importReadProblem(w, err)
		return
	}
	if cmd.Revision != v.Revision || (retry && !v.CanRetry) || (!retry && !v.CanImport) || cmd.TMDBID != v.TMDBID || cmd.Kind != v.Kind || cmd.Season != v.Season || cmd.Episode != v.Episode || cmd.FileID != v.ID {
		problem(w, 409, "分组已变化或证据不足，请核对原记录；未提交入库")
		return
	}
	e := v.Evidence
	key := importGroupKey(rec.ID, v.ID)
	id := opKey("import_action", fmt.Sprintf("%s/%d", key, v.Revision))
	action := groupActionReceipt{RunID: rec.ID, GroupID: v.ID, Phase: "pending", TransferID: "tr_" + randomHex(12), Destination: v.Destination}
	job := orchestrator.ManualJob{ID: id, Kind: "temp_import_group_action", Key: key, Input: action, Guard: func(c context.Context, tx *sql.Tx) error {
		// CAS against original immutable receipt and last action, under the same
		// writer transaction that creates the next action. Old evidence never edits.
		var raw, updated, st string
		if err := tx.QueryRowContext(c, `SELECT payload_json,updated_at,status FROM job_run WHERE id=? AND job_kind='temp_import_run'`, rec.ID).Scan(&raw, &updated, &st); err != nil || raw != rec.Raw || updated != rec.Updated || st != rec.State {
			return errors.New("原分组已变化")
		}
		var current string
		er := tx.QueryRowContext(c, `SELECT id FROM job_run WHERE job_kind='temp_import_group_action' AND dedupe_key=? ORDER BY rowid DESC LIMIT 1`, key).Scan(&current)
		if er != nil && !errors.Is(er, sql.ErrNoRows) || current != v.Job.ID {
			return errors.New("已有分组作业")
		}
		if v.Job.ID != "" {
			var status, raw, updated string
			if err := tx.QueryRowContext(c, `SELECT status,payload_json,updated_at FROM job_run WHERE id=?`, v.Job.ID).Scan(&status, &raw, &updated); err != nil || status != v.Job.State || raw != v.Job.Raw || updated != v.Job.Updated {
				return errors.New("作业已变化")
			}
		}
		return s.cleanInboxSource(c, tx, e)
	}, Run: func(c context.Context) (any, error) {
		// Retry is legal ONLY for a positively proven local preflight rejection.
		// A crash, queue interruption or any attempted delivery is never replayable.
		found, err := s.verifiedImportCandidate(c, e)
		if err != nil {
			action.Phase = "not_started"
			return action, errors.New("本地范围核对未通过，未执行入库")
		}
		if found.Destination == nil || v.Destination == nil || *found.Destination != *v.Destination {
			action.Phase = "blocked_destination"
			return action, errors.New("目标目录或路径策略已变化；尚未移动，请重新扫描")
		}
		if err := s.cleanInboxSource(c, s.store.Runtime.ReadDB(), e); err != nil {
			action.Phase = "blocked"
			return action, errors.New("原文件已有执行记录，禁止重试")
		}
		action.Phase = "delivery_attempted"
		_, err = s.orch.DeliverSelection(c, orchestrator.ManualSelection{TransferID: action.TransferID, SubscriptionID: e.SubscriptionID, WorkID: e.WorkID, Link: e.File.RemoteID, Binding: e.Binding, Inbox: true, Files: map[string]storage.RemoteFile{e.EpisodeID: e.File}, Destination: v.Destination})
		if err != nil {
			return action, errors.New("入库未确认，请查看获取记录；禁止重复移动")
		}
		action.Phase = "delivered"
		return action, nil
	}}
	if err := s.orch.EnqueueManual(r.Context(), job); err != nil {
		problem(w, 409, "已有入库作业或范围变化，未提交；请刷新核对")
		return
	}
	WriteJSON(w, 202, map[string]any{"jobId": id, "state": "queued"})
}
