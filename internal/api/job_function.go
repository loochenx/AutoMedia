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
	// Ordinary subscription_reconcile, upgrade_run, asset_root_register, video_size_collect
	// and player_subscription_change are broad system operations, not one of
	// the individual pipeline stages. All other historical/unknown kinds use
	// this catch-all too.
	"system": nil,
}

// Reconciliation also carries explicitly scoped, search-only prewarm jobs.
// A gap request receipt is committed atomically with its jobs. Require an
// exact key, matching creation epoch and membership, not a prefix or title.
// Whole-subscription prewarm has a server-authored trigger source and the
// enqueue protocol's exact subscription-bound dedupe key. Failed jobs keep
// their initial payload; terminal summaries retain source/subscription_id.
// Corrupt or insufficient historical evidence falls back to system.
const reconcileSearchSQL = `CASE WHEN job_kind <> 'subscription_reconcile' THEN 0
 WHEN EXISTS (
   SELECT 1 FROM gap_refresh_receipt AS r
   WHERE r.request_key=substr(job_run.dedupe_key,13)
     AND job_run.dedupe_key='gap-refresh:'||r.request_key
     AND length(r.request_key)=64 AND r.request_key NOT GLOB '*[^0-9a-f]*'
     AND length(r.fingerprint)=64 AND r.fingerprint NOT GLOB '*[^0-9a-f]*'
     AND r.created_at=job_run.created_at AND json_type(r.job_ids_json)='array'
     AND EXISTS (SELECT 1 FROM json_each(r.job_ids_json) AS j WHERE j.type='text' AND j.value=job_run.id)
 ) THEN 1
 WHEN json_valid(payload_json) THEN COALESCE(
   json_type(payload_json,'$.source')='text' AND json_extract(payload_json,'$.source')='prewarm'
   AND json_type(payload_json,'$.subscription_id')='text' AND json_extract(payload_json,'$.subscription_id')<>''
   AND job_run.dedupe_key='reconcile:'||json_extract(payload_json,'$.subscription_id')
   AND COALESCE(json_extract(payload_json,'$.order_id'),'')='', 0)
 ELSE 0 END`

func jobFunction(kind string, reconcileSearch bool) string {
	if kind == "subscription_reconcile" && reconcileSearch {
		return "search"
	}
	for group, kinds := range jobKindsByFunction {
		if slices.Contains(kinds, kind) {
			return group
		}
	}
	return "system"
}

// Keep the classification and SQL filter derived from a single definition.
// Filtering is done on kind and the same durable evidence before LIMIT/cursor, not on the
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
	predicate := "job_kind" + op + "(" + strings.Join(params, ",") + ")"
	if group == "search" {
		predicate = "(" + predicate + " OR (" + reconcileSearchSQL + "))"
	} else if group == "system" {
		predicate += " AND NOT (" + reconcileSearchSQL + ")"
	}
	return " AND " + predicate, args
}

func newJobCounts() map[string]int {
	return map[string]int{"queued": 0, "running": 0, "waitingUser": 0, "waitingResource": 0, "waitingRetry": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "active": 0, "attention": 0}
}
