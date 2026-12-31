package api

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"sort"

	"automedia/internal/settings"
)

// AttachSettings binds the same validated startup snapshot used to build the workers.
// Desired values are fetched per request; saving settings never recreates clients or sessions.
func (s *Server) AttachSettings(st *settings.Store, effective settings.Snapshot) {
	s.configStore, s.effectiveConfig = st, effective
}
func (s *Server) telegramConfigured() bool {
	_, ok := parseTelegramAPIID(s.effectiveConfig.String("telegramAPIId"))
	return ok && s.effectiveConfig.String("telegramAPIHash") != ""
}

func configError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, settings.ErrTelegramSessionActive):
		configFailure(w, 409, "请先退出当前 Telegram 登录，再更换应用凭据")
	case errors.Is(err, settings.ErrConflict):
		configFailure(w, 409, "配置已更新，请刷新后重试")
	case errors.Is(err, settings.ErrUnsafeCloudRoots):
		configFailure(w, 400, "临时、正式与回收目录须相互独立，不能重叠或使用根目录")
	case errors.Is(err, settings.ErrInvalid):
		configFailure(w, 400, "配置字段或值不受支持")
	default:
		configFailure(w, 503, "配置不可用，未修改设置")
	}
}
func configFailure(w http.ResponseWriter, code int, msg string) {
	WriteJSON(w, code, map[string]string{"detail": msg})
}
func (s *Server) getDesired(w http.ResponseWriter, r *http.Request) (settings.Snapshot, bool) {
	w.Header().Set("Cache-Control", "no-store")
	if s.configStore == nil || s.effectiveConfig.Revision < 1 {
		configError(w, settings.ErrUninitialized)
		return settings.Snapshot{}, false
	}
	snap, e := s.configStore.Read(r.Context())
	if e != nil {
		configError(w, e)
		return settings.Snapshot{}, false
	}
	return snap, true
}
func configBody(w http.ResponseWriter, r *http.Request) (map[string]json.RawMessage, bool) {
	w.Header().Set("Cache-Control", "no-store")
	b, e := io.ReadAll(http.MaxBytesReader(w, r.Body, 256<<10))
	if e != nil {
		configFailure(w, 413, "配置文件过大或读取失败")
		return nil, false
	}
	m, e := settings.ParseObject(b)
	if e != nil {
		configError(w, e)
		return nil, false
	}
	return m, true
}
func configKeys(m map[string]json.RawMessage, allowed ...string) bool {
	for k := range m {
		found := false
		for _, a := range allowed {
			if a == k {
				found = true
				break
			}
		}
		if !found {
			return false
		}
	}
	return true
}
func expectedRevision(w http.ResponseWriter, m map[string]json.RawMessage) (int64, bool) {
	raw, ok := m["expectedRevision"]
	if !ok {
		configFailure(w, 428, "缺少配置版本，请刷新后重试")
		return 0, false
	}
	var rev int64
	if json.Unmarshal(raw, &rev) != nil || rev < 1 {
		configError(w, settings.ErrInvalid)
		return 0, false
	}
	return rev, true
}
func (s *Server) pendingKeys(now settings.Snapshot) []string {
	fields := now.Public()
	keys := []string{}
	for _, k := range now.EffectiveDiffKeys(s.effectiveConfig) {
		if f := fields[k]; f.Supported && f.RestartRequired {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	return keys
}

// Existing deployment-bound 115 credentials can be used by the worker. A
// generic scalar edit is not proof of a new provider account, so it may not
// change that binding (nor change the app/UA belonging to that credential).
func deploymentOwnedSetting(k string) bool {
	switch k {
	case "pan115DriveId", "pan115Cookie", "pan115UserAgent", "pan115LoginApp":
		return true
	}
	return false
}

type apiSettingField struct {
	settings.PublicField
	Editable bool `json:"editable"`
}

func (s *Server) handleV6SettingsGet(w http.ResponseWriter, r *http.Request) {
	snap, ok := s.getDesired(w, r)
	if !ok {
		return
	}
	fields := snap.Public()
	public := make(map[string]apiSettingField, len(fields))
	for key, f := range fields {
		public[key] = apiSettingField{f, f.Supported && !deploymentOwnedSetting(key)}
	}
	out := map[string]any{"fields": public, "portableKeys": portableKeys(fields), "revision": snap.Revision, "effectiveRevision": s.effectiveConfig.Revision, "restartRequiredKeys": s.pendingKeys(snap), "tmdbAPIBaseURLChoices": []string{defaultTMDBBaseURL, altTMDBBaseURL}}
	// Safe scalar projections for previous clients. Unknown sections and masked inputs
	// are deliberately absent, never fabricated as a true/empty successful setting.
	for k, f := range fields {
		if !f.Sensitive && f.Value != nil {
			out[k] = f.Value
		}
	}
	for _, k := range []string{"tmdbAPIKey", "pansouToken", "tgBotToken"} {
		out[k+"Configured"] = fields[k].Configured
	}
	out["telegramUserAPIConfigured"] = fields["telegramAPIId"].Configured && fields["telegramAPIHash"].Configured
	WriteJSON(w, 200, out)
}
func getChanges(raw json.RawMessage) ([]settings.Change, error) {
	obj, e := settings.ParseObject(raw)
	if e != nil {
		return nil, e
	}
	out := make([]settings.Change, 0, len(obj))
	for k, v := range obj {
		c := settings.Change{Key: k}
		if bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
			c.Clear = true
		} else {
			c.Value = v
		}
		out = append(out, c)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Key < out[j].Key })
	return out, nil
}
func (s *Server) handleV6SettingsPatch(w http.ResponseWriter, r *http.Request) {
	prev, ok := s.getDesired(w, r)
	if !ok {
		return
	}
	body, ok := configBody(w, r)
	if !ok {
		return
	}
	rev, ok := expectedRevision(w, body)
	if !ok {
		return
	}
	if !configKeys(body, "expectedRevision", "changes") {
		configError(w, settings.ErrInvalid)
		return
	}
	changes, e := getChanges(body["changes"])
	if e != nil || len(changes) == 0 {
		configError(w, settings.ErrInvalid)
		return
	}
	fields := prev.Public()
	for _, c := range changes {
		if deploymentOwnedSetting(c.Key) {
			configFailure(w, 409, "115 账号由部署管理，未修改设置")
			return
		}
		if !fields[c.Key].Supported {
			configError(w, settings.ErrInvalid)
			return
		}
	}
	snap, e := s.configStore.Apply(r.Context(), rev, changes)
	if e != nil {
		configError(w, e)
		return
	}
	updated := snap.DiffKeys(prev)
	if updated == nil {
		updated = []string{}
	}
	WriteJSON(w, 200, map[string]any{"status": "ok", "message": "设置已保存", "updated": updated, "revision": snap.Revision, "effectiveRevision": s.effectiveConfig.Revision, "restartRequiredKeys": s.pendingKeys(snap)})
}
