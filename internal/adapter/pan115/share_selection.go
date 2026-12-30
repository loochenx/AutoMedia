package pan115

import (
	"encoding/json"
	"math"
	"regexp"
	"strconv"
	"strings"

	"automedia/internal/adapter/storage"
)

var exactShareID = regexp.MustCompile(`^([1-9][0-9]{0,30}|0)$`)

// Empty/missing is distinct from malformed. The latter cannot safely be
// ignored: a second ID field may contradict the preferred field.
func shareID(v any) (id string, ok bool) {
	switch x := v.(type) {
	case nil:
		return "", true
	case string:
		if x == "" || exactShareID.MatchString(x) {
			return x, true
		}
	case json.Number:
		if exactShareID.MatchString(x.String()) {
			return x.String(), true
		}
	case float64:
		// Refuse IDs that may have lost precision in the JSON decoder.
		if x >= 0 && x < 1<<53 && math.Trunc(x) == x {
			return strconv.FormatInt(int64(x), 10), true
		}
	}
	return "", false
}

func shareFlag(v any) (flag bool, present bool, ok bool) {
	switch x := v.(type) {
	case nil:
		return false, false, true
	case bool:
		return x, true, true
	case string:
		switch strings.ToLower(x) {
		case "":
			return false, false, true
		case "1", "true":
			return true, true, true
		case "0", "false":
			return false, true, true
		}
	case json.Number:
		if x.String() == "0" || x.String() == "1" {
			return x.String() == "1", true, true
		}
	case float64:
		if x == 0 || x == 1 {
			return x == 1, true, true
		}
	}
	return false, true, false
}

func shareName(row map[string]any) (string, bool) {
	var name string
	for _, key := range []string{"n", "name", "file_name", "fileName"} {
		v := row[key]
		if v == nil {
			continue
		}
		s, ok := v.(string)
		if !ok {
			return "", false
		}
		if s == "" {
			continue
		}
		if strings.TrimSpace(s) == "" || strings.ContainsAny(s, "/\\\x00") || name != "" && name != s {
			return "", false
		}
		name = s
	}
	return name, true
}

// A selection is supported only for the root snapshot (request cid=0). A
// leaf must carry a consistent, explicit fid; cid=0 is its legitimate
// root parent. Folder cid is its own identity and cannot impersonate a
// previously listed leaf. All supplied ID/type/name fields must agree.
// Reject the full conflicting/malformed snapshot; never silently prefer a
// field, fall back to whole-share receive, or ask for another page/account.
func selectableShareRoots(snap map[string]any) ([]storage.RemoteFile, bool) {
	var rows []any
	if data, ok := snap["data"].(map[string]any); ok {
		rows, _ = data["list"].([]any)
	} else {
		rows, _ = snap["data"].([]any)
	}
	if len(rows) == 0 || len(rows) > 100 {
		return nil, false
	}
	seen := map[string]bool{}
	out := make([]storage.RemoteFile, 0, len(rows))
	for _, raw := range rows {
		row, ok := raw.(map[string]any)
		if !ok {
			return nil, false
		}
		fid, fOK := shareID(row["fid"])
		alternate, aOK := shareID(row["file_id"])
		generic, gOK := shareID(row["id"])
		cid, cOK := shareID(row["cid"])
		if !fOK || !aOK || !gOK || !cOK {
			return nil, false
		}
		leaf := fid != ""
		id := fid
		if leaf {
			if id == "0" || cid != "0" || alternate != "" && alternate != id || generic != "" && generic != id {
				return nil, false
			}
			for _, key := range []string{"parent_id", "parentId", "parent_cid", "parentCid", "pid"} {
				if v, exists := row[key]; exists {
					parent, ok := shareID(v)
					if !ok || parent != "0" {
						return nil, false
					}
				}
			}
		} else {
			// A file_id without fid is not a demonstrated leaf. A
			// directory cannot have a contradictory alternate identity.
			if alternate != "" {
				return nil, false
			}
			id = cid
			if id == "" {
				id = generic
			}
			if id == "" || id == "0" || generic != "" && generic != id {
				return nil, false
			}
		}
		if seen[id] {
			return nil, false
		}
		seen[id] = true
		// file_type=0 is a directory; 1 is a file. Accept no
		// unrecognized category/type as proof of an explicit leaf.
		if typ, present, ok := shareFlag(row["file_type"]); !ok || present && typ != leaf {
			return nil, false
		}
		for _, key := range []string{"is_dir", "isDir", "is_directory", "isDirectory"} {
			if dir, present, ok := shareFlag(row[key]); !ok || present && dir == leaf {
				return nil, false
			}
		}
		name, ok := shareName(row)
		if !ok {
			return nil, false
		}
		if !leaf || name == "" {
			continue
		}
		out = append(out, storage.RemoteFile{Provider: "pan115", RemoteID: id, Name: name, SizeBytes: int64Field(row, "s", "size")})
	}
	return out, true
}

func validShareSubset(observed []storage.RemoteFile, ids []string) bool {
	if len(ids) == 0 {
		return false
	}
	allowed := map[string]bool{}
	for _, f := range observed {
		allowed[f.RemoteID] = true
	}
	for _, id := range ids {
		if id == "0" || !allowed[id] || !exactShareID.MatchString(id) {
			return false
		}
		delete(allowed, id)
	}
	return true
}
