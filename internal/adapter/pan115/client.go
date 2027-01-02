package pan115

import (
	"automedia/internal/adapter/operationgate"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/storage"
)

var (
	ErrReceiveUnknown    = errors.New("115 receive outcome unknown")
	ErrShareExpired      = errors.New("115 share expired or cancelled")
	ErrAccessCodeInvalid = errors.New("115 share access code invalid")
	ErrFileGone          = errors.New("115 file not found or deleted")
	ErrOfflineRejected   = errors.New("115 offline link permanently rejected")
)

// ClientConfig holds connection settings for a 115 account instance.
type ClientConfig struct {
	Cookie      string
	UserAgent   string
	WebAPIBase  string // optional override for testing
	ProAPIBase  string // optional override for testing
	OfflineBase string // optional override for testing
	HTTPClient  *http.Client
}

// Client implements storage.StorageProvider and storage.Acquirer for 115 Cloud,
// routing every network call through Pan115Coordinator (P0 > P0.5 > P1 > P2 + circuit breaker).
type Client struct {
	cfg   ClientConfig
	coord *Coordinator
	http  *http.Client
}

func defaultBase(host string) string {
	return "https" + "://" + host
}

func NewClient(cfg ClientConfig, coord *Coordinator) *Client {
	if cfg.UserAgent == "" {
		cfg.UserAgent = "Mozilla/5.0"
	}
	if cfg.WebAPIBase == "" {
		cfg.WebAPIBase = defaultBase("webapi.115.com")
	}
	if cfg.ProAPIBase == "" {
		cfg.ProAPIBase = defaultBase("proapi.115.com")
	}
	if cfg.OfflineBase == "" {
		cfg.OfflineBase = defaultBase("115.com")
	}
	hc := cfg.HTTPClient
	if hc == nil {
		hc = &http.Client{Timeout: 25 * time.Second}
	}
	if coord == nil {
		coord = NewCoordinator(350*time.Millisecond, nil)
	}
	return &Client{cfg: cfg, coord: coord, http: firstResponseClient(hc)}
}

func (c *Client) Name() string { return "pan115" }

// MatchesCredential lets a management handler verify its bound account without
// exposing the configured secret. Never substitute an imported drive record.
func (c *Client) MatchesCredential(cookie string) bool {
	return c != nil && cookie != "" && c.cfg.Cookie == cookie
}

func (c *Client) doJSON(ctx context.Context, prio Priority, method, targetURL string, form url.Values, extraHeaders map[string]string) (map[string]any, error) {
	return c.doJSONDecoded(ctx, prio, method, targetURL, form, extraHeaders, nil)
}
func (c *Client) doJSONDecoded(ctx context.Context, prio Priority, method, targetURL string, form url.Values, extraHeaders map[string]string, decode func([]byte) (map[string]any, error), before ...func(context.Context) error) (map[string]any, error) {
	var out map[string]any
	err := c.coord.DoNetwork(ctx, func(ctx context.Context) error {
		var body io.Reader
		if form != nil {
			body = strings.NewReader(form.Encode())
		}
		req, err := http.NewRequestWithContext(ctx, method, targetURL, body)
		if err != nil {
			return err
		}
		req.Header.Set("User-Agent", c.cfg.UserAgent)
		if c.cfg.Cookie != "" {
			req.Header.Set("Cookie", c.cfg.Cookie)
		}
		if form != nil {
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}

		if len(before) > 0 {
			if err := before[0](ctx); err != nil {
				return err
			}
		}
		release, gateErr := operationgate.Admit(ctx, method != http.MethodGet && method != http.MethodHead)
		if gateErr != nil {
			return gateErr
		}
		defer release()
		resp, err := c.http.Do(req)
		if err != nil {
			// Do not expose request/redirect URLs from net/http errors. Keep
			// context cancellation and timeout classification for the ledger.
			if errors.Is(err, context.Canceled) {
				return context.Canceled
			}
			if errors.Is(err, context.DeadlineExceeded) {
				return context.DeadlineExceeded
			}
			return errors.New("115 HTTP transport unavailable")
		}
		defer resp.Body.Close()

		// A challenge takes precedence over status (including 3xx/401).
		if hasChallengeHeader(resp.Header) ||
			resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusMethodNotAllowed || resp.StatusCode == http.StatusTooManyRequests {
			return ErrRiskControl
		}
		if resp.StatusCode == http.StatusUnauthorized || (resp.StatusCode >= 300 && resp.StatusCode < 400) {
			return ErrAuthExpired
		}
		raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
		if err != nil {
			return err
		}
		if isHTMLChallenge(resp.Header.Get("Content-Type"), raw) {
			return ErrRiskControl
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return fmt.Errorf("pan115 http %d", resp.StatusCode)
		}
		var parsed map[string]any
		if decode != nil {
			parsed, err = decode(raw)
			if err != nil {
				return err
			}
		} else if err := json.Unmarshal(raw, &parsed); err != nil {
			return fmt.Errorf("pan115 invalid json: %w", err)
		}
		if hasRiskMessage(parsed) {
			return ErrRiskControl
		}
		out = parsed
		return nil
	})
	return out, err
}

