package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"automedia/internal/adapter/feedsource"
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/strm"
	"automedia/internal/proxy"
	"automedia/internal/runtime/orchestrator"
)

type persistedExternalSource struct {
	ID               string `json:"id"`
	Name             string `json:"name"`
	Kind             string `json:"kind"`
	Address          string `json:"address"`
	Token            string `json:"token,omitempty"`
	Enabled          bool   `json:"enabled"`
	EnclosureEnabled bool   `json:"enclosureEnabled"`
	EnclosurePath    string `json:"enclosurePath,omitempty"`
	ResourceCount    int    `json:"resourceCount"`
	LastCheckedAt    string `json:"lastCheckedAt,omitempty"`
	LastSuccessAt    string `json:"lastSuccessAt,omitempty"`
	LastResultCount  int    `json:"lastResultCount"`
	UnsupportedCount int    `json:"unsupportedCount"`
	NextRunAt        string `json:"nextRunAt,omitempty"`
	ErrorCode        string `json:"errorCode,omitempty"`
	CreatedAt        string `json:"createdAt"`
	UpdatedAt        string `json:"updatedAt"`
}

var validEnclosurePathRe = regexp.MustCompile(`^/[A-Za-z0-9_~.-]+(?:/[A-Za-z0-9_~.-]+)*$`)

func (s *Server) registerV6IntegrationRoutes() {
	// Account update
	s.mux.HandleFunc("POST /api/v1/auth/account", s.withV6Auth(s.handleV6AuthAccountUpdate))

	// 115 Drives management & shadow-guarded mutations
	s.mux.HandleFunc("GET /api/v1/drives/115/folders", s.withV6Auth(s.handleV6Drive115Folders))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/token", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 扫码登录")))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/status", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 扫码状态查询")))
	s.mux.HandleFunc("GET /api/v1/drives/115/qrcode/image", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 二维码获取")))
	s.mux.HandleFunc("POST /api/v1/drives/115/qrcode/cookie", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 凭证写入")))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/test", s.withV6Auth(s.handleV6DriveTest))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/capabilities/check", s.withV6Auth(s.handleV6DriveCapabilitiesCheck))
	s.mux.HandleFunc("POST /api/v1/drives/{drive_id}/transfer-test", s.withV6Auth(s.handleV6Drive115ShadowBlocked("115 实盘转存测试")))
	s.mux.HandleFunc("DELETE /api/v1/drives/{drive_id}", s.withV6Auth(s.handleV6Drive115ShadowBlocked("删除 115 网盘账号")))

	// External Sources (Torznab / RSS)
	s.mux.HandleFunc("GET /api/v1/external-sources", s.withV6Auth(s.handleV6ExternalSourcesList))
	s.mux.HandleFunc("POST /api/v1/external-sources", s.withV6Auth(s.handleV6ExternalSourceCreate))
	s.mux.HandleFunc("POST /api/v1/external-sources/test", s.withV6Auth(s.handleV6ExternalSourceTestDraft))
	s.mux.HandleFunc("PATCH /api/v1/external-sources/{source_id}", s.withV6Auth(s.handleV6ExternalSourcePatch))
	s.mux.HandleFunc("DELETE /api/v1/external-sources/{source_id}", s.withV6Auth(s.handleV6ExternalSourceDelete))
	s.mux.HandleFunc("POST /api/v1/external-sources/{source_id}/test", s.withV6Auth(s.handleV6ExternalSourceTestSaved))

	// Player Subscriptions
	s.mux.HandleFunc("GET /api/v1/player-subscriptions", s.withV6Auth(s.handleV6PlayerSubscriptionsGet))
	s.mux.HandleFunc("PUT /api/v1/player-subscriptions", s.withV6Auth(s.handleV6PlayerSubscriptionsPut))
	s.mux.HandleFunc("DELETE /api/v1/player-subscriptions/sessions", s.withV6Auth(s.handleV6PlayerSubscriptionsRevoke))
	s.mux.HandleFunc("GET /api/v1/player-subscriptions/devices", s.withV6Auth(s.handlePlayerDevices))
	s.mux.HandleFunc("POST /api/v1/player-subscriptions/devices", s.withV6Auth(s.handlePlayerDeviceCreate))
	s.mux.HandleFunc("POST /api/v1/player-subscriptions/devices/{id}/rotate", s.withV6Auth(s.handlePlayerDeviceRotate))
	s.mux.HandleFunc("DELETE /api/v1/player-subscriptions/devices/{id}", s.withV6Auth(s.handlePlayerDeviceRevoke))
	s.mux.HandleFunc("POST /api/v1/login/access-token", s.handlePlayerLogin)
	s.mux.HandleFunc("GET /api/v1/subscribe/user/{username}", s.handlePlayerList)
	s.mux.HandleFunc("POST /api/v1/subscribe/{$}", s.handlePlayerCreate)
	s.mux.HandleFunc("GET /api/v1/subscribe/media/{media_key}", s.handlePlayerLookup)
	s.mux.HandleFunc("DELETE /api/v1/subscribe/media/{media_key}", s.handlePlayerRemove)

	// STRM Orphans & Generation
	s.registerQuarantineRoutes()
	s.mux.HandleFunc("GET /api/v1/system/strm/orphans", s.withV6Auth(s.handleV6StrmOrphansList))
	s.mux.HandleFunc("POST /api/v1/system/strm/orphans/delete", s.withV6Auth(s.handleV6StrmOrphansDelete))
	s.mux.HandleFunc("POST /api/v1/system/strm/generate", s.withV6Auth(s.handleV6StrmSync(false)))
	s.mux.HandleFunc("POST /api/v1/system/strm/rebuild", s.withV6Auth(s.handleV6StrmSync(true)))
}

