package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/orchestrator"
)

type importChoice struct {
	Subscription string `json:"subscriptionId"`
	Kind         string `json:"kind"`
	TMDB         int    `json:"tmdbId"`
	Season       int    `json:"season"`
	Episode      int    `json:"episode"`
}
type importAssignment struct {
	Choice                              importChoice `json:"choice"`
	Work, EpisodeID, Fingerprint, Title string
	TMDB, Season, Episode               int
	Destination                         orchestrator.ManualDestination
}

func sameImportIdentity(a, b importAssignment) bool {
	a.Destination = orchestrator.ManualDestination{}
	b.Destination = orchestrator.ManualDestination{}
	return a == b
}

type importCoreReader interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func (s *Server) importAssignment(c context.Context, choice importChoice) (importAssignment, error) {
	return importAssignmentFrom(c, s.store.Core.ReadDB(), choice)
}
func importAssignmentFrom(c context.Context, db importCoreReader, choice importChoice) (importAssignment, error) {
	v := importAssignment{Choice: choice}
	if choice.Subscription == "" || choice.TMDB <= 0 || (choice.Kind != "tv" && choice.Kind != "movie") || choice.Season < 0 || choice.Episode < 0 || (choice.Kind == "tv" && choice.Episode == 0) || (choice.Kind == "movie" && (choice.Season != 0 || choice.Episode != 0)) {
		return v, errors.New("无效作品或集数")
	}
	// Exact primary coordinates or a single already-confirmed finite redirect.
	// A name, season offset, or sibling TMDB entry is not a mapping.
	var raw, updated, scope, policy, aID, anchorState, anchorRev, redirectID, redirectUpdated, air, st string
	q := `SELECT w.id,w.title,w.primary_tmdb_id,e.id,e.season_number,e.episode_number,w.updated_at,s.created_at,COALESCE(CAST(s.season_number AS TEXT),''),s.quality_policy_json, e.air_date, s.status,
		COALESCE(a.id,''),COALESCE(a.state,''),COALESCE(CAST(a.revision AS TEXT),''),COALESCE(r.id,''),COALESCE(r.updated_at,'')
	FROM subscription s JOIN media_work w ON w.id=s.work_id JOIN media_episode e ON e.work_id=w.id
	LEFT JOIN work_external_anchor a ON a.primary_work_id=w.id AND a.provider='tmdb_alias' AND a.external_id=? AND a.state='active'
	LEFT JOIN episode_redirect r ON r.anchor_id=a.id AND r.alias_provider='tmdb_alias' AND r.alias_external_id=a.external_id AND r.alias_season=? AND r.alias_episode=? AND r.canonical_episode_id=e.id AND r.state='active'
	WHERE s.id=? AND s.status='active' AND w.media_type=? AND (
	 (w.primary_tmdb_id=? AND e.season_number=? AND e.episode_number=? AND a.id IS NULL) OR
	 (w.primary_tmdb_id<>? AND r.id IS NOT NULL))
	AND (w.media_type='movie' OR (` + pipeline.MatchesScopeSQL + `))
	AND ` + pipeline.ValidAirDateSQL + ` AND e.air_date<=? AND NOT ` + pipeline.HistoricalHoldSQL + ``
	rows, err := db.QueryContext(c, q, fmt.Sprint(choice.TMDB), choice.Season, choice.Episode, choice.Subscription, choice.Kind, choice.TMDB, choice.Season, choice.Episode, choice.TMDB, pipeline.SubscriptionToday())
	if err != nil {
		return v, err
	}
	defer rows.Close()
	if !rows.Next() {
		return v, errors.New("目标不是已确认编号的订阅已播集")
	}
	if err = rows.Scan(&v.Work, &v.Title, &v.TMDB, &v.EpisodeID, &v.Season, &v.Episode, &updated, &raw, &scope, &policy, &air, &st, &aID, &anchorState, &anchorRev, &redirectID, &redirectUpdated); err != nil {
		return v, err
	}
	if rows.Next() || rows.Err() != nil {
		return v, errors.New("编号有歧义")
	}
	// Frozen business evidence is checked again immediately before the move.
	b, _ := json.Marshal([]any{choice, v.Work, v.EpisodeID, v.TMDB, v.Season, v.Episode, v.Title, updated, raw, scope, policy, air, st, aID, anchorState, anchorRev, redirectID, redirectUpdated})
	h := sha256.Sum256(b)
	v.Fingerprint = hex.EncodeToString(h[:])
	return v, nil
}
func (s *Server) assignableGroup(c context.Context, rec importRunRecord, v importGroupView) bool {
	e := v.Evidence
	if !v.Assignable || e == nil || !pipeline.IsManualVideoLeaf(e.File) || e.Binding == "" || e.Root == "" || (rec.State != "succeeded" && rec.State != "failed") || (v.Job.ID != "" && !(v.Job.State == "failed" && v.Job.Phase == "not_started")) {
		return false
	}
	ex, binding := s.orch.ManualProvider()
	return ex != nil && binding == e.Binding && ex.InboxPath() == e.Root && s.cleanInboxSource(c, s.store.Runtime.ReadDB(), e) == nil
}
func (s *Server) importOptions(c context.Context) ([]map[string]any, error) {
	rows, err := s.store.Core.ReadDB().QueryContext(c, `SELECT s.id,w.title,w.media_type,w.primary_tmdb_id,COALESCE(s.season_number,0) FROM subscription s JOIN media_work w ON w.id=s.work_id WHERE s.status='active' ORDER BY w.title,s.id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	res := []map[string]any{}
	for rows.Next() {
		var id, title, kind string
		var tmdb, season int
		if err = rows.Scan(&id, &title, &kind, &tmdb, &season); err != nil {
			return nil, err
		}
		res = append(res, map[string]any{"subscriptionId": id, "title": title, "kind": kind, "tmdbId": tmdb, "season": season})
	}
	return res, rows.Err()
}
func planActor(r *http.Request) string {
	p := consolePrincipal(r)
	// Never persist session tokens. Bind to session and principal.
	h := sha256.Sum256([]byte(p.Username + "\x00" + p.Token))
	return hex.EncodeToString(h[:])
}
func planKey(token string) string { h := sha256.Sum256([]byte(token)); return hex.EncodeToString(h[:]) }

type planRequest struct {
	importChoice
	Revision uint64 `json:"revision"`
	FileID   string `json:"fileId"`
	Retry    bool   `json:"retry"`
}

func (s *Server) handleImportGroupPlan(w http.ResponseWriter, r *http.Request) {
	var p planRequest
	if !readImportCommand(w, r, &p) {
		return
	}
	rec, v, err := s.findImportGroup(r)
	if err != nil {
		importReadProblem(w, err)
		return
	}
	retry := v.Job.ID != ""
	if p.Revision != v.Revision || p.FileID != v.ID || p.Retry != retry || !s.assignableGroup(r.Context(), rec, v) {
		problem(w, 409, "文件证据或分组状态已变化")
		return
	}
	a, err := s.importAssignment(r.Context(), p.importChoice)
	if err != nil || !s.assignmentGap(r.Context(), a) {
		problem(w, 409, "作品、编号、库存或任务范围未核实")
		return
	}
	a.Destination, err = s.orch.PreviewManualDestination(r.Context(), a.Choice.Subscription, a.Work, a.EpisodeID, v.Evidence.Binding, v.Evidence.File)
	if err != nil {
		problem(w, 409, "目标目录或待核实操作未通过检查")
		return
	}
	// Retry only the very same frozen decision; no changing target on a failed action.
	if retry && (v.Job.Assignment == nil || *v.Job.Assignment != a) {
		problem(w, 409, "只能重试原确认的目标")
		return
	}
	token := "ip_" + randomHex(24)
	expires := time.Now().Add(10 * time.Minute).Unix()
	raw, _ := json.Marshal(a)
	err = s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(c, `DELETE FROM manual_import_plan WHERE job_id='' AND expires_at<=?`, time.Now().Unix()); err != nil {
			return err
		}
		_, err := tx.ExecContext(c, `INSERT INTO manual_import_plan(id,actor,run_id,group_id,revision,choice_json,digest,expires_at,retry) VALUES(?,?,?,?,?,?,?,?,?)`, planKey(token), planActor(r), rec.ID, v.ID, v.Revision, string(raw), rec.Digest, expires, p.Retry)
		return err
	})
	if err != nil {
		problem(w, 503, "无法登记确认计划")
		return
	}
	WriteJSON(w, 200, map[string]any{"planToken": token, "expiresAt": expires, "fileName": v.Evidence.File.Name, "targetTitle": a.Title, "tmdbId": a.TMDB, "season": a.Season, "episode": a.Episode})
}
func (s *Server) assignmentGap(c context.Context, a importAssignment) bool {
	gaps, err := s.manualGaps(c, a.Choice.Subscription)
	if err != nil {
		return false
	}
	for _, g := range gaps {
		if g.ID == a.EpisodeID {
			return true
		}
	}
	return false
}
func (s *Server) submitImportPlan(w http.ResponseWriter, r *http.Request, token string, retry bool) {
	var run, group, actor, raw, digest, jobID string
	var revision uint64
	var expires int64
	var retrySaved bool
	key := planKey(token)
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT run_id,group_id,actor,revision,choice_json,digest,expires_at,retry,job_id FROM manual_import_plan WHERE id=?`, key).Scan(&run, &group, &actor, &revision, &raw, &digest, &expires, &retrySaved, &jobID)
	if err != nil || run != r.PathValue("run_id") || group != r.PathValue("group_id") || actor != planActor(r) || retrySaved != retry {
		problem(w, 409, "确认计划不存在或不适用")
		return
	}
	replay := func() bool {
		var id, state string
		if e := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT p.job_id,j.status FROM manual_import_plan p JOIN job_run j ON j.id=p.job_id WHERE p.id=?`, key).Scan(&id, &state); e == nil {
			WriteJSON(w, 202, map[string]any{"jobId": id, "state": state})
			return true
		}
		return false
	}
	if jobID != "" {
		if !replay() {
			problem(w, 503, "无法读取原入库作业")
		}
		return
	}
	if time.Now().Unix() >= expires {
		problem(w, 409, "确认计划已过期，请重新核对")
		return
	}
	rec, v, err := s.findImportGroup(r)
	if err != nil {
		importReadProblem(w, err)
		return
	}
	var a importAssignment
	if json.Unmarshal([]byte(raw), &a) != nil || v.Revision != revision || rec.Digest != digest || !s.assignableGroup(r.Context(), rec, v) || (v.Job.ID != "") != retry {
		if !replay() {
			problem(w, 409, "原分组已变化")
		}
		return
	}
	verify := func(c context.Context) error {
		current, err := s.importAssignment(c, a.Choice)
		if err != nil || !sameImportIdentity(current, a) {
			return errors.New("编号映射或订阅范围已变化")
		}
		ex, binding := s.orch.ManualProvider()
		if ex == nil || binding != v.Evidence.Binding || ex.InboxPath() != v.Evidence.Root {
			return errors.New("原账号或目录已变化")
		}
		return nil
	}
	e := v.Evidence
	verifyDestination := func(c context.Context) error {
		current, err := s.orch.PreviewManualDestination(c, a.Choice.Subscription, a.Work, a.EpisodeID, e.Binding, e.File)
		if err != nil || current != a.Destination {
			return errors.New("目标媒体目录、路径策略或待核实操作已变化")
		}
		return nil
	}
	if verify(r.Context()) != nil || !s.assignmentGap(r.Context(), a) || verifyDestination(r.Context()) != nil {
		if !replay() {
			problem(w, 409, "目标或文件范围发生变化")
		}
		return
	}
	id := opKey("import_action", key)
	action := groupActionReceipt{RunID: run, GroupID: group, Phase: "pending", TransferID: "tr_" + randomHex(12), Assignment: &a, PlanID: key}
	cas := func(c context.Context, tx *sql.Tx) error {
		var oldRaw, updated, state, current string
		if err := tx.QueryRowContext(c, `SELECT payload_json,updated_at,status FROM job_run WHERE id=? AND job_kind='temp_import_run'`, run).Scan(&oldRaw, &updated, &state); err != nil || oldRaw != rec.Raw || updated != rec.Updated || state != rec.State {
			return errors.New("分组已变化")
		}
		er := tx.QueryRowContext(c, `SELECT id FROM job_run WHERE job_kind='temp_import_group_action' AND dedupe_key=? ORDER BY rowid DESC LIMIT 1`, importGroupKey(run, group)).Scan(&current)
		if er != nil && !errors.Is(er, sql.ErrNoRows) || current != v.Job.ID {
			return errors.New("分组已有作业")
		}
		if retry {
			if err := tx.QueryRowContext(c, `SELECT payload_json,status,updated_at FROM job_run WHERE id=?`, current).Scan(&oldRaw, &state, &updated); err != nil || oldRaw != v.Job.Raw || state != v.Job.State || updated != v.Job.Updated {
				return errors.New("原作业已变化")
			}
		}
		if err := s.cleanInboxSource(c, tx, e); err != nil {
			return err
		}
		result, err := tx.ExecContext(c, `UPDATE manual_import_plan SET job_id=? WHERE id=? AND job_id='' AND expires_at>?`, id, key, time.Now().Unix())
		if err != nil {
			return err
		}
		n, err := result.RowsAffected()
		if err != nil || n != 1 {
			return errors.New("确认计划已消费或过期")
		}
		return nil
	}
	job := orchestrator.ManualJob{ID: id, Kind: "temp_import_group_action", Key: importGroupKey(run, group), Input: action, Guard: cas, Run: func(c context.Context) (any, error) {
		if verify(c) != nil || !s.assignmentGap(c, a) {
			action.Phase = "not_started"
			return action, errors.New("本地预检未通过，尚未执行")
		}
		if err := verifyDestination(c); err != nil {
			action.Phase = "blocked_destination"
			return action, errors.New("目标媒体目录或待核实操作已变化；尚未移动，请重新扫描")
		}
		if err := s.cleanInboxSource(c, s.store.Runtime.ReadDB(), e); err != nil {
			action.Phase = "blocked"
			return action, errors.New("原文件已有执行事实，禁止重试")
		}
		// Durable attempted boundary, before any delivery work. An interruption
		// cannot turn into a retryable not_started.
		action.Phase = "delivery_attempted"
		b, _ := json.Marshal(action)
		if err := s.store.Runtime.Write(c, func(c context.Context, tx *sql.Tx) error {
			res, err := tx.ExecContext(c, `UPDATE job_run SET payload_json=? WHERE id=? AND status='running'`, string(b), id)
			if err != nil {
				return err
			}
			n, err := res.RowsAffected()
			if err != nil || n != 1 {
				return errors.New("原作业已变化")
			}
			return nil
		}); err != nil {
			return action, err
		}
		_, err := s.orch.DeliverSelection(c, orchestrator.ManualSelection{TransferID: action.TransferID, SubscriptionID: a.Choice.Subscription, WorkID: a.Work, Link: e.File.RemoteID, Binding: e.Binding, Inbox: true, Files: map[string]storage.RemoteFile{a.EpisodeID: e.File}, Destination: &a.Destination, ReceiptGuard: func(c context.Context, tx *sql.Tx) error {
			current, err := importAssignmentFrom(c, tx, a.Choice)
			if err != nil || !sameImportIdentity(current, a) {
				return errors.New("编号资料在交付期间变化")
			}
			return noInboxAssetFrom(c, tx, e)
		}, Decision: &pipeline.ManualDecision{EpisodeID: a.EpisodeID, Validate: func(c context.Context) error {
			if err := verify(c); err != nil {
				return err
			}
			if err := s.noInboxAsset(c, e); err != nil {
				return err
			}
			return inboxClaimExcept(c, s.store.Runtime.ReadDB(), e, action.TransferID)
		}}})
		if err != nil {
			return action, errors.New("入库未确认，请查看获取记录；禁止重复移动")
		}
		action.Phase = "delivered"
		return action, nil
	}}
	if err = s.orch.EnqueueManual(r.Context(), job); err != nil {
		if !replay() {
			problem(w, 409, "已有入库作业或确认计划已变化")
		}
		return
	}
	if !replay() {
		problem(w, 503, "已受理，请查看任务中心")
	}
}

func readImportCommand(w http.ResponseWriter, r *http.Request, p any) bool {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192))
	d.DisallowUnknownFields()
	if d.Decode(p) != nil || d.Decode(new(any)) != io.EOF {
		problem(w, 422, "请重新核对并确认指定文件")
		return false
	}
	return true
}

// Decision inbox projects the latest witnessed run, not immutable historical
// bookmarks. Its SQL snapshot includes the last action and file-claim ledger.
// No provider lookup is performed merely to render a pending decision.
func (s *Server) importInbox(c context.Context, tx *sql.Tx) ([]map[string]any, error) {
	ex, binding := s.orch.ManualProvider()
	if ex == nil || binding == "" {
		return nil, nil
	}
	var run, raw, updated, state string
	err := tx.QueryRowContext(c, `SELECT id,payload_json,updated_at,status FROM job_run WHERE job_kind='temp_import_run' ORDER BY rowid DESC LIMIT 1`).Scan(&run, &raw, &updated, &state)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if state != "succeeded" && state != "failed" {
		return nil, nil
	}
	var r struct{ Groups []importGroup }
	if err = json.Unmarshal([]byte(raw), &r); err != nil {
		return nil, err
	}
	items := []map[string]any{}
	for _, g := range r.Groups {
		e := g.Evidence
		if !g.Assignable || e == nil || !pipeline.IsManualVideoLeaf(e.File) || e.Binding != binding || e.Root != ex.InboxPath() {
			continue
		}
		// A source claim (even terminal or uncertain) is not an unassigned leaf.
		if err = s.cleanInboxSource(c, tx, e); err != nil {
			if errors.Is(err, errInboxClaim) {
				continue
			}
			return nil, err
		}
		var st, payload, changed string
		err = tx.QueryRowContext(c, `SELECT status,payload_json,updated_at FROM job_run WHERE job_kind='temp_import_group_action' AND dedupe_key=? ORDER BY rowid DESC LIMIT 1`, importGroupKey(run, g.ID)).Scan(&st, &payload, &changed)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
		if err == nil {
			var receipt groupActionReceipt
			if st != "failed" || json.Unmarshal([]byte(payload), &receipt) != nil || receipt.Phase != "not_started" {
				continue
			}
		} else {
			changed = updated
		}
		items = append(items, map[string]any{"id": "import:" + run + ":" + g.ID, "kind": "import", "ownerId": run, "itemId": g.ID, "title": g.Folder, "reason": "selection_required", "updatedAt": changed, "fileEvidence": nil, "transferReview": nil})
	}
	return items, nil
}
