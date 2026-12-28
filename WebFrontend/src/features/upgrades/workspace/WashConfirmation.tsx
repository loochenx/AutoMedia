import { Button } from "@/components/ui/button";
import { useEffect, useState } from "react";
import { Dialog, ErrorState, Loading } from "../../../shared/ui";
import { PlanDetails, PlanFacts, RetainedDetails } from "./WashFacts";
import { washTargets, scopeLabel, bytesLabel, type WorkspaceFacts } from "./workspaceModel";
import type { FrozenPreview } from "./washExecution";

const unavailable: Record<NonNullable<FrozenPreview["unavailableReason"]>, string> = {
  execution_disabled: "暂不能执行换版。",
  acquisition_not_ready: "暂不能获取资源，原版不变。",
  insufficient_evidence: "资源证据不足，原版不变。",
  active_batch: "已有未完成的换版任务。",
  account_blocked: "云端暂不可获取，原版不变。",
  budget_exceeded: "超出获取额度，原版不变。",
};

export function futureDeadline(value?: string | null) {
  const stamp = value ? Date.parse(value) : NaN;
  return Number.isFinite(stamp) && stamp > Date.now();
}
const dateTime = (value: string) => {
  const d = new Date(value);
  return Number.isNaN(d.valueOf()) ? "未知" : d.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
};
export const labelScope = (facts: Pick<WorkspaceFacts, "scope" | "season">) =>
  facts.scope === "movie" ? "本片" : facts.scope === "series" ? "整剧" : facts.season == null ? "本季" : scopeLabel(facts.season);

export function WashConfirmation({ title, facts, preview, loading, error, blocked, submitting, onConfirm, onClose, onReload }: {
  title: string; facts: WorkspaceFacts; preview?: FrozenPreview; loading?: boolean; error?: unknown;
  blocked?: boolean; submitting?: boolean; onConfirm?: (preview: FrozenPreview) => void; onClose: () => void; onReload?: () => void;
}) {
  const [expired, setExpired] = useState(false);
  useEffect(()=>{
    if(!preview)return;
    const end=Math.min(Date.parse(preview.expiresAt),Date.parse(preview.deadlineAt));
    if(!Number.isFinite(end))return;
    const timer=window.setTimeout(()=>setExpired(true),Math.max(0,Math.min(2**31-1,end-Date.now())));
    return ()=>window.clearTimeout(timer);
  },[preview]);

  const frozen = preview?.workspace || facts;
  const expiredNow = !!preview && (expired || !futureDeadline(preview.expiresAt) || !futureDeadline(preview.deadlineAt));
  const confirm = preview?.canConfirm === true && !preview.unavailableReason && !expiredNow && !loading && !error && !!onConfirm;
  const needsAcquisition = frozen.plan.groups.some(g => frozen.sources.find(s => s.id === g.sourceId)?.action === "acquire");
  const unit = frozen.kind === "tv" ? "集" : "部";
  const label = needsAcquisition ? "确认获取并换版" : "确认换用已有文件";
  return <Dialog title={confirm ? "确认换版" : "换版预览"} presentation="sheet" initialFocus="[data-wash-cancel]" className="wash-dialog" onClose={onClose}>
    <p className="muted">{title} · {labelScope(frozen)}</p>
    {frozen.goal && <strong>{washTargets[frozen.goal]}</strong>}
    {loading ? <Loading>正在核对换版清单…</Loading> : error ? <ErrorState error={error}/> : <>
      <PlanFacts facts={frozen} confirming={confirm} />
      {frozen.inventory.missing !== null && frozen.inventory.missing > 0 && <p className="muted">缺{frozen.inventory.missing}{unit}不参与。</p>}
      <PlanDetails facts={frozen} />
      {preview && <dl className="wash-summary">
        <div><dt>获取额度</dt><dd>{bytesLabel(preview.maxAdditionalBytes)}</dd></div>
        <div><dt>截止时间</dt><dd>{dateTime(preview.deadlineAt)}</dd></div>
      </dl>}
      <RetainedDetails facts={frozen}/>
      {!confirm && <div className="wash-notes">
          {expiredNow ? <p role="alert">预览已过期，请重新预览。</p> : preview?.unavailableReason ? <p>{unavailable[preview.unavailableReason] || "暂不能执行换版。"}</p> : <p>仅预览，未获取或换版。</p>}
        </div>}
    </>}
    <div className="button-row dialog-footer">
      {confirm && <div className="wash-consent-note"><p>剧集或规格不符，保留原版。不发起付费操作。</p>
        <p>换版后旧版保留7天；旧版失效或再次换版后不可撤销。</p></div>}
      <Button variant="outline" type="button" data-wash-cancel onClick={onClose}>{confirm ? "取消" : "返回"}</Button>
      {(!!error || expiredNow) && onReload && <Button variant="outline" type="button" onClick={onReload}>重新预览</Button>}
      {confirm && preview && <Button type="button" disabled={blocked || submitting}
        onClick={() => { if (!futureDeadline(preview.expiresAt) || !futureDeadline(preview.deadlineAt)) { setExpired(true); return; } onConfirm?.(preview); }}>
        {submitting ? "正在提交…" : label}
      </Button>}
    </div>
  </Dialog>;
}
