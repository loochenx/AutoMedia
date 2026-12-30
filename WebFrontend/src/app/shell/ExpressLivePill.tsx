import { Button } from "@/components/ui/button";
import { Dialog } from "../../shared/ui/Dialog";
import { Input } from "@/components/ui/input";
import { AlertTriangle, CheckCircle2, Loader2, Search, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

interface LiveActivity {
  kind: "stage" | "ready" | "circuit";
  title: string;
  message: string;
  actionLabel?: string;
  actionPath?: string;
}

const QUICK_COMMANDS = [
  { label: "添加新订阅 (TMDB)", keywords: "sub add tmdb 订阅 搜索", path: "/subscriptions/add" },
  { label: "待我处理 (收件箱)", keywords: "inbox decision todo 待办 决策", path: "/jobs/inbox" },
  { label: "缺集管理", keywords: "gaps missing 缺集 补集", path: "/subscriptions/gaps" },
  { label: "从消息批量补集", keywords: "message batch 消息 批量 补集", path: "/resources?action=message" },
  { label: "媒体库", keywords: "library media 媒体库 海报", path: "/library" },
  { label: "洗版中心", keywords: "wash upgrade 洗版 4k", path: "/library/upgrades" },
  { label: "人工入库 (临时目录)", keywords: "import temp 人工 入库 临时目录", path: "/library/import" },
  { label: "系统配置与 115 状态", keywords: "config 115 settings 配置 风控", path: "/system/config/115" },
];

export function ExpressLivePill() {
  const navigate = useNavigate();
  const [activity, setActivity] = useState<LiveActivity | null>(null);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [query, setQuery] = useState("");

  // Subscribe to v7 Go SSE stream; silently no-op when running against v6 backend.
  useEffect(() => {
    if (typeof EventSource === "undefined") return;
    let source: EventSource | null = null;
    try {
      source = new EventSource("/api/v7/events");
      source.addEventListener("order.stage", (ev) => {
        try {
          const parsed = JSON.parse((ev as MessageEvent).data);
          const p = parsed?.payload || {};
          if (p.lane === "express") {
            setActivity({
              kind: "stage",
              title: "极速开播快车道",
              message: String(p.message || "正在处理…"),
            });
          }
        } catch { /* ignore malformed event */ }
      });
      const onCompleted = (ev: Event) => {
        try {
          const parsed = JSON.parse((ev as MessageEvent).data);
          const p = parsed?.payload || {};
          // Older per-transfer receipts used "count". Never confuse a job's
          // aggregate count (which includes pre-existing files) with deliveries.
          const count = p.delivered_count ?? (p.transfer_id && !p.job_id ? p.count : undefined);
          const delivered = ev.type === "express.ready" && Number.isSafeInteger(count) && count > 0;
          const hasJob = typeof p.job_id === "string" && /^[a-zA-Z0-9_-]{1,128}$/.test(p.job_id);
          if (!hasJob && !delivered) return;
          setActivity({
            kind: "ready",
            title: delivered ? "已入库" : p.source === "prewarm" ? "补搜完成" : "作业已完成",
            message: delivered ? `本次入库 ${count} 集` : count === 0 ? "本次没有新入库的文件" : "可在作业详情查看结果",
            actionLabel: hasJob ? "查看作业" : delivered ? "查看媒体库" : undefined,
            actionPath: hasJob ? `/jobs/job:${p.job_id}` : delivered ? "/library" : undefined,
          });
        } catch { /* ignore malformed event */ }
      };
      source.addEventListener("express.ready", onCompleted);
      source.addEventListener("express.completed", onCompleted);
      source.addEventListener("pan115.circuit", (ev) => {
        try {
          const parsed = JSON.parse((ev as MessageEvent).data);
          const p = parsed?.payload || {};
          if (p.open) {
            setActivity({
              kind: "circuit",
              title: "115 风控保护已暂停后台",
              message: String(p.reason || "请前往 115 配置页扫码或验证恢复"),
              actionLabel: "前往处理",
              actionPath: "/system/config/115",
            });
          } else {
            setActivity(curr => (curr?.kind === "circuit" ? null : curr));
          }
        } catch { /* ignore malformed event */ }
      });
      // Native EventSource reconnects transient failures. The browser stops
      // on permanent responses such as 404; closing on any error drops live updates.
    } catch { /* optional SSE */ }
    return () => { source?.close(); };
  }, []);

  // Global Cmd+K / Ctrl+K quick command palette
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing) return;
      // close() dispatches a deferred close event; settle this keyboard
      // shortcut immediately so Escape followed by Cmd+K can reopen the palette.
      if (cmdOpen && e.key === "Escape" && e.target instanceof Element && e.target.closest('dialog[aria-label="快捷命令"]')) {
        e.preventDefault(); setCmdOpen(false); return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        if (!cmdOpen && document.querySelector("dialog[open]")) return;
        e.preventDefault();
        setCmdOpen(open => !open);
        setQuery("");
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [cmdOpen]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return QUICK_COMMANDS;
    return QUICK_COMMANDS.filter(item =>
      item.label.toLowerCase().includes(q) || item.keywords.toLowerCase().includes(q),
    );
  }, [query]);

  return <>
    {activity && (
      <aside
        role="status"
        aria-live="polite"
        className="fixed bottom-20 right-4 z-50 flex max-w-sm items-center gap-3 rounded-xl border border-border bg-popover/95 px-4 py-3 text-sm text-popover-foreground shadow-lg backdrop-blur md:bottom-5"
      >
        {activity.kind === "stage" && <Loader2 className="h-4 w-4 shrink-0 animate-spin text-primary" />}
        {activity.kind === "ready" && <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-500" />}
        {activity.kind === "circuit" && <AlertTriangle className="h-4 w-4 shrink-0 text-amber-500" />}
        <div className="min-w-0 flex-1">
          <div className="font-medium leading-tight">{activity.title}</div>
          <div className="truncate text-xs text-muted-foreground">{activity.message}</div>
        </div>
        {activity.actionPath && activity.actionLabel && (
          <Button
            size="sm"
            variant={activity.kind === "ready" ? "default" : "outline"}
            onClick={() => { navigate(activity.actionPath!); setActivity(null); }}
          >
            {activity.actionLabel}
          </Button>
        )}
        <Button size="icon" variant="ghost" className="h-6 w-6 shrink-0" aria-label="关闭提示" onClick={() => setActivity(null)}>
          <X className="h-3.5 w-3.5" />
        </Button>
      </aside>
    )}

    {cmdOpen && (
      <Dialog title="快捷命令" initialFocus="input" presentation="sheet" onClose={() => setCmdOpen(false)}>
          <div className="filter-search">
            <Search size={16} aria-hidden="true" />
            <Input value={query} onChange={e => setQuery(e.target.value)}
              aria-label="搜索快捷入口" placeholder="搜索快捷入口"
              onKeyDown={e => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing && filtered.length === 1) {
                  e.preventDefault(); setCmdOpen(false); navigate(filtered[0].path);
                }
              }} />
          </div>
          <div className="max-h-72 overflow-y-auto p-1.5">
            {filtered.length === 0 ? (
              <div className="px-3 py-6 text-center text-xs text-muted-foreground">没有匹配的快捷入口</div>
            ) : filtered.map(item => (
              <Button
                key={item.path}
                type="button"
                variant="ghost"
                className="flex h-auto w-full items-center justify-between rounded-lg px-3 py-2 text-left text-sm font-normal"
                onClick={() => { navigate(item.path); setCmdOpen(false); }}
              >
                <span>{item.label}</span>
              </Button>
            ))}
          </div>
      </Dialog>
    )}
  </>;
}
