package api

import (
	"slices"
	"strings"
)

// Job functions classify the persistent job's purpose, not a transient stage
// or inferred result. This is the same seven-value vocabulary as JobSummary.
// Compound orchestration and unknown historical job kinds remain system jobs:
// their exact kind is preserved; we cannot infer a transfer from their name.
var jobKindsByFunction = map[string][]string{
	"search":   {"resource_refresh", "resource_refresh_item", "pack_scan"},
	"transfer": {"pack_delivery"},
	"organize": {"temp_organize_preview"},
	"strm":     {"strm_generate_preview", "strm_generate_apply"},
	"delivery": {"confirm_file", "temp_import_run", "temp_import_group_action"},
	"sync":     {"telegram_sync", "telegram_index_recent", "telegram_access_codes_backfill", "telegram_access_codes_reconcile", "episode_identity_sync", "library_scrape", "metadata_rebuild", "library_scan", "asset_inventory_scan"},
	// subscription_reconcile, upgrade_run, asset_root_register, video_size_collect
	// and player_subscription_change are broad system operations, not one of
	// the individual pipeline stages. All other historical/unknown kinds use
	// this catch-all too.
	"system": nil,
}

func jobFunction(kind string) string {
	for group, kinds := range jobKindsByFunction {
		if slices.Contains(kinds, kind) {
			return group
		}
	}
	return "system"
}

// Keep the classification and SQL filter derived from a single definition.
// Filtering is done on the immutable kind before LIMIT/cursor, not on the
// page of already formatted rows. Unknown non-empty filters match nothing,
// like unknown states, rather than silently widening the result.
func jobFunctionPredicate(group string) (string, []any) {
	if group == "" {
		return "", nil
	}
	kinds, known := jobKindsByFunction[group]
	if !known {
		return " AND 0", nil
	}
	op := " IN "
	if group == "system" {
		op = " NOT IN "
		for name, members := range jobKindsByFunction {
			if name != group {
				kinds = append(kinds, members...)
			}
		}
		slices.Sort(kinds)
	}
	args := make([]any, len(kinds))
	params := make([]string, len(kinds))
	for i, kind := range kinds {
		args[i], params[i] = kind, "?"
	}
	return " AND job_kind" + op + "(" + strings.Join(params, ",") + ")", args
}

func newJobCounts() map[string]int {
	return map[string]int{"queued": 0, "running": 0, "waitingUser": 0, "waitingResource": 0, "waitingRetry": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "active": 0, "attention": 0}
}
