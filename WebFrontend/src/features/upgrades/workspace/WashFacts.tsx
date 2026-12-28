import { Label } from "@/components/ui/label";
import { NativeCheckbox, NativeRadio } from "@/components/ui/checkbox";
import { bytesLabel, emptyWashPlanLabel, episodeLabel, retainedMembers, type WorkspaceFacts, type Source } from "./workspaceModel";

export function Inventory({ facts }: { facts: WorkspaceFacts }) {
  const i = facts.inventory;
  const movie = facts.kind === "movie";
  return <div className="wash-stock">
    {facts.plan.unavailableReason === "inventory_unavailable" ? <strong>库存未核实</strong> :
      <><strong>{movie ? (i.present ? "已入库" : "未入库") : i.missing === null ? `已入库${i.present}集` : `已入库${i.present}/${i.present + i.missing}`}</strong>
        {!movie && <span>{i.missing === null ? "缺集数未知" : `缺${i.missing}集`}</span>}</>}
    {i.present > 0 && <details><summary>现有版本</summary><ul>
      {i.quality.filter(q => !["规格未知","规格未验证"].includes(q.label)).map(q => <li key={q.label}>{q.label} · {q.count}{movie ? "部" : "集"}</li>)}
      {i.unverified > 0 && <li>规格未验证 · {i.unverified}{movie ? "部" : "集"}</li>}
    </ul></details>}
  </div>;
}
export function SourcePicker({ facts, primary, extras, onChange }: {
  facts: WorkspaceFacts; primary: string; extras: string[];
  onChange: (primary: string, extras: string[]) => void;
}) {
  const names = (s: Source) => <span><strong>{s.name}</strong><small>{s.evidence === "verified" ? "规格已验证" : "标注符合，未验证"}</small></span>;
  const cost = (s: Source) => s.action === "reuse" ? "无需获取" : bytesLabel(s.additionalBytes);
  const main = facts.sources.find(s => s.id === primary);
  const supplements = main ? facts.sources.filter(s => s.id !== primary && s.episodes.some(ep => !main.episodes.includes(ep))) : [];
  const unit = facts.kind === "movie" ? "部" : "集";
  return <>
    <fieldset className="wash-options" aria-label="选择资源">
      {facts.sources.map(s => <Label key={s.id} className="wash-source">
        <NativeRadio name="wash-source" checked={s.id === primary} disabled={s.episodes.length === 0}
          onChange={() => onChange(s.id, [])} />
        {names(s)}<span className="wash-cost">可换{s.episodes.length}{unit}<small>{cost(s)}</small></span>
      </Label>)}
      {!facts.sources.length && <p className="muted">{emptyWashPlanLabel(facts)}</p>}
    </fieldset>
    {supplements.length > 0 && <fieldset className="wash-options"><legend>补充资源</legend>
      {supplements.map(s => <Label className="wash-source" key={s.id}>
        <NativeCheckbox checked={extras.includes(s.id)} onChange={e =>
          onChange(primary, e.target.checked ? [...extras, s.id] : extras.filter(id => id !== s.id))}/>
        {names(s)}<span>{cost(s)}</span>
      </Label>)}
    </fieldset>}
  </>;
}
export function PlanFacts({ facts, confirming=false }: { facts: WorkspaceFacts;confirming?:boolean }) {
  const { plan } = facts;
  const unresolved=retainedMembers(facts).some(row=>row.reason==="original_request_unconfirmed"||row.reason==="original_receipt_unconfirmed");
  const unit = facts.kind === "movie" ? "部" : "集";
  return <dl className="wash-metrics">
    {[[confirming?"本次换版":facts.goal === "4k_hdr10_hevc" ? "建议升级" : "建议换版", plan.episodeKeys.length + unit], [unresolved?"本次不换":"保留原版", plan.retained + unit], ["新增空间", bytesLabel(plan.additionalBytes)]].map(([k,v]) =>
      <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}
  </dl>;
}
export function PlanDetails({ facts }: { facts: WorkspaceFacts }) {
  return <div className="wash-list"><h3>换版清单</h3>
    {facts.plan.groups.map(group => {
      const source = facts.sources.find(s => s.id === group.sourceId);
      return <div className="wash-line" key={group.sourceId}>
        <strong>{source?.name || "来源未核实"}</strong>
        {source && <small>{source.action === "reuse" ? "已有文件" : "需获取"} · {source.evidence === "verified" ? "规格已验证" : "标注符合，未验证"}</small>}
        <span>{group.episodeKeys.map(key => episodeLabel(key, facts.scope)).join("、")}</span>
      </div>;
    })}
  </div>;
}

// Exact causes come from the server's installed-member projection rather than
// inferred metadata or candidate names. Missing episodes are separate.
const retainedLabels:Record<NonNullable<WorkspaceFacts["plan"]["retainedMembers"]>[number]["reason"],string>={
  inventory_unknown:"库存未核实",specs_unverified:"原版规格未核实",ownership_unverified:"文件归属未核实",
  active_batch:"已有未完成的换版",original_request_unconfirmed:"原操作结果未核实，已停止核查",
  original_receipt_unconfirmed:"原转存结果未核实，暂不能换版",goal_required:"未选择目标",
  goal_met:"已符合目标",quality_protected:"避免降级",no_eligible_source:"暂无已核实的可换资源",
  not_selected:"未选入本次换版",
};
export function RetainedDetails({facts}:{facts:WorkspaceFacts}){
  const members=retainedMembers(facts);
  if(!members.length)return null;
  return <details className="wash-retained">
    <summary>查看保留原因</summary>
    <ul className="wash-batch-members" aria-label="本次不换版原因">
      {members.map(row=><li key={row.episodeKey}><span>{episodeLabel(row.episodeKey,facts.scope)}</span>
        <span>{retainedLabels[row.reason]||"保留原因未核实"}</span></li>)}
    </ul>
  </details>;
}
