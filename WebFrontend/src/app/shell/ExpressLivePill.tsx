import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AlertTriangle, CheckCircle2, Command, Loader2, Play, Search, X } from "lucide-react";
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
      source.addEventListener("express.ready", (ev) => {
        try {
          const parsed = JSON.parse((ev as MessageEvent).data);
          const p = parsed?.payload || {};
          setActivity({
            kind: "ready",
            title: "已可播放",
            message: String(p.message || "STRM 已生成，可在 Emby 中播放"),
            actionLabel: "查看媒体库",
            actionPath: "/library",
          });
        } catch { /* ignore malformed event */ }
      });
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
      source.onerror = () => {
        // Avoid noisy reconnect loops when v7 SSE endpoint is absent.
        source?.close();
      };
    } catch { /* optional SSE */ }
    return () => { source?.close(); };
  }, []);

  // Global Cmd+K / Ctrl+K quick command palette
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCmdOpen(open => !open);
        setQuery("");
      } else if (e.key === "Escape" && cmdOpen) {
        setCmdOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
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
            {activity.kind === "ready" && <Play className="mr-1 h-3 w-3" />}
            {activity.actionLabel}
          </Button>
        )}
        <Button size="icon" variant="ghost" className="h-6 w-6 shrink-0" aria-label="关闭提示" onClick={() => setActivity(null)}>
          <X className="h-3.5 w-3.5" />
        </Button>
      </aside>
    )}

    {cmdOpen && (
      <div
        role="dialog"
        aria-modal="true"
        aria-label="快捷命令面板"
        className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 pt-24 backdrop-blur-xs"
        onClick={() => setCmdOpen(false)}
      >
        <div
          className="w-full max-w-md overflow-hidden rounded-xl border border-border bg-popover text-popover-foreground shadow-2xl"
          onClick={e => e.stopPropagation()}
        >
          <div className="flex items-center gap-2 border-b border-border px-3 py-2.5">
            <Search className="h-4 w-4 text-muted-foreground" />
            <Input
              autoFocus
              value={query}
              onChange={e => setQuery(e.target.value)}
              placeholder="输入命令或页面名称…"
              className="h-auto border-0 bg-transparent px-0 py-0 shadow-none focus-visible:ring-0"
            />
            <span className="inline-flex items-center gap-0.5 rounded border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground">
              <Command className="h-2.5 w-2.5" />K
            </span>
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
        </div>
      </div>
    )}
  </>;
}
