import { Button } from "@/components/ui/button";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { api } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { ActionNotice, Dialog } from "../../../shared/ui";
import type { InventoryOverview } from "../../../types";
import { dateTimeLabel } from "../../../uiLabels";

type InventoryRoot = InventoryOverview["roots"][number];

function frequency(root: InventoryRoot) {
  const seconds = root.schedule.intervalSeconds;
  return seconds % 60 ? `每 ${seconds} 秒` : `每 ${seconds / 60} 分钟`;
}

function scheduleChange(root: InventoryRoot, enabled: boolean) {
  if (enabled) return `${frequency(root)}的后续扫描将停止，已开始的扫描不受影响。`;
  return root.schedule.intervalSeconds === 900
    ? "每 15 分钟安排一次扫描（如 10:07 启用，首次排在 10:15）。"
    : `从下次计划时间起，${frequency(root)}扫描一次。`;
}

function scheduleStatus(root: InventoryRoot) {
  if (!root.schedule.enabled) return "定时扫描已停用";
  const next = root.schedule.nextScanAt;
  return `${frequency(root)}扫描${next ? ` · 下次 ${dateTimeLabel(next)}` : ""}`;
}

// Browsing files or versions must never reconfigure the scheduler.
export function InventoryScheduleSummary({ root }: { root: InventoryRoot }) {
  const location = useLocation();
  const origin = location.pathname + location.search;
  const list = usePosterListReturn(origin, 1);
  return <section ref={list.grid} aria-label="定时扫描" className="inventory-schedule-inline">
    <span>{scheduleStatus(root)}</span>{" "}
    <Link to={`/system/maintenance?inventoryRoot=${encodeURIComponent(root.id)}`}
      state={{ inventoryOrigin: origin, posterReturnKey: list.returnKey }}
      data-poster-id={root.id} onClick={event => {
        if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) list.remember(root.id);
      }}>管理扫描计划</Link>
  </section>;
}

export function InventoryScheduleToggle({ root }: { root: InventoryRoot }) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const [intent, setIntent] = useState<{ id: string; path: string; seconds: number; enabled: boolean } | null>(null);
  const enabled = Boolean(root.schedule.enabled);
  const unchanged = intent && intent.id === root.id && intent.path === root.path &&
    intent.seconds === root.schedule.intervalSeconds && intent.enabled === enabled;
  const label = enabled ? "停用定时扫描" : "启用定时扫描";
  function confirm() {
    if (!unchanged || !intent || action.busy) return;
    const target = !intent.enabled;
    setIntent(null);
    void action.run(async () => {
      const result = await api(`/api/v1/assets/roots/${encodeURIComponent(intent.id)}/schedule`, {
        method: "PUT", body: JSON.stringify({ enabled: target }),
      });
      await client.invalidateQueries({ queryKey: ["asset-inventory"] });
      return result;
    }, target ? "定时扫描已启用" : "定时扫描已停用");
  }
  return <>
    <ActionNotice feedback={action.feedback} />
    <div className="list-row">
      <div><strong className="break-all">{root.path}</strong><p>{scheduleStatus(root)}</p></div>
      <Button variant="outline" type="button" aria-disabled={action.busy} onClick={event => {
        if (action.busy) return;
        event.currentTarget.focus({ preventScroll: true });
        setIntent({ id: root.id, path: root.path, seconds: root.schedule.intervalSeconds, enabled });
      }}>{label}</Button>
    </div>
    {intent && <Dialog title={unchanged ? label + "？" : "扫描计划已变化"} presentation="sheet" onClose={() => setIntent(null)}>
      {unchanged ? <>
        <p className="break-all">{intent.path} · {scheduleChange(root, enabled)}</p>
        <div className="button-row">
          <Button variant="outline" type="button" onClick={() => setIntent(null)}>取消</Button>
          <Button type="button" variant={enabled ? "destructive" : "default"} disabled={action.busy} onClick={confirm}>
            {enabled ? "确认停用" : "确认启用"}
          </Button>
        </div>
      </> : <><p>请重新核对目录和计划。</p><Button variant="outline" type="button" onClick={() => setIntent(null)}>返回计划</Button></>}
    </Dialog>}
  </>;
}