func accountBlocked(err error) bool {
	return errors.Is(err, ErrRiskControl) || errors.Is(err, ErrCircuitOpen) || errors.Is(err, ErrAuthExpired)
}

func (c *Client) EnsureDir(ctx context.Context, remotePath string) (string, error) {
	clean := normalize115Path(remotePath)
	if clean == "/" || clean == "" {
		return "0", nil
	}
	if id, err := c.getDirID(ctx, clean); err == nil {
		return id, nil
	} else if accountBlocked(err) {
		return "", err
	}
	parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
	curID := "0"
	curPath := ""
	for _, part := range parts {
		if part == "" {
			continue
		}
		curPath += "/" + part
		if id, err := c.getDirID(ctx, curPath); err == nil {
			curID = id
			continue
		} else if accountBlocked(err) {
			return "", err
		}
		createdID, err := c.mkdir(ctx, curID, part)
		if err != nil {
			if accountBlocked(err) {
				return "", err
			}
			// Handle concurrent mkdir race by re-checking getDirID once.
			if id, retryErr := c.getDirID(ctx, curPath); retryErr == nil {
				curID = id
				continue
			}
			return "", err
		}
		curID = createdID
	}
	return curID, nil
}

func (c *Client) getDirID(ctx context.Context, cleanPath string) (string, error) {
	q := url.Values{"path": {cleanPath}}
	payload, err := c.doJSON(ctx, PriorityP05Express, http.MethodGet, c.cfg.WebAPIBase+"/files/getid?"+q.Encode(), nil, nil)
	if err != nil {
		return "", err
	}
	if !truthyState(payload["state"]) {
		msg := extractMessage(payload)
		lower := strings.ToLower(msg)
		if strings.Contains(msg, "登录") || strings.Contains(msg, "会话") || strings.Contains(lower, "cookie") {
			return "", ErrAuthExpired
		}
		if strings.Contains(msg, "不存在") || lower == "not found" {
			return "", fmt.Errorf("dir not found: %s", cleanPath)
		}
		return "", errors.New("115 directory lookup unverified")
	}
	id := stringField(payload, "id", "cid")
	if id == "" || id == "0" {
		return "", errors.New("115 directory lookup missing CID")
	}
	return id, nil
}

// FolderEntry describes one 115 directory or breadcrumb item.
type FolderEntry struct {
	CID  string `json:"cid"`
	Name string `json:"name"`
}

// FolderListing is a single-level read-only listing returned by ListFolders.
type FolderListing struct {
	CurrentCID  string        `json:"currentCid"`
	CurrentPath string        `json:"currentPath"`
	Crumbs      []FolderEntry `json:"crumbs"`
	Folders     []FolderEntry `json:"folders"`
}

