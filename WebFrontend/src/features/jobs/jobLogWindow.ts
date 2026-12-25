import type { JobDetail } from "../../types";
import { isFinishedJob } from "./presentation";

type Evidence = Pick<JobDetail, "kind" | "state" | "pipelineState" | "createdAt" | "startedAt" | "completedAt" | "events" | "error">;
const active = new Set(["queued", "running", "waiting_user", "waiting_resource", "waiting_retry"]);

// The logs API parses ISO timestamps. JS Date.parse alone also accepts values such
// as "1" or Feb 31, which the API would silently discard, reopening a bounded query.
function instant(value?: string | null) {
  const iso = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/;
  const day = value?.match(iso)?.[1];
  if (!day || !value || day.startsWith("0000")) return NaN;
  const midnight = new Date(day + "T00:00:00Z");
  if (!Number.isFinite(midnight.valueOf()) || midnight.toISOString().slice(0, 10) !== day) return NaN;
  return Date.parse(value);
}

function terminalLogState(job: Pick<Evidence, "kind" | "pipelineState" | "state">) {
  const pipeline = job.kind === "media_pipeline" ? job.pipelineState : null;
  // A held media failure can be displayed as waiting_user; its underlying run still ended.
  return pipeline && ["failed", "cancelled", "completed", "adopted"].includes(pipeline)
    ? pipeline : isFinishedJob(job.state) ? job.state : null;
}

/** A time filter on global logs, not a per-task trace. Never use updatedAt: edits can postdate execution. */
export function jobLogWindow(job: Evidence): {query?: URLSearchParams; note?: string} {
  const transitions = (job.events || []).filter(e => e.fromState && e.toState && e.fromState !== e.toState);
  const terminal = terminalLogState(job);
  const unavailable = terminal || job.error?.code === "historical_task"
    ? {note:"起止时间不完整，无法定位同期日志。"} : {};
  let start = job.startedAt || job.createdAt;
  // Media uses its creation time; job_run keeps its first lease time across a retry.
  // Either can span months. Only a new attempt's explicit transition can move since.
  const settled = (state?: string | null) => !!state && ["failed", "cancelled", "completed", "adopted", "succeeded"].includes(state);
  const last = transitions[transitions.length - 1];
  // Marking a previously failed episode as cancelled or adopted doesn't run it
  // for the days in between. Its dated change already lives in the local timeline.
  if (terminal && last?.toState === terminal && settled(last.fromState)) {
    return {note:"本次只更改了任务状态，没有重新执行。"};
  }
  let ended = false, missingRestart = false;
  for (const change of transitions) {
    const leavesTerminal = settled(change.fromState);
    if (leavesTerminal && !settled(change.toState)) {
      const resumed = instant(change.createdAt);
      missingRestart = !Number.isFinite(resumed) || resumed < instant(start);
      start = change.createdAt;
    } else if (ended || leavesTerminal) {
      missingRestart = true;
    }
    ended = settled(change.toState);
  }
  if (missingRestart || (ended && !terminal)) return unavailable;
  const since = instant(start);
  if (!start || !Number.isFinite(since)) return unavailable;
  const result = new URLSearchParams({ view: "logs", since: start });
  if (!terminal) return active.has(job.state) && job.error?.code !== "historical_task" ? {query:result} : unavailable;

  // Only an actual state change establishes when the current run ended. Same-state
  // notes, a linked child's result, an earlier failed attempt, and maintenance don't.
  const eventEnd = last?.toState === terminal ? last.createdAt : null;
  // pipeline_task.completed_at records entry into the library, not subsequent failure/cancellation.
  const mediaNonDelivery = job.kind === "media_pipeline" && (terminal === "failed" || terminal === "cancelled");
  const end = mediaNonDelivery ? eventEnd : job.completedAt || eventEnd;
  const until = instant(end);
  if (!end || !Number.isFinite(until) || until < since) return unavailable;
  result.set("until", end);
  return {query:result};
}