// --- Account Update ---

func (s *Server) handleV6AuthAccountUpdate(w http.ResponseWriter, r *http.Request) {
	if !s.v6.startCredentialCheck(w) {
		return
	}
	defer func() { <-s.v6.credentialChecks }()
	r.Body = http.MaxBytesReader(w, r.Body, 16<<10)
	var req struct {
		Username        string `json:"username"`
		CurrentPassword string `json:"currentPassword"`
		NewPassword     string `json:"newPassword"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "账号参数格式不正确"})
		return
	}
	a, err := s.v6.account(r.Context())
	if err != nil {
		consoleUnavailable(w)
		return
	}
	newUser := strings.TrimSpace(req.Username)
	if newUser == "" {
		newUser = a.username
	}
	if !s.v6.matches(a, req.CurrentPassword) {
		// The session was authenticated by withV6Auth; a wrong current
		// password is a validation error, not a global sign-out signal.
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "当前密码不正确"})
		return
	}
	password := req.NewPassword
	if password == "" {
		password = req.CurrentPassword
	} else if n := utf8.RuneCountInString(password); n < 12 || n > 256 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "新密码应为 12 至 256 个字符"})
		return
	}
	if err := s.v6.changeAccount(r.Context(), a, newUser, password); err != nil {
		if errors.Is(err, errAccountChanged) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "账号已更改，请重新登录"})
			return
		}
		consoleUnavailable(w)
		return
	}
	http.SetCookie(w, consoleCookie(r, "", -1))

	s.logEvent("info", "auth", fmt.Sprintf("管理员账号已更新（%s）", newUser))
	WriteJSON(w, http.StatusOK, map[string]any{
		"username": newUser,
		"status":   "ok",
	})
}

// --- 115 Drives ---

func (s *Server) handleV6Drive115ShadowBlocked(actionName string) http.HandlerFunc {
	return func(w http.ResponseWriter, _ *http.Request) {
		if s.isShadowMode() {
			s.logEvent("warning", "shadow", fmt.Sprintf("影子模式已拦截 %s", actionName))
			WriteJSON(w, http.StatusConflict, map[string]string{
				"detail": fmt.Sprintf("影子只读模式未启用%s", actionName),
			})
			return
		}
		WriteJSON(w, http.StatusNotImplemented, map[string]string{"detail": actionName + " 尚未在当前版本启用"})
	}
}

type driveProbeState struct {
	CredentialValid *bool
	Capabilities    map[string]string
	CheckedAt       string
}

func (s *Server) setDriveProbe(driveID string, st driveProbeState) {
	s.driveProbeMu.Lock()
	defer s.driveProbeMu.Unlock()
	if s.driveProbes == nil {
		s.driveProbes = make(map[string]driveProbeState)
	}
	s.driveProbes[driveID] = st
}

func (s *Server) getDriveProbe(driveID string) (driveProbeState, bool) {
	s.driveProbeMu.RLock()
	defer s.driveProbeMu.RUnlock()
	if s.driveProbes == nil {
		return driveProbeState{}, false
	}
	st, ok := s.driveProbes[driveID]
	return st, ok
}

func (s *Server) resolveBoundDrive(driveID string) (id string, name string, loginApp any, ok bool) {
	driveID = strings.TrimSpace(driveID)
	boundDrive := s.effectiveConfig.String("pan115DriveId")
	if boundDrive != "" && (driveID == boundDrive || driveID == "default") {
		if s.effectiveConfig.State("pan115LoginApp") == "stored" {
			loginApp = s.effectiveConfig.String("pan115LoginApp")
		}
		return boundDrive, "115 网盘", loginApp, true
	}
	for _, d := range s.loadCloudDrives() {
		did, _ := d["id"].(string)
		if did == driveID || (driveID == "default" && d["isDefault"] == true) {
			dname, _ := d["name"].(string)
			return did, dname, d["loginApp"], true
		}
	}
	return "", "", nil, false
}

func isDigitsOnlyCID(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func (s *Server) handleV6Drive115Folders(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		s.logEvent("warning", "shadow", "影子模式已拦截 115 目录浏览")
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式未启用115 目录浏览"})
		return
	}
	if s.panClient == nil {
		WriteJSON(w, http.StatusNotImplemented, map[string]string{"detail": "115 目录浏览尚未在当前部署启用"})
		return
	}
	cid := strings.TrimSpace(r.URL.Query().Get("cid"))
	if cid == "" {
		cid = "0"
	}
	if !isDigitsOnlyCID(cid) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "目录 ID 无效"})
		return
	}
	listing, err := s.panClient.ListFolders(r.Context(), cid)
	if err != nil {
		switch {
		case errors.Is(err, pan115.ErrAuthExpired):
			WriteJSON(w, http.StatusUnauthorized, map[string]string{"detail": "115 Cookie 已失效，请更新凭证"})
		case errors.Is(err, pan115.ErrCircuitOpen), errors.Is(err, pan115.ErrRiskControl):
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "115 处于风控保护状态，请稍后重试"})
		default:
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "读取 115 目录失败"})
		}
		return
	}
	driveID := s.effectiveConfig.String("pan115DriveId")
	if driveID == "" {
		driveID = "default"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"driveId":     driveID,
		"driveName":   "115 网盘",
		"currentCid":  listing.CurrentCID,
		"currentPath": listing.CurrentPath,
		"crumbs":      listing.Crumbs,
		"folders":     listing.Folders,
	})
}

func (s *Server) handleV6DriveTest(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		s.logEvent("warning", "shadow", "影子模式已拦截 115 账号检查")
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式未启用115 账号检查"})
		return
	}
	if s.panClient == nil {
		WriteJSON(w, http.StatusNotImplemented, map[string]string{"detail": "115 账号检查尚未在当前部署启用"})
		return
	}
	driveID, _, loginApp, ok := s.resolveBoundDrive(r.PathValue("drive_id"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "网盘账号不存在"})
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	if s.panCoord != nil && s.panCoord.State().Open {
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              false,
			"credentialValid": nil,
			"lastErrorCode":   "risk_control",
			"loginApp":        loginApp,
			"checkedAt":       now,
		})
		return
	}
	_, err := s.panClient.ListFolders(r.Context(), "0")
	caps := map[string]string{
		"account":        "unknown",
		"files":          "unknown",
		"folders":        "unknown",
		"receiveHistory": "unknown",
		"shareReceive":   "unknown",
	}
	switch {
	case err == nil:
		valid := true
		caps["account"] = "ok"
		caps["files"] = "ok"
		caps["folders"] = "ok"
		s.setDriveProbe(driveID, driveProbeState{CredentialValid: &valid, Capabilities: caps, CheckedAt: now})
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              true,
			"credentialValid": true,
			"capabilities":    caps,
			"loginApp":        loginApp,
			"checkedAt":       now,
		})
	case errors.Is(err, pan115.ErrAuthExpired):
		valid := false
		caps["account"] = "failed"
		s.setDriveProbe(driveID, driveProbeState{CredentialValid: &valid, Capabilities: caps, CheckedAt: now})
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              false,
			"credentialValid": false,
			"lastErrorCode":   "auth_expired",
			"capabilities":    caps,
			"loginApp":        loginApp,
			"checkedAt":       now,
		})
	case errors.Is(err, pan115.ErrCircuitOpen), errors.Is(err, pan115.ErrRiskControl):
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              false,
			"credentialValid": nil,
			"lastErrorCode":   "risk_control",
			"loginApp":        loginApp,
			"checkedAt":       now,
		})
	default:
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              false,
			"credentialValid": nil,
			"lastErrorCode":   "unavailable",
			"loginApp":        loginApp,
			"checkedAt":       now,
		})
	}
}

func (s *Server) handleV6DriveCapabilitiesCheck(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		s.logEvent("warning", "shadow", "影子模式已拦截 115 能力检查")
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子只读模式未启用115 能力检查"})
		return
	}
	if s.panClient == nil {
		WriteJSON(w, http.StatusNotImplemented, map[string]string{"detail": "115 能力检查尚未在当前部署启用"})
		return
	}
	driveID, _, _, ok := s.resolveBoundDrive(r.PathValue("drive_id"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "网盘账号不存在"})
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	caps := map[string]string{
		"account":        "unknown",
		"files":          "unknown",
		"folders":        "unknown",
		"receiveHistory": "unknown",
		"shareReceive":   "unknown",
	}
	_, err := s.panClient.ListFolders(r.Context(), "0")
	if err != nil {
		var credValid *bool
		errCode := "unavailable"
		if errors.Is(err, pan115.ErrAuthExpired) {
			f := false
			credValid = &f
			caps["account"] = "failed"
			errCode = "auth_expired"
			s.setDriveProbe(driveID, driveProbeState{CredentialValid: credValid, Capabilities: caps, CheckedAt: now})
		} else if errors.Is(err, pan115.ErrCircuitOpen) || errors.Is(err, pan115.ErrRiskControl) {
			errCode = "risk_control"
		}
		WriteJSON(w, http.StatusOK, map[string]any{
			"ok":              false,
			"credentialValid": credValid,
			"capabilities":    caps,
			"lastErrorCode":   errCode,
			"checkedAt":       now,
		})
		return
	}
	valid := true
	caps["account"] = "ok"
	caps["files"] = "ok"
	caps["folders"] = "ok"

	roots := map[string]any{}
	for _, item := range []struct{ key, path string }{
		{"tempDir", s.effectiveConfig.String("tempDir")},
		{"targetDir", s.effectiveConfig.String("targetDir")},
		{"recycleDir", s.effectiveConfig.String("recycleDir")},
	} {
		if strings.TrimSpace(item.path) == "" {
			continue
		}
		exists, pErr := s.panClient.ProbeDirExists(r.Context(), item.path)
		if pErr != nil {
			roots[item.key] = map[string]any{"path": item.path, "exists": nil, "error": "unavailable"}
		} else {
			roots[item.key] = map[string]any{"path": item.path, "exists": exists}
		}
	}
	s.setDriveProbe(driveID, driveProbeState{CredentialValid: &valid, Capabilities: caps, CheckedAt: now})
	WriteJSON(w, http.StatusOK, map[string]any{
		"ok":              true,
		"credentialValid": true,
		"capabilities":    caps,
		"roots":           roots,
		"checkedAt":       now,
	})
}

// --- External Sources ---

func (s *Server) loadExternalSources(ctx context.Context) []persistedExternalSource {
	out := make([]persistedExternalSource, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'external_sources' ORDER BY updated_at DESC, key ASC`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var src persistedExternalSource
			if json.Unmarshal([]byte(raw), &src) == nil && src.ID != "" {
				out = append(out, src)
			}
		}
	}
	return out
}