func isDigitsOnly(s string) bool {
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

// ListFolders performs a single read-only /files call returning breadcrumbs and child folders.
func (c *Client) ListFolders(ctx context.Context, cid string) (FolderListing, error) {
	cid = strings.TrimSpace(cid)
	if cid == "" {
		cid = "0"
	}
	if !isDigitsOnly(cid) {
		return FolderListing{}, errors.New("invalid 115 folder cid")
	}
	q := url.Values{
		"aid":      {"1"},
		"cid":      {cid},
		"show_dir": {"1"},
		"limit":    {"100"},
		"offset":   {"0"},
	}
	payload, err := c.doJSONDecoded(ctx, PriorityP05Express, http.MethodGet, c.cfg.WebAPIBase+"/files?"+q.Encode(), nil, nil, decodeSelectedSnapshot)
	if err != nil {
		return FolderListing{}, err
	}
	if !truthyState(payload["state"]) {
		msg := extractMessage(payload)
		lower := strings.ToLower(msg)
		if strings.Contains(msg, "登录") || strings.Contains(msg, "会话") || strings.Contains(lower, "cookie") {
			return FolderListing{}, ErrAuthExpired
		}
		return FolderListing{}, fmt.Errorf("list folders %s failed: %s", cid, msg)
	}
	listing := FolderListing{
		CurrentCID: cid,
		Crumbs:     make([]FolderEntry, 0),
		Folders:    make([]FolderEntry, 0),
	}
	var pathParts []string
	if pathRows, ok := payload["path"].([]any); ok {
		for _, raw := range pathRows {
			row, ok := raw.(map[string]any)
			if !ok {
				continue
			}
			pcid := stringField(row, "cid", "id")
			pname := stringField(row, "name", "n")
			if pcid == "" && pname == "" {
				continue
			}
			listing.Crumbs = append(listing.Crumbs, FolderEntry{CID: pcid, Name: pname})
			if pcid != "0" && pname != "" {
				pathParts = append(pathParts, pname)
			}
		}
	}
	if len(listing.Crumbs) == 0 || listing.Crumbs[len(listing.Crumbs)-1].CID != cid {
		return FolderListing{}, errors.New("115 folder scope unverified")
	}
	if cid != "0" && len(pathParts) > 0 {
		listing.CurrentPath = "/" + strings.Join(pathParts, "/")
	}
	if rows, ok := payload["data"].([]any); ok {
		if len(rows) > 100 {
			return FolderListing{}, errors.New("115 folder page exceeds limit")
		}
		// A one-page browser cannot safely pretend to list every folder.
		if _, hasCount := payload["count"]; hasCount {
			n, e := strconv.Atoi(stringField(payload, "count"))
			if e != nil || n != len(rows) {
				return FolderListing{}, errors.New("115 folder listing incomplete")
			}
		} else if len(rows) == 100 {
			return FolderListing{}, errors.New("115 folder completeness unverified")
		}
		for _, raw := range rows {
			row, ok := raw.(map[string]any)
			if !ok {
				continue
			}
			fid := stringField(row, "fid", "file_id")
			fcid := stringField(row, "cid")
			// A file's parent CID is not the ID of a child folder.
			typ := stringField(row, "file_type")
			isDir := fid == "" && (typ == "" || typ == "0")
			if !isDir || !isDigitsOnly(fcid) || fcid == "0" || fcid == cid {
				continue
			}
			name := stringField(row, "n", "name")
			if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\\") {
				continue
			}
			listing.Folders = append(listing.Folders, FolderEntry{CID: fcid, Name: name})
		}
	} else {
		return FolderListing{}, errors.New("115 folder listing missing")
	}
	return listing, nil
}

// ProbeDirExists checks whether a cloud directory exists without creating it.
func (c *Client) ProbeDirExists(ctx context.Context, remotePath string) (bool, error) {
	clean := path.Clean("/" + strings.TrimSpace(remotePath))
	if clean == "/" {
		return true, nil
	}
	cid, err := c.getDirID(ctx, clean)
	if err != nil {
		if errors.Is(err, ErrAuthExpired) || errors.Is(err, ErrRiskControl) || errors.Is(err, ErrCircuitOpen) {
			return false, err
		}
		if strings.HasPrefix(err.Error(), "dir not found:") {
			return false, nil
		}
		return false, err
	}
	return cid != "", nil
}

// LookupDirID performs a read-only lookup of a directory CID by path without creating it.
func (c *Client) LookupDirID(ctx context.Context, remotePath string) (string, error) {
	clean := path.Clean("/" + strings.TrimSpace(remotePath))
	if clean == "/" {
		return "0", nil
	}
	cid, err := c.getDirID(ctx, clean)
	if err != nil {
		if strings.HasPrefix(err.Error(), "dir not found:") {
			return "", nil
		}
		return "", err
	}
	return cid, nil
}

func (c *Client) mkdir(ctx context.Context, parentID, name string) (string, error) {
	form := url.Values{"pid": {parentID}, "cname": {name}}
	payload, err := c.doJSON(ctx, PriorityP05Express, http.MethodPost, c.cfg.WebAPIBase+"/files/add", form, nil)
	if err != nil {
		return "", err
	}
	if !truthyState(payload["state"]) {
		return "", fmt.Errorf("mkdir %s failed: %s", name, extractMessage(payload))
	}
	id := stringField(payload, "cid", "id", "file_id")
	if id == "" {
		return "", fmt.Errorf("mkdir %s returned empty id", name)
	}
	return id, nil
}

