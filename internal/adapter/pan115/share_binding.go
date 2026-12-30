package pan115

// The authenticated request is already pinned to one share code. A provider
// response that explicitly declares its source (including inside nested data
// or per-file objects) must consistently echo that exact code; absence alone
// is allowed by the existing /share/snap contract. Never accept "another"
// share by prioritizing the root field over a contradictory nested field.
func selectedSnapshotBound(value any, shareCode, receiveCode string) bool {
	switch v := value.(type) {
	case map[string]any:
		for k, field := range v {
			switch k {
			case "share_code", "shareCode":
				text, ok := field.(string)
				if !ok || text != shareCode {
					return false
				}
			case "receive_code", "receiveCode":
				text, ok := field.(string)
				if !ok || text != receiveCode {
					return false
				}
			}
			if !selectedSnapshotBound(field, shareCode, receiveCode) {
				return false
			}
		}
	case []any:
		for _, item := range v {
			if !selectedSnapshotBound(item, shareCode, receiveCode) {
				return false
			}
		}
	}
	return true
}

// A declared root/pagination binding cannot contradict the single root
// request. Per-row directory cid is intentionally handled by the leaf parser.
func selectedSnapshotRootBound(snap map[string]any) bool {
	containers := []map[string]any{snap}
	if data, ok := snap["data"].(map[string]any); ok {
		containers = append(containers, data)
	}
	for _, container := range containers {
		for _, key := range []string{"cid", "root_cid", "rootCid", "offset"} {
			if v, present := container[key]; present {
				value, ok := shareID(v)
				if !ok || value != "0" {
					return false
				}
			}
		}
	}
	return true
}