type externalSourceSnapshot struct {
	Source       persistedExternalSource
	Raw, Version string
}

var errExternalSourceChanged = errors.New("来源配置已变化，请刷新后重试")

func (s *Server) externalSourceSnapshot(ctx context.Context, id string) (snapshot externalSourceSnapshot, err error) {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(id) == "" {
		return snapshot, sql.ErrNoRows
	}
	err = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT value_json,updated_at FROM app_config WHERE section='external_sources' AND key=?`, id).Scan(&snapshot.Raw, &snapshot.Version)
	if err != nil {
		return snapshot, err
	}
	if json.Unmarshal([]byte(snapshot.Raw), &snapshot.Source) != nil || snapshot.Source.ID != id {
		return snapshot, errors.New("外部来源配置无效")
	}
	return snapshot, nil
}
func (s *Server) loadExternalSourceByID(ctx context.Context, id string) (persistedExternalSource, bool) {
	snapshot, e := s.externalSourceSnapshot(ctx, id)
	return snapshot.Source, e == nil
}
func (s *Server) saveExternalSource(ctx context.Context, src persistedExternalSource) error {
	raw, e := json.Marshal(src)
	if e != nil {
		return e
	}
	return s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('external_sources',?,?,?)`, src.ID, string(raw), src.UpdatedAt)
		return e
	})
}
func (s *Server) updateExternalSource(ctx context.Context, before externalSourceSnapshot, src persistedExternalSource) error {
	raw, e := json.Marshal(src)
	if e != nil {
		return e
	}
	request := ctx
	return s.store.Core.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		if e := request.Err(); e != nil {
			return e
		}
		res, e := tx.ExecContext(ctx, `UPDATE app_config SET value_json=?,updated_at=? WHERE section='external_sources' AND key=? AND value_json=? AND updated_at=?`, string(raw), src.UpdatedAt, src.ID, before.Raw, before.Version)
		return externalSourceCAS(res, e)
	})
}
func externalSourceCAS(res sql.Result, e error) error {
	if e != nil {
		return e
	}
	n, e := res.RowsAffected()
	if e != nil {
		return e
	}
	if n != 1 {
		return errExternalSourceChanged
	}
	return nil
}