func (c *Client) InspectInbox(ctx context.Context, root string) ([]storage.RemoteFile, error) {
	if path.Base(root) != "人工入库" || path.Clean(root) != root || !path.IsAbs(root) {
		return nil, errors.New("人工入库目录无效")
	}
	cid, err := c.getDirID(ctx, root)
	if err != nil {
		return nil, err
	}
	return c.listFiles(ctx, cid, true)
}
func (c *Client) ListRecursive(ctx context.Context, dirID string) ([]storage.RemoteFile, error) {
	return c.listFiles(ctx, dirID, false)
}
func (c *Client) listFiles(ctx context.Context, dirID string, shallow bool) ([]storage.RemoteFile, error) {
	type frame struct {
		cid    string
		prefix string
	}
	stack := []frame{{cid: dirID, prefix: ""}}
	out := make([]storage.RemoteFile, 0)
	visited := map[string]bool{dirID: true}

	for len(stack) > 0 {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]

		offset := 0
		for {
			q := url.Values{
				"aid":      {"1"},
				"cid":      {cur.cid},
				"show_dir": {"1"},
				"limit":    {"1000"},
				"offset":   {strconv.Itoa(offset)},
			}
			payload, err := c.doJSON(ctx, PriorityP1Background, http.MethodGet, c.cfg.WebAPIBase+"/files?"+q.Encode(), nil, nil)
			if err != nil {
				return nil, err
			}
			if !truthyState(payload["state"]) {
				return nil, fmt.Errorf("list dir %s failed: %s", cur.cid, extractMessage(payload))
			}
			rows, valid := payload["data"].([]any)
			if !valid {
				return nil, errors.New("115 目录清单不完整")
			}
			if offset > 100000 || len(visited) > 2048 {
				return nil, errors.New("115 目录超出单次核对范围")
			}
			for _, raw := range rows {
				row, ok := raw.(map[string]any)
				if !ok {
					return nil, errors.New("115 目录条目无效")
				}
				fid := stringField(row, "fid", "file_id")
				cid := stringField(row, "cid")
				isDir := fid == "" || stringField(row, "file_type") == "0"
				name := stringField(row, "n", "name")
				if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\\") {
					return nil, errors.New("115 目录名称无效")
				}
				rel := path.Join(cur.prefix, name)
				if shallow && !isDir && cid != cur.cid {
					return nil, errors.New("文件目录不符")
				}
				if isDir {
					if shallow {
						out = append(out, storage.RemoteFile{Name: name, IsDir: true, RemoteID: cid, ParentID: cur.cid})
						continue
					}
					if cid != "" && !visited[cid] {
						visited[cid] = true
						stack = append(stack, frame{cid: cid, prefix: rel})
					}
					continue
				}
				out = append(out, storage.RemoteFile{
					Provider:  "pan115",
					RemoteID:  fid,
					ParentID:  cur.cid,
					Name:      name,
					Path:      "/" + strings.TrimPrefix(rel, "/"),
					SizeBytes: int64Field(row, "s", "size"),
					IsDir:     false,
					ProviderMeta: map[string]string{
						"pickcode": stringField(row, "pc", "pick_code", "pickcode"),
					},
				})
			}
			offset += len(rows)
			total := int(int64Field(payload, "count"))
			if shallow && (total > 1000 || offset > 1000 || total == 0 && offset >= 1000) {
				return nil, errors.New("人工入库目录超过 1000 项，请分批放入")
			}
			if total > offset && len(rows) == 0 {
				return nil, errors.New("115 目录分页不完整")
			}
			if (total == 0 && len(rows) < 1000) || (total > 0 && offset >= total) {
				break
			}
		}
	}
	return out, nil
}

func (c *Client) MoveAndRename(ctx context.Context, fileID, targetDirID, newName string) error {
	moveForm := url.Values{
		"pid":      {targetDirID},
		"files_id": {fileID},
		"fid[0]":   {fileID},
	}
	payload, err := c.doJSON(ctx, PriorityP05Express, http.MethodPost, c.cfg.WebAPIBase+"/files/move", moveForm, nil)
	if err != nil {
		return err
	}
	if !truthyState(payload["state"]) {
		return fmt.Errorf("move %s failed: %s", fileID, extractMessage(payload))
	}
	if strings.TrimSpace(newName) != "" {
		renameForm := url.Values{
			"fid":       {fileID},
			"file_name": {newName},
		}
		rPayload, err := c.doJSON(ctx, PriorityP05Express, http.MethodPost, c.cfg.WebAPIBase+"/files/edit", renameForm, nil)
		if err != nil {
			return err
		}
		if !truthyState(rPayload["state"]) {
			return fmt.Errorf("rename %s failed: %s", fileID, extractMessage(rPayload))
		}
	}
	return nil
}

func (c *Client) DeleteDir(ctx context.Context, dirID string) error {
	form := url.Values{
		"fid[0]":      {dirID},
		"ignore_warn": {"1"},
	}
	payload, err := c.doJSON(ctx, PriorityP2Maintenance, http.MethodPost, c.cfg.WebAPIBase+"/rb/delete", form, nil)
	if err != nil {
		return err
	}
	if !truthyState(payload["state"]) {
		return fmt.Errorf("delete %s failed: %s", dirID, extractMessage(payload))
	}
	return nil
}

// DirectLink resolves a playable URL for pickcode under P0 PriorityP0Playback using m115 encryption.
func (c *Client) DirectLink(ctx context.Context, pickcode string) (string, error) {
	return c.DirectLinkWithUA(ctx, pickcode, c.cfg.UserAgent)
}

