package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"automedia/internal/settings"
)

// These reference-only records live in app_config. No worker reads this
// section. Recreating one is NOT evidence of current TG membership, permission
// to poll a feed, or an equivalent Go schedule. No create/enable endpoints.
const disabledRecoverySection = "v6_manual_disabled_items_v1"

var recoveryID = regexp.MustCompile("^[0-9a-f]{64}$")
var recoveryGroups = map[string]bool{"telegram_channels": true, "external_sources": true, "operation_schedule": true, "inventory_schedule": true}

type disabledRecoveryDTO struct {
	ID              string `json:"id"`
	Group           string `json:"group"`
	Title           string `json:"title"`
	EditVersion     int    `json:"editVersion"`
	Cron            string `json:"cron,omitempty"`
	Zone            string `json:"zone,omitempty"`
	IntervalSeconds int    `json:"intervalSeconds,omitempty"`
}

func recoveryText(s string, max int) bool {
	return strings.TrimSpace(s) != "" && utf8.RuneCountInString(s) <= max && strings.IndexFunc(s, unicode.IsControl) == -1
}
func decodeRecovery(id, raw string) (disabledRecoveryDTO, bool) {
	// Only documented display fields ever reach clients. Private origin, peer,
	// reference, bundle fingerprints, config and account info are not DTO fields.
	var r struct {
		Group, Title, Provenance, Cron, Zone string
		Enabled                              *bool
		EditVersion, IntervalSeconds         int
	}
	if json.Unmarshal([]byte(raw), &r) != nil || !recoveryID.MatchString(id) || !recoveryGroups[r.Group] || r.Provenance != "manual-v6-recreation" || r.Enabled == nil || *r.Enabled || r.EditVersion < 1 || !recoveryText(r.Title, 240) {
		return disabledRecoveryDTO{}, false
	}
	d := disabledRecoveryDTO{ID: id, Group: r.Group, Title: r.Title, EditVersion: r.EditVersion}
	if r.Group == "operation_schedule" {
		if !recoveryText(r.Cron, 100) || !recoveryText(r.Zone, 80) {
			return disabledRecoveryDTO{}, false
		}
		d.Cron = r.Cron
		d.Zone = r.Zone
	}
	if r.Group == "inventory_schedule" {
		if r.IntervalSeconds < 1 {
			return disabledRecoveryDTO{}, false
		}
		d.IntervalSeconds = r.IntervalSeconds
	}
	return d, true
}
func (s *Server) registerDisabledRecovery() {
	s.mux.HandleFunc("GET /api/v1/config/disabled-recovery/{group}", s.withV6Auth(s.listDisabledRecovery))
	s.mux.HandleFunc("PATCH /api/v1/config/disabled-recovery/{group}/{id}", s.withV6Auth(s.renameDisabledRecovery))
	s.mux.HandleFunc("DELETE /api/v1/config/disabled-recovery/{group}/{id}", s.withV6Auth(s.deleteDisabledRecovery))
}
func recoveryFailure(w http.ResponseWriter, code int, detail string) {
	WriteJSON(w, code, map[string]string{"detail": detail})
}
func (s *Server) listDisabledRecovery(w http.ResponseWriter, r *http.Request) {
	g := r.PathValue("group")
	if !recoveryGroups[g] {
		recoveryFailure(w, 404, "此分类不存在")
		return
	}
	if s.store == nil || s.store.Core == nil {
		recoveryFailure(w, 503, "暂时无法读取停用配置")
		return
	}
	rows, e := s.store.Core.ReadDB().QueryContext(r.Context(), "SELECT key,value_json FROM app_config WHERE section=? ORDER BY key", disabledRecoverySection)
	if e != nil {
		recoveryFailure(w, 503, "暂时无法读取停用配置")
		return
	}
	defer rows.Close()
	out := []disabledRecoveryDTO{}
	for rows.Next() {
		var k, v string
		if rows.Scan(&k, &v) != nil {
			recoveryFailure(w, 503, "停用配置无法读取")
			return
		}
		d, ok := decodeRecovery(k, v)
		if !ok {
			recoveryFailure(w, 503, "停用配置需要核对")
			return
		}
		if d.Group == g {
			out = append(out, d)
		}
	}
	if rows.Err() != nil {
		recoveryFailure(w, 503, "停用配置无法读取")
		return
	}
	WriteJSON(w, 200, out)
}
func (s *Server) renameDisabledRecovery(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil || s.isShadowMode() {
		recoveryFailure(w, 409, "当前不可修改")
		return
	}
	id, g := r.PathValue("id"), r.PathValue("group")
	if !recoveryID.MatchString(id) || !recoveryGroups[g] {
		recoveryFailure(w, 404, "此配置不存在")
		return
	}
	var req struct {
		Title       string `json:"title"`
		EditVersion int    `json:"editVersion"`
	}
	raw, e := io.ReadAll(http.MaxBytesReader(w, r.Body, 2048))
	if e != nil {
		recoveryFailure(w, 400, "名称或版本无效")
		return
	}
	fields, e := settings.ParseObject(raw)
	if e != nil || len(fields) != 2 || fields["title"] == nil || fields["editVersion"] == nil {
		recoveryFailure(w, 400, "名称或版本无效")
		return
	}
	dec := json.NewDecoder(strings.NewReader(string(raw)))
	dec.DisallowUnknownFields()
	if dec.Decode(&req) != nil || dec.Decode(new(any)) != io.EOF || !recoveryText(req.Title, 240) || req.EditVersion < 1 {
		recoveryFailure(w, 400, "名称或版本无效")
		return
	}
	req.Title = strings.TrimSpace(req.Title)
	var d disabledRecoveryDTO
	stale := errors.New("stale")
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		var raw string
		if e := tx.QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section=? AND key=?", disabledRecoverySection, id).Scan(&raw); e != nil {
			return e
		}
		var ok bool
		d, ok = decodeRecovery(id, raw)
		if !ok || d.Group != g {
			return sql.ErrNoRows
		}
		if d.EditVersion != req.EditVersion {
			return stale
		}
		if d.Title == req.Title {
			return nil
		}
		d.Title = req.Title
		d.EditVersion++
		q, e := tx.ExecContext(ctx, `UPDATE app_config SET value_json=json_set(value_json,'$.title',?,'$.editVersion',?), updated_at=? WHERE section=? AND key=? AND value_json=?`, d.Title, d.EditVersion, time.Now().UTC().Format(time.RFC3339Nano), disabledRecoverySection, id, raw)
		if e != nil {
			return e
		}
		n, e := q.RowsAffected()
		if e != nil || n != 1 {
			return stale
		}
		return nil
	})
	if errors.Is(err, sql.ErrNoRows) {
		recoveryFailure(w, 404, "此配置不存在")
		return
	}
	if errors.Is(err, stale) {
		recoveryFailure(w, 409, "名称已变更，请刷新后重试")
		return
	}
	if err != nil {
		recoveryFailure(w, 503, "未能保存名称")
		return
	}
	WriteJSON(w, 200, d)
}

