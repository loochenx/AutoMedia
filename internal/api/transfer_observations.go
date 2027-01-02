package api

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
)

type transferObservationView struct {
	Availability string  `json:"availability"`
	CheckedAt    *string `json:"checkedAt"`
	Confirmed    *string `json:"confirmed"`
	ConfirmedAt  *string `json:"confirmedAt"`
	Latest       *string `json:"latest"`
	ScopeKey     *string `json:"scopeKey"`
}

// Transfer observations are local facts. A currently configured Cookie, a
// directory name/CID, or an offline hash is not sufficient authority to query
// old transfers. The separate evidence-bound manual recheck flow still exists;
// this route must never bypass it, enumerate directories or poll task lists.
func (s *Server) transferObservation(r *http.Request, orderID, batchID string) (transferObservationView, error) {
	var id, state, workID, episodeID, mode, cid, permitJSON string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
        SELECT t.id,t.state,o.work_id,o.canonical_episode_id,t.transfer_mode,t.isolated_dir_cid,t.permit_json
        FROM transfer_execution t
        JOIN order_transfer_link l ON t.id=l.transfer_id
        JOIN acquisition_order o ON o.id=l.order_id
        WHERE l.order_id=? AND (?='' OR t.id=?)
        ORDER BY t.rowid DESC LIMIT 1
    `, orderID, batchID, batchID).Scan(&id, &state, &workID, &episodeID, &mode, &cid, &permitJSON)
	if errors.Is(err, sql.ErrNoRows) {
		return transferObservationView{Availability: "no_request"}, nil
	}
	if err != nil {
		return transferObservationView{}, err
	}

	// A durable receipt proves delivery for this specific order, not merely
	// that some file is present in a shared transfer directory. Do not infer
	// provider success or failure from a local terminal state in its absence.
	var permit struct {
		Account string `json:"account"`
	}
	permitBound := json.Unmarshal([]byte(permitJSON), &permit) == nil &&
		strings.TrimSpace(permit.Account) != "" && cid != "0" && isDigitsOnlyCID(cid) &&
		(mode == "share_receive" || mode == "offline_download")
	if permitBound && s.store.Core != nil && (state == "ready" || state == "cleaned") {
		var at string
		err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
            SELECT min(created_at) FROM asset_delivery_receipt
            WHERE work_id=? AND episode_id=? AND order_id=? AND transfer_id=?
            AND account_binding=? AND provider='pan115'
            HAVING count(*)=1
        `, workID, episodeID, orderID, id, permit.Account).Scan(&at)
		if err == nil && strings.TrimSpace(at) != "" {
			return transferObservationView{
				Availability: "resolved", Confirmed: strPtr("completed"),
				ConfirmedAt: strPtr(at), Latest: strPtr("completed"),
			}, nil
		}
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return transferObservationView{}, err
		}
	}
	if s.panCoord != nil && s.panCoord.State().Open {
		return transferObservationView{Availability: "protected", Latest: strPtr("protected")}, nil
	}
	// A raw CID or task hash does not establish a safe, single-operation
	// observation scope. Do not offer a remote-probe button in its absence.
	return transferObservationView{Availability: "unbound", Latest: strPtr("unconfirmed")}, nil
}

func (s *Server) handleV6TransferObservationsGet(w http.ResponseWriter, r *http.Request) {
	s.writeTransferObservation(w, r)
}

func (s *Server) handleV6TransferObservationsPost(w http.ResponseWriter, r *http.Request) {
	var req struct {
		ScopeKey    string `json:"scopeKey"`
		OperationID string `json:"operationId"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.ScopeKey) == "" || strings.TrimSpace(req.OperationID) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "缺少核对范围或操作标识"})
		return
	}
	// Old clients may have cached a now-invalid scope. Re-read local facts;
	// never send a provider request or replay a stale remote operation.
	s.writeTransferObservation(w, r)
}

func (s *Server) writeTransferObservation(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("id"))
	if !ok || !tc.HasOrderRow {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	view, err := s.transferObservation(r, tc.ID, "")
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取转存记录"})
		return
	}
	WriteJSON(w, http.StatusOK, view)
}
