package api

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
)

type transferObservationView struct {
	Availability string  `json:"availability"`
	CheckedAt    *string `json:"checkedAt"`
	Confirmed    *string `json:"confirmed"`
	ConfirmedAt  *string `json:"confirmedAt"`
	Latest       *string `json:"latest"`
	ScopeKey     *string `json:"scopeKey"`
}

func (s *Server) getCachedTransferObs(scopeKey string) (transferObservationView, bool) {
	s.transferObsMu.Lock()
	defer s.transferObsMu.Unlock()
	if s.transferObs == nil {
		return transferObservationView{}, false
	}
	v, ok := s.transferObs[scopeKey]
	return v, ok
}

func (s *Server) setCachedTransferObs(scopeKey string, v transferObservationView) {
	s.transferObsMu.Lock()
	defer s.transferObsMu.Unlock()
	if s.transferObs == nil {
		s.transferObs = make(map[string]transferObservationView)
	}
	if len(s.transferObs) >= 256 {
		clear(s.transferObs)
	}
	s.transferObs[scopeKey] = v
}

type linkedTransferObs struct {
	ID             string
	Mode           string
	State          string
	IsolatedDirCID string
	ProviderTaskID string
	UpdatedAt      string
}

func (s *Server) loadLatestTransferForObs(r *http.Request, orderID string) (linkedTransferObs, bool, error) {
	var tr linkedTransferObs
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT t.id, t.transfer_mode, t.state, COALESCE(t.isolated_dir_cid, ''), COALESCE(t.provider_task_id, ''), t.updated_at
		FROM transfer_execution t
		JOIN order_transfer_link l ON t.id = l.transfer_id
		WHERE l.order_id = ?
		ORDER BY t.rowid DESC
		LIMIT 1
	`, orderID).Scan(&tr.ID, &tr.Mode, &tr.State, &tr.IsolatedDirCID, &tr.ProviderTaskID, &tr.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return tr, false, nil
	}
	if err != nil {
		return tr, false, err
	}
	return tr, true, nil
}

func (s *Server) buildTransferObservationView(tr linkedTransferObs, found bool) (transferObservationView, string) {
	if !found {
		return transferObservationView{Availability: "no_request"}, ""
	}
	switch tr.State {
	case "ready", "cleaned":
		return transferObservationView{
			Availability: "resolved",
			Confirmed:    strPtr("completed"),
			ConfirmedAt:  strPtr(tr.UpdatedAt),
			Latest:       strPtr("completed"),
		}, ""
	case "failed", "cancelled":
		return transferObservationView{
			Availability: "resolved",
			Confirmed:    strPtr("failed"),
			ConfirmedAt:  strPtr(tr.UpdatedAt),
			Latest:       strPtr("failed"),
		}, ""
	}
	if s.panCoord != nil && s.panCoord.State().Open {
		return transferObservationView{
			Availability: "protected",
			Latest:       strPtr("protected"),
		}, ""
	}
	unbound := s.isShadowMode() || s.panClient == nil ||
		(tr.Mode == "offline_download" && strings.TrimSpace(tr.ProviderTaskID) == "") ||
		(tr.Mode != "offline_download" && strings.TrimSpace(tr.IsolatedDirCID) == "")
	if unbound {
		return transferObservationView{Availability: "unbound"}, ""
	}
	scopeKey := tr.ID + ":" + tr.UpdatedAt
	if cached, ok := s.getCachedTransferObs(scopeKey); ok {
		cached.Availability = "available"
		cached.ScopeKey = strPtr(scopeKey)
		return cached, scopeKey
	}
	return transferObservationView{
		Availability: "available",
		ScopeKey:     strPtr(scopeKey),
	}, scopeKey
}

func (s *Server) handleV6TransferObservationsGet(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("id"))
	if !ok || !tc.HasOrderRow {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	tr, found, err := s.loadLatestTransferForObs(r, tc.ID)
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取转存记录"})
		return
	}
	view, _ := s.buildTransferObservationView(tr, found)
	WriteJSON(w, http.StatusOK, view)
}

func (s *Server) handleV6TransferObservationsPost(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	var req struct {
		ScopeKey    string `json:"scopeKey"`
		OperationID string `json:"operationId"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "核对参数无效"})
		return
	}
	reqScope := strings.TrimSpace(req.ScopeKey)
	reqOp := strings.TrimSpace(req.OperationID)
	if reqScope == "" || reqOp == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "缺少核对范围或操作标识"})
		return
	}
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("id"))
	if !ok || !tc.HasOrderRow {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	tr, found, err := s.loadLatestTransferForObs(r, tc.ID)
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取转存记录"})
		return
	}
	view, curScope := s.buildTransferObservationView(tr, found)
	if view.Availability != "available" {
		WriteJSON(w, http.StatusOK, view)
		return
	}
	if reqScope != curScope {
		WriteJSON(w, http.StatusOK, transferObservationView{
			Availability: "available",
			Latest:       strPtr("changed"),
			ScopeKey:     strPtr(curScope),
		})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	out := transferObservationView{
		Availability: "available",
		CheckedAt:    strPtr(now),
		ScopeKey:     strPtr(curScope),
	}
	if tr.Mode == "offline_download" {
		_, done, pErr := s.panClient.PollOffline(r.Context(), tr.ProviderTaskID)
		switch {
		case errors.Is(pErr, pan115.ErrRiskControl), errors.Is(pErr, pan115.ErrCircuitOpen):
			out.Availability = "protected"
			out.Latest = strPtr("protected")
		case pErr != nil:
			out.Latest = strPtr("unavailable")
		case done:
			out.Latest = strPtr("completed")
			out.Confirmed = strPtr("completed")
			out.ConfirmedAt = strPtr(now)
		default:
			out.Latest = strPtr("processing")
			out.Confirmed = strPtr("processing")
			out.ConfirmedAt = strPtr(now)
		}
	} else {
		files, lErr := s.panClient.ListRecursive(r.Context(), tr.IsolatedDirCID)
		switch {
		case errors.Is(lErr, pan115.ErrRiskControl), errors.Is(lErr, pan115.ErrCircuitOpen):
			out.Availability = "protected"
			out.Latest = strPtr("protected")
		case lErr != nil:
			out.Latest = strPtr("unavailable")
		case len(files) > 0:
			out.Latest = strPtr("completed")
			out.Confirmed = strPtr("completed")
			out.ConfirmedAt = strPtr(now)
		default:
			out.Latest = strPtr("unconfirmed")
		}
	}
	if out.Availability == "available" {
		s.setCachedTransferObs(curScope, out)
	}
	WriteJSON(w, http.StatusOK, out)
}
