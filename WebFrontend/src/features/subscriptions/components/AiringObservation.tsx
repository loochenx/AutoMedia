import type { SubscriptionDetail } from "../../../types";
import { dateTimeLabel, episodeCode } from "../../../uiLabels";

type Observation = NonNullable<SubscriptionDetail["airingObservation"]>;

// Keep the independently observed schedule away from transfer/action buttons.
export function AiringObservation({ observation: o }: {observation: Observation}) {
  if (o.state === "unknown" || o.state === "stale") {
    return <p className="muted">{o.state === "stale" ? "TMDB 播出表待更新。" : "尚无可用的 TMDB 播出表。"}</p>;
  }
  return <details className="secondary-details">
    <summary>TMDB 播出核对 · {o.state === "partial" ? "部分已核实" : "已核实"}</summary>
    <p>已播 {o.aired} 集，{o.unregistered.length} 集未见入库记录。此处不会发起补集。</p>
    {o.unregistered.length > 0 && <p className="break-all">{o.unregistered.map(e => episodeCode(e.season, e.episode)).join("、")}</p>}
    {o.held > 0 && <p>保留历史转存保护：{o.held} 集。</p>}
    {o.unverified > 0 && <p>库存记录待核实：{o.unverified} 集。</p>}
    {o.asOf && <p className="muted">核对时间：{dateTimeLabel(o.asOf)}</p>}
  </details>;
}
