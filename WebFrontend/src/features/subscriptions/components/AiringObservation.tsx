import type { SubscriptionDetail } from "../../../types";
import { dateTimeLabel, episodeCode } from "../../../uiLabels";

type Observation = NonNullable<SubscriptionDetail["airingObservation"]>;

// Keep the independently observed schedule away from transfer/action buttons.
export function AiringObservation({ observation: o }: {observation: Observation}) {
  const available = o.state === "complete" || o.state === "partial";
  const status = o.state === "complete" ? "已核实" : o.state === "partial" ? "部分已核实" : o.state === "stale" ? "待更新" : "待核实";
  if (!available && !o.unmatchedHeld && !o.wholeWorkHeld && !o.reviewRequired) {
    return <p className="muted">TMDB 播出表{o.state === "stale" ? "待更新" : "尚未核实"}。</p>;
  }
  return <details className="secondary-details">
    <summary>TMDB 播出核对 · {o.reviewRequired ? "已暂停" : status}</summary>
    {o.reviewRequired && <p>服务要求人工核实，已暂停自动查询。</p>}
    {available && <>
      <p>已播 {o.aired} 集，{o.unregistered.length} 集未见入库记录。此处不会发起补集。</p>
      {o.unregistered.length > 0 && <p className="break-all">{o.unregistered.map(e => episodeCode(e.season, e.episode)).join("、")}</p>}
      {o.unverifiedAiring > 0 && <p>播出信息待核实：{o.unverifiedAiring} 集。</p>}
    </>}
    {o.held > 0 && <p>保留历史转存保护：{o.held} 集（播出已核实）。</p>}
    {o.unmatchedHeld > 0 && <p>保留历史转存保护：{o.unmatchedHeld} 集（播出待核实）。</p>}
    {o.wholeWorkHeld && <p>作品存在未解除的历史转存保护。</p>}
    {o.unverified > 0 && <p>库存记录待核实：{o.unverified} 集。</p>}
    {o.asOf && <p className="muted">核对时间：{dateTimeLabel(o.asOf)}</p>}
  </details>;
}