// DirectLinkWithUA binds the resolved direct link to the requesting player's User-Agent.
func (c *Client) DirectLinkWithUA(ctx context.Context, pickcode, userAgent string) (string, error) {
	if strings.TrimSpace(userAgent) == "" {
		userAgent = c.cfg.UserAgent
	}
	key, err := GenerateM115Key()
	if err != nil {
		return "", err
	}
	plainReq, _ := json.Marshal(map[string]string{"pickcode": pickcode})
	encData, err := EncodeM115(plainReq, key)
	if err != nil {
		return "", err
	}
	endpoint := fmt.Sprintf("%s/app/chrome/downurl?t=%d", c.cfg.ProAPIBase, time.Now().Unix())
	payload, err := c.doJSON(ctx, PriorityP0Playback, http.MethodPost, endpoint, url.Values{"data": {encData}}, map[string]string{
		"User-Agent": userAgent,
	})
	if err != nil {
		return "", err
	}
	encResp, _ := payload["data"].(string)
	if !truthyState(payload["state"]) || encResp == "" {
		msg := extractMessage(payload)
		if strings.Contains(msg, "不存在") || strings.Contains(msg, "已删除") || strings.Contains(msg, "回收站") {
			return "", fmt.Errorf("%w: %s", ErrFileGone, msg)
		}
		return "", fmt.Errorf("pan115 direct link unavailable: %s", msg)
	}
	decBytes, err := DecodeM115(encResp, key)
	if err != nil {
		return "", fmt.Errorf("pan115 decode direct link: %w", err)
	}
	var decoded map[string]struct {
		URL struct {
			URL string `json:"url"`
		} `json:"url"`
	}
	if err := json.Unmarshal(decBytes, &decoded); err != nil {
		return "", fmt.Errorf("pan115 parse direct link json: %w", err)
	}
	for _, entry := range decoded {
		if entry.URL.URL != "" {
			return entry.URL.URL, nil
		}
	}
	return "", errors.New("pan115 direct link missing url field")
}

// Acquire brings a 115 share link or offline magnet/URL into an isolated temp directory.
func (c *Client) Acquire(ctx context.Context, req storage.AcquireRequest) (storage.AcquireResult, error) {
	switch req.Mode {
	case storage.AcquireShareReceive:
		return c.acquireShare(ctx, req, nil)
	case storage.AcquireOfflineDownload:
		return c.acquireOffline(ctx, req)
	default:
		return storage.AcquireResult{}, fmt.Errorf("unsupported acquire mode %q", req.Mode)
	}
}

func (c *Client) AcquireSelectedShare(ctx context.Context, req storage.AcquireRequest, selectFiles storage.SelectShareFiles) (storage.AcquireResult, error) {
	if req.Mode != storage.AcquireShareReceive || selectFiles == nil {
		return storage.AcquireResult{}, storage.ErrShareSelectionUnproven
	}
	return c.acquireShare(ctx, req, selectFiles)
}

var ErrSharePreflight = errors.New("115 分享预检未完成，未提交转存")

func (c *Client) readShare(ctx context.Context, req storage.AcquireRequest, strict bool) (map[string]any, error) {
	shareCode, receiveCode := parseShareCredentials(req.SourceURL, req.AccessCode)
	if shareCode == "" {
		return nil, errors.New("cannot parse 115 share code")
	}
	snapQ := url.Values{
		"share_code":   {shareCode},
		"receive_code": {receiveCode},
		"cid":          {"0"},
		"offset":       {"0"},
		"limit":        {"100"},
	}
	// Every share ID must survive decoding without float rounding or
	// duplicate keys, including an ordinary (non-selected) share.
	snapshotDecoder := decodeSelectedSnapshot
	snap, err := c.doJSONDecoded(ctx, PriorityP05Express, http.MethodGet, c.cfg.WebAPIBase+"/share/snap?"+snapQ.Encode(), nil, nil, snapshotDecoder)
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrSharePreflight, err)
	}
	if !truthyState(snap["state"]) {
		return nil, classifyShareErr(snap)
	}
	if !selectedSnapshotBound(snap, shareCode, receiveCode) || !selectedSnapshotRootBound(snap) {
		return nil, storage.ErrShareSelectionUnproven
	}
	if !strict {
		// Normal share submission requires the complete first root snapshot.
		// Never harvest additional pages: an incomplete or inconsistent
		// snapshot must not become a partial successful receive.
		var rows []any
		var data map[string]any
		if dataMap, ok := snap["data"].(map[string]any); ok {
			data = dataMap
			rows, _ = data["list"].([]any)
		} else {
			rows, _ = snap["data"].([]any)
		}
		if len(rows) == 0 || len(rows) > 100 {
			return nil, fmt.Errorf("%w: incomplete share snapshot", ErrSharePreflight)
		}
		for _, m := range []map[string]any{snap, data} {
			for _, key := range []string{"has_more", "hasMore", "more"} {
				if v, present := m[key]; present {
					flag, _, valid := shareFlag(v)
					if !valid || flag {
						return nil, fmt.Errorf("%w: incomplete share snapshot", ErrSharePreflight)
					}
				}
			}
			if _, ok := m["count"]; ok {
				count, err := strconv.Atoi(stringField(m, "count"))
				if err != nil || count != len(rows) {
					return nil, fmt.Errorf("%w: incomplete share snapshot", ErrSharePreflight)
				}
			}
		}
		if len(rows) == 100 && stringField(snap, "count") == "" && stringField(data, "count") == "" {
			return nil, fmt.Errorf("%w: incomplete share snapshot", ErrSharePreflight)
		}
		ids := extractShareRootIDs(snap)
		seen := make(map[string]bool, len(ids))
		if len(ids) != len(rows) {
			return nil, fmt.Errorf("%w: invalid share snapshot", ErrSharePreflight)
		}
		for _, id := range ids {
			if !isDigitsOnly(id) || id == "0" || seen[id] {
				return nil, fmt.Errorf("%w: ambiguous share snapshot", ErrSharePreflight)
			}
			seen[id] = true
		}
	}
	return snap, nil
}

