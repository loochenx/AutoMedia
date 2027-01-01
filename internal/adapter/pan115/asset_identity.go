package pan115

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"path"
	"regexp"
	"strconv"
	"strings"

	"automedia/internal/adapter/storage"
)

// VerifySingleFile reads exactly the requested leaf metadata; it never lists
// directories, follows pagination, requests playback, or falls back to another
// source. Unsupported or incomplete provider envelopes remain unverified.
func (c *Client) VerifySingleFile(ctx context.Context, fid string) (storage.RemoteFile, error) {
	var out storage.RemoteFile
	if !regexp.MustCompile("^([0-9]{1,24})$").MatchString(fid) {
		return out, errors.New("invalid 115 file identifier")
	}
	q := url.Values{"file_id": {fid}}
	payload, err := c.doJSONDecoded(ctx, PriorityP2Maintenance, http.MethodGet, c.cfg.WebAPIBase+"/files/file?"+q.Encode(), nil, nil, func(raw []byte) (map[string]any, error) {
		dec := json.NewDecoder(strings.NewReader(string(raw)))
		dec.UseNumber()
		var v map[string]any
		e := dec.Decode(&v)
		return v, e
	})
	if err != nil {
		return out, err
	}
	if !truthyState(payload["state"]) {
		return out, errors.New("115 file metadata unverified")
	}
	data, ok := payload["data"].([]any)
	if !ok || len(data) != 1 {
		return out, errors.New("115 file metadata envelope ambiguous")
	}
	row, ok := data[0].(map[string]any)
	if !ok {
		return out, errors.New("115 file metadata invalid")
	}
	// Require exact string/decimal ID and explicit leaf type. Do not infer a
	// canonical full path from an unbound name or a directory fallback.
	scalar := func(k string) string {
		switch x := row[k].(type) {
		case string:
			return x
		case json.Number:
			return x.String()
		}
		return ""
	}
	id, parent, name, full, pc := scalar("file_id"), scalar("parent_id"), scalar("file_name"), scalar("file_path"), scalar("pick_code")
	sz, e := strconv.ParseInt(scalar("file_size"), 10, 64)
	if id != fid || parent == "" || name == "" || pc == "" || scalar("file_type") != "1" || e != nil || sz <= 0 ||
		!path.IsAbs(full) || path.Clean(full) != full || path.Base(full) != name || strings.ContainsAny(full, "\\\x00\n\r") {
		return out, errors.New("115 file identity incomplete")
	}
	return storage.RemoteFile{Provider: "pan115", RemoteID: id, ParentID: parent, Name: name, Path: full, SizeBytes: sz, ProviderMeta: map[string]string{"pickcode": pc}}, nil
}
