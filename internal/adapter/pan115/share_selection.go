package pan115

import (
	"math"
	"regexp"
	"strconv"
	"strings"

	"automedia/internal/adapter/storage"
)

var exactShareID = regexp.MustCompile(`^[1-9][0-9]{0,30}$`)

func shareFileID(v any) string {
	switch x := v.(type) {
	case string:
		if exactShareID.MatchString(x) {
			return x
		}
	case float64:
		// The legacy JSON decoder uses float64. Refuse IDs that may have lost
		// precision rather than accidentally receiving a different file.
		if x >= 1 && x < 1<<53 && math.Trunc(x) == x {
			return strconv.FormatInt(int64(x), 10)
		}
	}
	return ""
}

// Only flat file IDs explicitly present in the same response qualify. cid
// alone describes a directory/parent, not a selectable leaf file. Duplicate
// IDs (including collisions with directory IDs) are ambiguous and excluded.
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
	seen := map[string]int{}
	out := make([]storage.RemoteFile, 0, len(rows))
	for _, raw := range rows {
		row, ok := raw.(map[string]any)
		if !ok {
			return nil, false
		}
		fid, alt := shareFileID(row["fid"]), shareFileID(row["file_id"])
		// A supported 115 share/snap leaf is identified by fid, as verified in
		// the previous adapter protocol. Alternative generic id fields are not proof.
		if fid != "" {
			seen[fid]++
		} else if alt != "" {
			seen[alt]++
		} else if id := shareFileID(row["cid"]); id != "" {
			seen[id]++
		} else if id := shareFileID(row["id"]); id != "" {
			seen[id]++
		}
		if alt != "" && fid != alt {
			seen[alt]++
			continue
		}
		// Some directory responses include a generic id; never assume it is a file.
		if fid == "" || stringField(row, "file_type") == "0" || truthyState(row["is_dir"]) || truthyState(row["isDir"]) {
			continue
		}
		name := stringField(row, "n", "name")
		if name == "" || strings.ContainsAny(name, "/\\\x00") {
			continue
		}
		if a := stringField(row, "n"); a != "" && a != name {
			continue
		}
		if a := stringField(row, "name"); a != "" && a != name {
			continue
		}
		out = append(out, storage.RemoteFile{Provider: "pan115", RemoteID: fid, Name: name, SizeBytes: int64Field(row, "s", "size")})
	}
	filtered := out[:0]
	for _, f := range out {
		if seen[f.RemoteID] == 1 {
			filtered = append(filtered, f)
		}
	}
	return filtered, true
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
		if !allowed[id] || !exactShareID.MatchString(id) {
			return false
		}
		delete(allowed, id)
	}
	return true
}