func (c *Client) InspectShare(ctx context.Context, link string) ([]storage.RemoteFile, error) {
	snap, err := c.readShare(ctx, storage.AcquireRequest{SourceURL: link}, true)
	if err != nil {
		return nil, err
	}
	files, ok := selectableShareRoots(snap)
	if !ok || len(files) == 0 {
		return nil, storage.ErrShareSelectionUnproven
	}
	return files, nil
}

func (c *Client) acquireShare(ctx context.Context, req storage.AcquireRequest, selectFiles storage.SelectShareFiles) (storage.AcquireResult, error) {
	snap, err := c.readShare(ctx, req, selectFiles != nil)
	if err != nil {
		return storage.AcquireResult{}, err
	}
	shareCode, receiveCode := parseShareCredentials(req.SourceURL, req.AccessCode)
	var fileIDs []string
	if selectFiles == nil {
		fileIDs = extractShareRootIDs(snap)
	} else {
		// Use the same single snapshot already required by normal acquisition.
		// Never query child directories or another account/share.
		files, ok := selectableShareRoots(snap)
		if !ok {
			return storage.AcquireResult{}, storage.ErrShareSelectionUnproven
		}
		fileIDs, err = selectFiles(ctx, files)
		if err != nil {
			return storage.AcquireResult{}, err
		}
		if !validShareSubset(files, fileIDs) {
			return storage.AcquireResult{}, storage.ErrShareSelectionUnproven
		}
	}
	if len(fileIDs) == 0 {
		return storage.AcquireResult{}, errors.New("115 share snapshot returned zero files")
	}
	form := url.Values{
		"share_code":   {shareCode},
		"receive_code": {receiveCode},
		"cid":          {req.TargetDirID},
		"file_id":      {strings.Join(fileIDs, ",")},
	}
	sent := false
	recv, err := c.doJSONDecoded(ctx, PriorityP05Express, http.MethodPost, c.cfg.WebAPIBase+"/share/receive", form, nil, nil, func(c context.Context) error {
		if req.BeforeReceive != nil {
			if err := req.BeforeReceive(c); err != nil {
				return err
			}
		}
		sent = true
		return nil
	})
	if err != nil {
		if !sent || errors.Is(err, operationgate.ErrRevoked) {
			return storage.AcquireResult{}, fmt.Errorf("%w: %w", ErrSharePreflight, err)
		}
		return storage.AcquireResult{}, fmt.Errorf("%w: %w", ErrReceiveUnknown, err)
	}
	if !truthyState(recv["state"]) {
		if stringField(recv, "errno", "errcode", "code") == "4100024" {
			return storage.AcquireResult{}, fmt.Errorf("%w: existing receive does not prove the requested destination", ErrReceiveUnknown)
		}
		err := classifyShareErr(recv)
		if errors.Is(err, ErrShareExpired) || errors.Is(err, ErrAccessCodeInvalid) {
			return storage.AcquireResult{}, err
		}
		return storage.AcquireResult{}, fmt.Errorf("%w: %w", ErrReceiveUnknown, err)
	}
	return storage.AcquireResult{ProviderTaskID: shareCode, Completed: true}, nil
}