func (s *Server) deleteDisabledRecovery(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil || s.isShadowMode() {
		recoveryFailure(w, 409, "当前不可删除")
		return
	}
	id, g := r.PathValue("id"), r.PathValue("group")
	if !recoveryID.MatchString(id) || !recoveryGroups[g] {
		recoveryFailure(w, 404, "此配置不存在")
		return
	}
	hasVersion := false
	expectedVersion := 0
	if rawVer := strings.TrimSpace(r.URL.Query().Get("editVersion")); rawVer != "" {
		v, err := strconv.Atoi(rawVer)
		if err != nil || v < 1 {
			recoveryFailure(w, 400, "版本无效")
			return
		}
		hasVersion = true
		expectedVersion = v
	}
	stale := errors.New("stale")
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		var raw string
		if e := tx.QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section=? AND key=?", disabledRecoverySection, id).Scan(&raw); e != nil {
			return e
		}
		d, ok := decodeRecovery(id, raw)
		if !ok || d.Group != g {
			return sql.ErrNoRows
		}
		if hasVersion && d.EditVersion != expectedVersion {
			return stale
		}
		res, e := tx.ExecContext(ctx, "DELETE FROM app_config WHERE section=? AND key=? AND value_json=?", disabledRecoverySection, id, raw)
		if e != nil {
			return e
		}
		if n, rErr := res.RowsAffected(); rErr != nil || n != 1 {
			return stale
		}
		return nil
	})
	if errors.Is(err, sql.ErrNoRows) {
		recoveryFailure(w, 404, "此配置不存在")
		return
	}
	if errors.Is(err, stale) {
		recoveryFailure(w, 409, "配置已变更，请刷新后重试")
		return
	}
	if err != nil {
		recoveryFailure(w, 503, "未能删除配置")
		return
	}
	WriteJSON(w, 200, map[string]any{"deleted": true, "id": id, "group": g})
}
