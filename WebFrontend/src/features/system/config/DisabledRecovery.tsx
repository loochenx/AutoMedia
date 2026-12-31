import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { api, patch, ApiError } from "../../../api";
import { ErrorState } from "../../../shared/ui";
import type { components } from "../../../generated/api";

type Entry = components["schemas"]["DisabledRecoveryItem"];
type Group = Entry["group"];
const hints: Record<Group, string> = {
  telegram_channels: "启用前需核对当前 Telegram 账号。",
  external_sources: "启用前需核对来源连接。",
  operation_schedule: "旧计划不会执行，需重新配置。",
  inventory_schedule: "旧扫描不会执行，需核对媒体目录。",
};
const labels: Record<Group, string> = {
  telegram_channels: "旧版停用频道",
  external_sources: "旧版停用来源",
  operation_schedule: "旧版停用计划",
  inventory_schedule: "旧版停用扫描",
};
export function useDisabledRecovery(group: Group) {
  const url = `/api/v1/config/disabled-recovery/${group}`;
  return useQuery({
    queryKey: ["disabled-recovery", group],
    queryFn: ({ signal }) => api<Entry[]>(url, { signal }),
  });
}
type DisabledRecoveryQuery = ReturnType<typeof useDisabledRecovery>;
export function DisabledRecovery({ group, list, card = false }: {
  group: Group;
  list: DisabledRecoveryQuery;
  card?: boolean;
}) {
  const url = `/api/v1/config/disabled-recovery/${group}`;
  const [edit, setEdit] = useState<{ row: Entry; title: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null);
  const [stale, setStale] = useState(false);
  if (list.error) return <ErrorState error={list.error}
    action={<Button variant="outline" onClick={() => void list.refetch()}>重新读取旧配置</Button>} />;
  if (!Array.isArray(list.data) || list.data.length === 0) return null;
  const rows = list.data;
  function closeEdit() {
    setEdit(null);
    setStale(false);
    setMessage(null);
  }
  async function save() {
    if (!edit || busy || stale || !edit.title.trim()) return;
    setBusy(true);
    setMessage(null);
    try {
      await patch(`${url}/${edit.row.id}`, { title: edit.title.trim(), editVersion: edit.row.editVersion });
      setEdit(null);
      setMessage({ text: "名称已保存", error: false });
      await list.refetch();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setStale(true);
        setMessage({ text: "名称已变更，请取消后重新编辑。", error: true });
        await list.refetch();
      } else {
        setMessage({ text: "未能保存名称，请重试。", error: true });
      }
    } finally {
      setBusy(false);
    }
  }
  const content = <section aria-label={labels[group]}>
    <details>
      <summary>{labels[group]} · {rows.length}</summary>
      <p className="muted">{hints[group]}</p>
      {message && <p role={message.error ? "alert" : "status"}>{message.text}</p>}
      <div className="system-status-list">{rows.map(row => <article className="list-row" key={row.id}>
        {edit?.row.id === row.id ? <form onSubmit={e => { e.preventDefault(); void save(); }}>
          <Label>显示名称<Input value={edit.title} maxLength={240} disabled={busy || stale}
            onChange={e => setEdit({ ...edit, title: e.target.value })} /></Label>
          <div className="button-row">
            <Button type="submit" disabled={busy || stale || !edit.title.trim()}>保存</Button>
            <Button type="button" variant="outline" disabled={busy} onClick={closeEdit}>取消</Button>
          </div>
        </form> : <>
          <div><strong>{row.title}</strong><p>已停用</p>
            {row.cron && <p>{row.cron} · {row.zone}</p>}
            {row.intervalSeconds && <p>每 {row.intervalSeconds} 秒</p>}
          </div>
          <Button type="button" variant="outline" disabled={busy || edit !== null}
            aria-label={`修改名称：${row.title}`}
            onClick={() => { closeEdit(); setEdit({ row, title: row.title }); }}>改名</Button>
        </>}
      </article>)}</div>
    </details>
  </section>;
  return card ? <CardSection>{content}</CardSection> : content;
}