func (c *Client) acquireOffline(ctx context.Context, req storage.AcquireRequest) (storage.AcquireResult, error) {
	form := url.Values{
		"url":        {req.SourceURL},
		"wp_path_id": {req.TargetDirID},
	}
	endpoint := c.cfg.OfflineBase + "/web/lixian/?ct=lixian&ac=add_task_url"
	sent := false
	payload, err := c.doJSONDecoded(ctx, PriorityP05Express, http.MethodPost, endpoint, form, nil, nil, func(c context.Context) error {
		if req.BeforeReceive == nil {
			return errors.New("offline submission permit missing")
		}
		if err := req.BeforeReceive(c); err != nil {
			return err
		}
		sent = true
		return nil
	})
	if err != nil {
		if !sent || errors.Is(err, operationgate.ErrRevoked) {
			return storage.AcquireResult{}, fmt.Errorf("%w: %w", ErrSharePreflight, err)
		}
		return storage.AcquireResult{}, fmt.Errorf("%w: %w", ErrReceiveUnknown, err)
	}
	code := stringField(payload, "errno", "errcode", "code")
	if !truthyState(payload["state"]) {
		if code == "10004" {
			return storage.AcquireResult{}, fmt.Errorf("%w: code=%s", ErrOfflineRejected, code)
		}
		// An existing task or other refusal does not prove which directory
		// or credentials were used; do not infer a reusable receipt.
		return storage.AcquireResult{}, fmt.Errorf("%w: offline submit unconfirmed", ErrReceiveUnknown)
	}
	id := stringField(payload, "info_hash", "task_id", "id")
	if id == "" {
		return storage.AcquireResult{}, fmt.Errorf("%w: offline receipt missing", ErrReceiveUnknown)
	}
	return storage.AcquireResult{ProviderTaskID: id, Completed: false}, nil
}

func (c *Client) PollOffline(ctx context.Context, providerTaskID string) (float64, bool, error) {
	q := url.Values{"ac": {"task_lists"}, "page": {"1"}, "page_size": {"100"}}
	payload, err := c.doJSON(ctx, PriorityP1Background, http.MethodGet, c.cfg.OfflineBase+"/?"+q.Encode(), nil, nil)
	if err != nil {
		return 0, false, err
	}
	tasks, ok := payload["tasks"].([]any)
	if !truthyState(payload["state"]) || !ok || strings.TrimSpace(providerTaskID) == "" {
		return 0, false, errors.New("115 offline task status unverified")
	}
	for _, raw := range tasks {
		row, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		id := stringField(row, "info_hash", "task_id", "id")
		if id != providerTaskID {
			continue
		}
		status := stringField(row, "status")
		percent := float64(int64Field(row, "percentDone", "progress"))
		switch status {
		case "2", "11", "completed":
			return 100, true, nil
		case "9", "failed":
			return percent, false, errors.New("115 offline task failed")
		case "0", "1", "processing", "pending":
			return percent, false, nil
		default:
			return 0, false, errors.New("115 offline task status unverified")
		}
	}
	return 0, false, errors.New("115 offline task not observed")
}

func normalize115Path(p string) string {
	clean := strings.TrimSpace(strings.ReplaceAll(p, "/根目录", ""))
	if clean == "" || clean == "/" {
		return "/"
	}
	if !strings.HasPrefix(clean, "/") {
		clean = "/" + clean
	}
	return strings.TrimRight(clean, "/")
}

func parseShareCredentials(rawURL, explicitCode string) (string, string) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return "", explicitCode
	}
	shareCode := ""
	if strings.EqualFold(u.Scheme, "code115") {
		shareCode = strings.Trim(u.Host+u.Path, "/")
	} else if idx := strings.Index(u.Path, "/s/"); idx >= 0 {
		rest := u.Path[idx+3:]
		shareCode = strings.Split(rest, "/")[0]
	}
	code := strings.TrimSpace(explicitCode)
	if code == "" {
		q := u.Query()
		for _, k := range []string{"password", "pwd", "code", "receive_code", "p"} {
			if v := q.Get(k); v != "" {
				code = v
				break
			}
		}
	}
	return shareCode, code
}