// Update only observation fields, never recreate a removed source, overwrite
// credentials, or change the configuration revision. Exact original bytes +
// version also reject a late result when enable/disable changed during probe.
func (s *Server) saveExternalProbe(ctx context.Context, before externalSourceSnapshot, ok bool, code string) error {
	if e := ctx.Err(); e != nil {
		return e
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	request := ctx
	return s.store.Core.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		if e := request.Err(); e != nil {
			return e
		}
		query := `UPDATE app_config SET value_json=json_set(value_json,'$.lastCheckedAt',?,'$.errorCode',?)`
		args := []any{now, code}
		if ok {
			query = `UPDATE app_config SET value_json=json_set(value_json,'$.lastCheckedAt',?,'$.errorCode',?,'$.lastSuccessAt',?)`
			args = append(args, now)
		}
		query += ` WHERE section='external_sources' AND key=? AND value_json=? AND updated_at=?`
		args = append(args, before.Source.ID, before.Raw, before.Version)
		res, e := tx.ExecContext(ctx, query, args...)
		return externalSourceCAS(res, e)
	})
}

func formatExternalSourceDTO(src persistedExternalSource) map[string]any {
	return map[string]any{
		"id":               src.ID,
		"name":             src.Name,
		"kind":             src.Kind,
		"address":          src.Address,
		"enabled":          src.Enabled,
		"tokenConfigured":  strings.TrimSpace(src.Token) != "",
		"enclosureEnabled": src.EnclosureEnabled,
		"enclosurePath":    emptyToNil(src.EnclosurePath),
		"resourceCount":    src.ResourceCount,
		"lastCheckedAt":    emptyToNil(src.LastCheckedAt),
		"lastSuccessAt":    emptyToNil(src.LastSuccessAt),
		"lastResultCount":  src.LastResultCount,
		"unsupportedCount": src.UnsupportedCount,
		"nextRunAt":        emptyToNil(src.NextRunAt),
		"errorCode":        emptyToNil(src.ErrorCode),
	}
}

