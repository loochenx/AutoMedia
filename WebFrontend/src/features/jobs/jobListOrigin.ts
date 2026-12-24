import type { RowAnchor } from "../../shared/components/posterReturn";

// Only read-only queue navigation is inherited by a related job. Never forward
// a decision dialog, pending action, or arbitrary return URL to a new job.
type JobListState = {jobListPath?: string; jobSearch?: string; posterReturnKey?: string; rowAnchor?: RowAnchor};

export function relatedJobOrigin(state?: JobListState | null) {
  if (!state || !["/jobs", "/jobs/inbox", "/jobs/queue"].includes(state.jobListPath || "")) return undefined;
  return {jobListPath: state.jobListPath, jobSearch: state.jobSearch, posterReturnKey: state.posterReturnKey,
    rowAnchor: state.rowAnchor};
}
