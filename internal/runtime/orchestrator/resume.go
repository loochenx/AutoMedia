package orchestrator

import (
	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

type receivePermit struct {
	Account  string                                 `json:"account"`
	Phase    string                                 `json:"phase"`
	Targets  map[string]pipeline.EpisodeOrderTarget `json:"targets"`
	Selected map[string]storage.RemoteFile          `json:"selected"`
	Verified int                                    `json:"verified"`
}

type recoveredFile struct {
	ID, Name, Path, Pickcode string
	SizeBytes                int64
}
type originalRequest struct {
	Sub, Work, Episode, Dir, CID, TaskVersion string
	Target                                    pipeline.EpisodeOrderTarget
	Files                                     map[string]recoveredFile
}

func (o *Orchestrator) original(c context.Context, order, tr, version string) (originalRequest, error) {
	var req originalRequest
	var permit, raw string
	err := o.store.Runtime.ReadDB().QueryRowContext(c, `SELECT a.trigger_ref_id,a.work_id,a.canonical_episode_id,a.updated_at,t.isolated_dir_path,t.isolated_dir_cid,t.permit_json,t.received_files_json
 FROM acquisition_order a JOIN order_transfer_link l ON l.order_id=a.id JOIN transfer_execution t ON t.id=l.transfer_id
 WHERE t.id=? AND t.updated_at=? AND t.state='unknown_remote' AND a.id=? AND a.trigger_type='subscription' AND a.status='waiting_user' AND a.failure_code='unknown_remote' AND a.active_lock_key=a.canonical_episode_id`, tr, version, order).Scan(&req.Sub, &req.Work, &req.Episode, &req.TaskVersion, &req.Dir, &req.CID, &permit, &raw)
	if err != nil {
		return req, err
	}
	var p receivePermit
	var files []recoveredFile
	w, _, err := o.ManualWork(c, req.Sub)
	if err != nil || w.WorkID != req.Work || json.Unmarshal([]byte(permit), &p) != nil || p.Verified != 1 || p.Account == "" || p.Account != o.getDelivery().AccountBinding || p.Phase != "receive" || json.Unmarshal([]byte(raw), &files) != nil {
		return req, pipeline.ErrTargetScopeChanged
	}
	req.Target = p.Targets[req.Episode]
	if req.Target.OrderID != order || req.Target.CanonicalEpisodeID != req.Episode || !o.eligibleMissingEpisode(c, req.Sub, req.Work, req.Episode) {
		return req, pipeline.ErrTargetScopeChanged
	}
	req.Files = map[string]recoveredFile{}
	for _, f := range files {
		if f.ID == "" || f.Pickcode == "" || f.SizeBytes <= 0 {
			continue
		}
		if selected, ok := p.Selected[req.Episode]; ok && (selected.Name != f.Name || selected.SizeBytes != f.SizeBytes) {
			continue
		}
		ep, ok := pipeline.ManualCoordinate(w, storage.RemoteFile{Name: f.Name})
		if ok && ep == req.Episode {
			req.Files[f.ID] = f
		}
	}
	return req, nil
}

func (o *Orchestrator) Confirmable(c context.Context, order, tr, version string) []string {
	ids := []string{}
	if !o.CanRecheck(c, tr, version) {
		return ids
	}
	if req, err := o.original(c, order, tr, version); err == nil {
		for id := range req.Files {
			ids = append(ids, id)
		}
	}
	return ids
}

// Resume only the organize phase. Claim the original order and transfer together,
// then re-read the exact file. A failed move can never re-enter receive.
func (o *Orchestrator) ConfirmFile(c context.Context, order, tr, version, taskVersion, file string) error {
	req, err := o.original(c, order, tr, version)
	f, ok := req.Files[file]
	if err != nil || !ok || taskVersion != req.TaskVersion || !o.CanRecheck(c, tr, version) {
		return pipeline.ErrTargetScopeChanged
	}
	job := ManualJob{ID: "confirm_" + resourceIDFor(order, version), Kind: "confirm_file", Input: map[string]string{"orderId": order, "transferId": tr}, Run: func(ctx context.Context) (any, error) {
		err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
			if err := requireSingleRow(tx.ExecContext(c, `UPDATE acquisition_order SET status='running',stage='organize',updated_at=? WHERE id=? AND updated_at=? AND status='waiting_user' AND failure_code='unknown_remote' AND active_lock_key=?`, time.Now().UTC().Format(time.RFC3339Nano), order, taskVersion, req.Episode)); err != nil {
				return err
			}
			return requireSingleRow(tx.ExecContext(c, `UPDATE transfer_execution SET permit_json=json_set(permit_json,'$.phase','confirm'),updated_at=? WHERE id=? AND updated_at=? AND state='unknown_remote' AND json_extract(permit_json,'$.phase')='receive'`, time.Now().UTC().Format(time.RFC3339Nano), tr, version))
		})
		if err != nil {
			return nil, errors.New("原转存记录已变化，未执行")
		}
		phase := "receive"
		defer func() {
			if phase != "done" {
				o.finishOrder(ctx, order, req.Episode, "waiting_user", "unknown_remote", "未完成原文件入库，请核对原记录")
				_ = o.store.Runtime.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
					_, err := tx.ExecContext(c, `UPDATE transfer_execution SET permit_json=json_set(permit_json,'$.phase',?,'$.verified',0),updated_at=? WHERE id=?`, phase, time.Now().UTC().Format(time.RFC3339Nano), tr)
					return err
				})
			}
		}()
		deps := o.getDelivery()
		if deps.Executor == nil {
			return nil, pipeline.ErrTargetScopeChanged
		}
		rootPin, err := deps.Executor.PinStorageRoot()
		if err != nil {
			return nil, err
		}
		defer rootPin.Close()
		if e := o.pendingVersionRestore(ctx); e != nil {
			return nil, e
		}
		w, _, err := o.ManualWork(ctx, req.Sub)
		if err != nil || w.WorkID != req.Work {
			return nil, pipeline.ErrTargetScopeChanged
		}
		if err := rootPin.CheckIdentity(); err != nil {
			return nil, err
		}
		files, err := deps.Executor.InspectOriginal(ctx, tr, req.Dir, req.CID)
		if err != nil {
			return nil, errors.New("无法核对原目录")
		}
		if err := rootPin.CheckIdentity(); err != nil {
			return nil, err
		}
		var found storage.RemoteFile
		for _, v := range files {
			if v.RemoteID == file && v.Name == f.Name && v.Path == f.Path && v.SizeBytes == f.SizeBytes && v.ProviderMeta["pickcode"] == f.Pickcode {
				found = v
			}
		}
		if found.RemoteID == "" {
			return nil, pipeline.ErrTargetScopeChanged
		}
		b := pipeline.BatchExecutionRequest{WorkCtx: w, SourceOrigin: "manual", TransferID: tr, PlayBaseURL: deps.PlayBaseURL, Targets: map[string]pipeline.EpisodeOrderTarget{req.Episode: req.Target},
			StorageRoot:         rootPin,
			StorageBindingValid: func() bool { return o.getDelivery() == deps },
			ValidateTarget: func(c context.Context, t pipeline.EpisodeOrderTarget) error {
				if !o.eligibleMissingEpisode(c, req.Sub, req.Work, req.Episode) {
					return pipeline.ErrTargetScopeChanged
				}
				return nil
			}, BeforeMove: func(context.Context) error { phase = "organize"; return nil },
			OnEpisodeDelivered: func(c context.Context, d pipeline.DeliveredEpisode) error {
				return o.persistDeliveredAsset(context.WithoutCancel(c), w.WorkID, tr, deps.AccountBinding, d)
			}}
		if base := strings.TrimRight(deps.RedirectBaseURL, "/"); base != "" {
			key, err := proxy.LoadSigningKey(deps.STRMKeyPath)
			if err != nil || deps.DriveID == "" || proxy.IsLoopbackBaseURL(base) {
				return nil, errors.New("签名材料不可用")
			}
			b.STRMURLBuilder = func(path string, file storage.RemoteFile) (string, error) {
				return proxy.BuildSTRMURL(base, path, f.Pickcode, deps.DriveID, key)
			}
		}
		err = deps.Executor.DeliverVerified(ctx, b, found)
		rootErr := rootPin.CheckIdentity()
		if rootErr == nil && o.getDelivery() != deps {
			rootErr = strm.ErrRootChanged
		}
		err = errors.Join(err, rootErr)
		if err != nil {
			if errors.Is(err, strm.ErrRootChanged) {
				if e := o.unverifyDeliveryRoot(ctx, w.WorkID, tr, deps.AccountBinding); e != nil {
					return nil, errors.Join(err, e)
				}
			}
			return nil, errors.New("原文件未能完成入库，请核对获取记录")
		}
		phase = "done"
		o.finishOrder(ctx, order, req.Episode, "succeeded", "", "已核验原文件并写入 STRM")
		err = o.store.Runtime.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
			return requireSingleRow(tx.ExecContext(c, `UPDATE transfer_execution SET state=CASE WHEN EXISTS(SELECT 1 FROM order_transfer_link l JOIN acquisition_order a ON a.id=l.order_id WHERE l.transfer_id=? AND a.status!='succeeded') THEN 'unknown_remote' ELSE 'ready' END,permit_json=json_set(permit_json,'$.phase','receive','$.verified',0),updated_at=? WHERE id=?`, tr, time.Now().UTC().Format(time.RFC3339Nano), tr))
		})
		return map[string]string{"orderId": order, "transferId": tr}, err
	}}
	return o.EnqueueManual(c, job)
}