func validateExternalSourceURL(raw string) (*url.URL, error) {
	u, err := feedsource.ValidateURL(raw)
	if err != nil {
		return nil, fmt.Errorf("来源地址必须是有效的 http/https URL")
	}
	return u, nil
}

func validateEnclosureSpec(address, encPath string) error {
	if encPath == "" {
		return nil
	}
	if len(encPath) > 512 || !validEnclosurePathRe.MatchString(encPath) {
		return fmt.Errorf("附件路径格式无效")
	}
	for _, seg := range strings.Split(encPath, "/") {
		if seg == "." || seg == ".." {
			return fmt.Errorf("附件路径不能包含相对段")
		}
	}
	u, err := url.Parse(address)
	if err != nil || u.Scheme != "https" || u.Port() != "" || u.User != nil {
		return fmt.Errorf("启用种子附件需要标准 443 端口的 HTTPS 地址")
	}
	return nil
}

func (s *Server) handleV6ExternalSourcesList(w http.ResponseWriter, r *http.Request) {
	sources := s.loadExternalSources(r.Context())
	out := make([]map[string]any, 0, len(sources))
	for _, src := range sources {
		out = append(out, formatExternalSourceDTO(src))
	}
	WriteJSON(w, http.StatusOK, out)
}

func (s *Server) handleV6ExternalSourceCreate(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}
	var req struct {
		Name          string  `json:"name"`
		Kind          string  `json:"kind"`
		URL           string  `json:"url"`
		Token         string  `json:"token"`
		Enabled       *bool   `json:"enabled"`
		EnclosurePath *string `json:"enclosurePath"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "外部来源参数无效"})
		return
	}
	name := strings.TrimSpace(req.Name)
	kind := strings.ToLower(strings.TrimSpace(req.Kind))
	if name == "" || (kind != "torznab" && kind != "rss") {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请提供有效名称和类型（torznab 或 rss）"})
		return
	}
	u, err := validateExternalSourceURL(req.URL)
	if err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
		return
	}
	encPath := ""
	if req.EnclosurePath != nil {
		encPath = strings.TrimSpace(*req.EnclosurePath)
		if err := validateEnclosureSpec(u.String(), encPath); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
			return
		}
	}
	enabled := true
	if req.Enabled != nil {
		enabled = *req.Enabled
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	src := persistedExternalSource{
		ID:               "ext_" + randomHex(8),
		Name:             name,
		Kind:             kind,
		Address:          u.String(),
		Token:            strings.TrimSpace(req.Token),
		Enabled:          enabled,
		EnclosureEnabled: encPath != "",
		EnclosurePath:    encPath,
		CreatedAt:        now,
		UpdatedAt:        now,
	}
	if err := s.saveExternalSource(r.Context(), src); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("添加外部来源「%s」（%s）", src.Name, src.Kind))
	WriteJSON(w, http.StatusOK, formatExternalSourceDTO(src))
}

func (s *Server) handleV6ExternalSourcePatch(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	before, readErr := s.externalSourceSnapshot(r.Context(), sourceID)
	if readErr != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	existing := before.Source
	var raw map[string]json.RawMessage
	if err := json.NewDecoder(r.Body).Decode(&raw); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "更新参数无效"})
		return
	}
	if v, exists := raw["name"]; exists {
		var name string
		if json.Unmarshal(v, &name) == nil && strings.TrimSpace(name) != "" {
			existing.Name = strings.TrimSpace(name)
		}
	}
	urlChanged := false
	if v, exists := raw["url"]; exists {
		var newURL string
		if json.Unmarshal(v, &newURL) == nil && strings.TrimSpace(newURL) != "" {
			u, err := validateExternalSourceURL(newURL)
			if err != nil {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
				return
			}
			if u.String() != existing.Address {
				existing.Address = u.String()
				existing.Token = ""
				existing.EnclosureEnabled = false
				existing.EnclosurePath = ""
				urlChanged = true
			}
		}
	}
	if v, exists := raw["clearToken"]; exists {
		var clr bool
		if json.Unmarshal(v, &clr) == nil && clr {
			existing.Token = ""
		}
	}
	if v, exists := raw["token"]; exists {
		var tok string
		if json.Unmarshal(v, &tok) == nil && strings.TrimSpace(tok) != "" {
			existing.Token = strings.TrimSpace(tok)
		}
	}
	if v, exists := raw["enabled"]; exists {
		var en bool
		if json.Unmarshal(v, &en) == nil {
			existing.Enabled = en
		}
	}
	if v, exists := raw["enclosurePath"]; exists {
		if string(v) == "null" {
			existing.EnclosureEnabled = false
			existing.EnclosurePath = ""
		} else {
			var ep string
			if json.Unmarshal(v, &ep) == nil {
				ep = strings.TrimSpace(ep)
				if ep == "" {
					existing.EnclosureEnabled = false
					existing.EnclosurePath = ""
				} else {
					if err := validateEnclosureSpec(existing.Address, ep); err != nil {
						WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": err.Error()})
						return
					}
					existing.EnclosureEnabled = true
					existing.EnclosurePath = ep
				}
			}
		}
	} else if urlChanged {
		existing.EnclosureEnabled = false
		existing.EnclosurePath = ""
	}

	existing.UpdatedAt = time.Now().UTC().Format(time.RFC3339Nano)
	if err := s.updateExternalSource(r.Context(), before, existing); err != nil {
		if errors.Is(err, errExternalSourceChanged) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": errExternalSourceChanged.Error()})
			return
		}
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "来源配置未保存"})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("更新外部来源「%s」（enabled=%v）", existing.Name, existing.Enabled))
	WriteJSON(w, http.StatusOK, formatExternalSourceDTO(existing))
}

func (s *Server) handleV6ExternalSourceDelete(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	if _, ok := s.loadExternalSourceByID(r.Context(), sourceID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `DELETE FROM app_config WHERE section = 'external_sources' AND key = ?`, sourceID)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	s.logEvent("info", "external_source", fmt.Sprintf("删除外部来源 %s", sourceID))
	WriteJSON(w, http.StatusOK, map[string]any{"status": "deleted", "id": sourceID})
}

func (s *Server) probeExternalSourceHTTP(ctx context.Context, source feedsource.Source, admit ...func(context.Context) error) (bool, string, string) {
	if s.orch == nil {
		return false, "source_unavailable", "资源来源服务未就绪"
	}
	probeCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	status, e := s.orch.ProbeExternalSource(probeCtx, source, admit...)
	if e == nil {
		return true, "", fmt.Sprintf("连接正常（HTTP %d）", status)
	}
	if errors.Is(e, orchestrator.ErrSourceBusy) {
		return false, "source_busy", orchestrator.ErrSourceBusy.Error()
	}
	if errors.Is(e, errExternalSourceChanged) {
		return false, "source_changed", errExternalSourceChanged.Error()
	}
	if errors.Is(e, orchestrator.ErrSourceProtection) {
		return false, "source_protected", orchestrator.ErrSourceProtection.Error()
	}
	if errors.Is(e, feedsource.ErrAuth) {
		return false, "auth_failed", "来源鉴权失败"
	}
	if errors.Is(e, feedsource.ErrResponse) {
		return false, "invalid_response", "来源响应无效"
	}
	var httpErr *feedsource.HTTPStatusError
	if errors.As(e, &httpErr) {
		return false, "http_error", fmt.Sprintf("来源返回异常状态（HTTP %d）", httpErr.Code)
	}
	// Never pass a URL, body, query or credential-bearing transport error through.
	return false, "network_error", "来源连接失败或暂时受保护"
}
func (s *Server) handleV6ExternalSourceTestDraft(w http.ResponseWriter, r *http.Request) {
	var req struct{ Kind, URL, Token string }
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 65536)).Decode(&req) != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "测试参数无效"})
		return
	}
	u, e := validateExternalSourceURL(req.URL)
	kind := strings.ToLower(strings.TrimSpace(req.Kind))
	if e != nil || (kind != "rss" && kind != "torznab") {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "来源类型或地址无效"})
		return
	}
	ok, code, msg := s.probeExternalSourceHTTP(r.Context(), feedsource.Source{Kind: kind, Address: u.String(), Token: strings.TrimSpace(req.Token)})
	if !ok {
		WriteJSON(w, http.StatusBadGateway, map[string]any{"detail": msg, "errorCode": code})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true, "message": msg})
}
func (s *Server) handleV6ExternalSourceTestSaved(w http.ResponseWriter, r *http.Request) {
	sourceID := strings.TrimSpace(r.PathValue("source_id"))
	before, e := s.externalSourceSnapshot(r.Context(), sourceID)
	if errors.Is(e, sql.ErrNoRows) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "外部来源不存在"})
		return
	}
	if e != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "无法读取来源配置"})
		return
	}
	src := before.Source
	ok, code, msg := s.probeExternalSourceHTTP(r.Context(), feedsource.Source{ID: src.ID, Kind: src.Kind, Address: src.Address, Token: src.Token, Enabled: src.Enabled}, func(ctx context.Context) error {
		current, e := s.externalSourceSnapshot(ctx, sourceID)
		if errors.Is(e, sql.ErrNoRows) {
			return errExternalSourceChanged
		}
		if e != nil {
			return e
		}
		if current.Raw != before.Raw || current.Version != before.Version {
			return errExternalSourceChanged
		}
		return nil
	})
	if code == "source_changed" || code == "source_busy" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": msg})
		return
	}
	if e = s.saveExternalProbe(r.Context(), before, ok, code); e != nil {
		if errors.Is(e, errExternalSourceChanged) {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": errExternalSourceChanged.Error()})
			return
		}
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "测试结果未保存"})
		return
	}
	if !ok {
		WriteJSON(w, http.StatusBadGateway, map[string]any{"detail": msg, "errorCode": code})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true, "message": msg})
}

// --- STRM Orphans ---

func (s *Server) handleV6StrmOrphansList(w http.ResponseWriter, r *http.Request) {
	preview, err := s.orphanPreview(r.Context())
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "未能读取目录盘点"})
		return
	}
	WriteJSON(w, 200, preview)
}

func (s *Server) handleV6StrmOrphansDelete(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Paths []string `json:"paths"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.Paths) == 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请先选择要删除的孤儿 STRM 文件"})
		return
	}
	if s.isShadowMode() {
		s.logEvent("warning", "shadow", fmt.Sprintf("影子模式已拦截删除 %d 个孤儿 STRM 文件", len(req.Paths)))
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：禁止删除本地 NAS 上的 STRM 文件",
		})
		return
	}
	WriteJSON(w, http.StatusConflict, map[string]any{"detail": "仅支持只读预演，不能证明归属的文件不会删除", "deleted": 0, "rejected": req.Paths})
}