func extractShareRootIDs(snap map[string]any) []string {
	var rows []any
	if dataMap, ok := snap["data"].(map[string]any); ok {
		if list, ok := dataMap["list"].([]any); ok {
			rows = list
		}
	} else if list, ok := snap["data"].([]any); ok {
		rows = list
	}
	ids := make([]string, 0, len(rows))
	for _, raw := range rows {
		row, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		fid, fOK := shareID(row["fid"])
		alt, aOK := shareID(row["file_id"])
		cid, cOK := shareID(row["cid"])
		generic, gOK := shareID(row["id"])
		if !fOK || !aOK || !cOK || !gOK {
			return nil
		}
		var id string
		if fid != "" || alt != "" {
			id = fid
			if id == "" {
				id = alt
			}
			if alt != "" && alt != id || generic != "" && generic != id || cid != "" && cid != "0" {
				return nil
			}
		} else {
			id = cid
			if id == "" {
				id = generic
			}
			if generic != "" && generic != id {
				return nil
			}
		}
		isFile := fid != "" || alt != ""
		if flag, present, ok := shareFlag(row["file_type"]); !ok || present && flag != isFile {
			return nil
		}
		for _, key := range []string{"is_dir", "isDir", "is_directory", "isDirectory"} {
			if flag, present, ok := shareFlag(row[key]); !ok || present && flag == isFile {
				return nil
			}
		}
		for _, key := range []string{"parent_id", "parentId", "parent_cid", "parentCid", "pid"} {
			if v, present := row[key]; present {
				parent, ok := shareID(v)
				if !ok || parent != "0" {
					return nil
				}
			}
		}
		if _, ok := shareName(row); !ok {
			return nil
		}
		if id != "" {
			ids = append(ids, id)
		}
	}
	return ids
}

func classifyShareErr(payload map[string]any) error {
	msg := extractMessage(payload)
	switch {
	case strings.Contains(msg, "访问码") || strings.Contains(msg, "提取码"):
		return fmt.Errorf("%w: %s", ErrAccessCodeInvalid, msg)
	case strings.Contains(msg, "登录") || strings.Contains(msg, "会话") || strings.Contains(strings.ToLower(msg), "cookie"):
		return ErrAuthExpired
	case explicitlyExpiredShare(msg):
		return fmt.Errorf("%w: %s", ErrShareExpired, msg)
	default:
		return fmt.Errorf("115 share error: %s", msg)
	}
}

// A cancelled operation or expired account/session is not proof that a share
// is permanently dead. Unknown refusal text stays non-authoritative.
func explicitlyExpiredShare(msg string) bool {
	for _, phrase := range []string{"分享已过期", "分享已失效", "分享已取消", "分享已被取消", "取消了分享", "取消了该分享", "分享链接已失效", "分享链接已过期", "分享链接已取消", "分享文件已过期", "分享文件已失效", "链接已失效", "链接已过期"} {
		if strings.Contains(msg, phrase) {
			return true
		}
	}
	return false
}

func hasChallengeHeader(h http.Header) bool {
	for _, value := range h.Values("CF-Mitigated") {
		for _, token := range strings.Split(value, ",") {
			if strings.EqualFold(strings.TrimSpace(token), "challenge") {
				return true
			}
		}
	}
	return false
}

func hasRiskMessage(payload map[string]any) bool {
	// A generic error/code field must not shadow an explicit CAPTCHA message.
	for _, key := range []string{"error", "message", "msg", "error_msg"} {
		if s, ok := payload[key].(string); ok && isRiskMessage(s) {
			return true
		}
	}
	return false
}

func isRiskMessage(msg string) bool {
	return strings.Contains(msg, "验证") || strings.Contains(msg, "异常操作") || strings.Contains(msg, "风控") || strings.Contains(strings.ToLower(msg), "captcha")
}

func isHTMLChallenge(contentType string, raw []byte) bool {
	if !strings.Contains(strings.ToLower(contentType), "text/html") && !strings.HasPrefix(strings.TrimSpace(string(raw)), "<") {
		return false
	}
	return isRiskMessage(string(raw))
}

func truthyState(v any) bool {
	switch t := v.(type) {
	case bool:
		return t
	case json.Number:
		return t.String() == "1"
	case float64:
		return t == 1
	case string:
		return t == "1" || strings.EqualFold(t, "true")
	default:
		return false
	}
}

func extractMessage(m map[string]any) string {
	return stringField(m, "error", "message", "msg", "error_msg")
}

func stringField(m map[string]any, keys ...string) string {
	for _, k := range keys {
		v, ok := m[k]
		if !ok || v == nil {
			continue
		}
		switch t := v.(type) {
		case string:
			if strings.TrimSpace(t) != "" {
				return strings.TrimSpace(t)
			}
		case json.Number:
			return t.String()
		case float64:
			return strconv.FormatInt(int64(t), 10)
		case int:
			return strconv.Itoa(t)
		}
	}
	return ""
}

func int64Field(m map[string]any, keys ...string) int64 {
	for _, k := range keys {
		v, ok := m[k]
		if !ok || v == nil {
			continue
		}
		switch t := v.(type) {
		case json.Number:
			if n, err := t.Int64(); err == nil {
				return n
			}
		case float64:
			return int64(t)
		case int64:
			return t
		case string:
			if n, err := strconv.ParseInt(strings.TrimSpace(t), 10, 64); err == nil {
				return n
			}
		}
	}
	return 0
}