func (s *Server) handleV6StrmSync(rebuild bool) http.HandlerFunc {
	mode := "generate"
	actionLabel := "全量生成 STRM"
	if rebuild {
		mode = "rebuild"
		actionLabel = "重建 STRM"
	}
	return func(w http.ResponseWriter, r *http.Request) {
		if s.isShadowMode() {
			s.logEvent("warning", "shadow", fmt.Sprintf("影子模式已拦截 %s", actionLabel))
			WriteJSON(w, http.StatusConflict, map[string]string{
				"detail": fmt.Sprintf("影子只读模式未启用%s", actionLabel),
			})
			return
		}
		if s.store == nil || s.store.Core == nil {
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "数据库暂不可用"})
			return
		}
		localRoot := strings.TrimSpace(s.effectiveConfig.String("localMediaRoot"))
		redirectBase := strings.TrimRight(strings.TrimSpace(s.effectiveConfig.String("redirectBaseURL")), "/")
		driveID := strings.TrimSpace(s.effectiveConfig.String("pan115DriveId"))
		keyPath := strings.TrimSpace(s.assetGrant.keyPath)
		if localRoot == "" || redirectBase == "" || driveID == "" || keyPath == "" {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "本地媒体目录、播放地址、账号或签名密钥未就绪"})
			return
		}
		key, err := proxy.LoadSigningKey(keyPath)
		if err != nil || len(key) < 32 {
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "STRM 签名密钥不可用"})
			return
		}
		rootClean := filepath.Clean(localRoot)
		rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
			SELECT id, COALESCE(remote_path, ''), COALESCE(strm_path, ''), COALESCE(provider_meta_json, '{}')
			FROM media_asset
			WHERE status = 'active'
		`)
		if err != nil {
			WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": "读取媒体库资产失败"})
			return
		}
		type assetRow struct {
			id, remotePath, strmPath, metaJSON string
		}
		var assets []assetRow
		for rows.Next() {
			var a assetRow
			if rows.Scan(&a.id, &a.remotePath, &a.strmPath, &a.metaJSON) == nil {
				assets = append(assets, a)
			}
		}
		rows.Close()

		written, skipped, failed := 0, 0, 0
		for _, a := range assets {
			if a.remotePath == "" || a.strmPath == "" || !filepath.IsAbs(a.strmPath) {
				skipped++
				continue
			}
			cleanSTRM := filepath.Clean(a.strmPath)
			rel, rErr := filepath.Rel(rootClean, cleanSTRM)
			if rErr != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
				skipped++
				continue
			}
			var meta map[string]any
			_ = json.Unmarshal([]byte(a.metaJSON), &meta)
			pickcode, _ := meta["pickcode"].(string)
			if strings.TrimSpace(pickcode) == "" {
				pickcode, _ = meta["pick_code"].(string)
			}
			pickcode = strings.TrimSpace(pickcode)
			if pickcode == "" {
				skipped++
				continue
			}
			if !rebuild {
				if _, statErr := os.Stat(cleanSTRM); statErr == nil {
					skipped++
					continue
				}
			}
			playURL, bErr := proxy.BuildSTRMURL(redirectBase, a.remotePath, pickcode, driveID, key)
			if bErr != nil {
				failed++
				continue
			}
			var wErr error
			if rebuild {
				wErr = strm.ReplaceAtomic(rootClean, cleanSTRM, playURL)
			} else {
				wErr = strm.WriteAtomic(cleanSTRM, playURL)
			}
			if wErr != nil {
				failed++
				continue
			}
			written++
		}
		WriteJSON(w, http.StatusOK, map[string]any{
			"mode":    mode,
			"written": written,
			"skipped": skipped,
			"failed":  failed,
		})
	}
}
