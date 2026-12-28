import { Loading } from "@/shared/ui/Feedback";
import { Button } from "@/components/ui/button";
import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { Suspense } from "react";
import { matchPath, NavLink, Outlet, useLocation } from "react-router-dom";

export type ModuleKey = "library" | "subscriptions" | "resources" | "jobs" | "system";

export type ModuleSectionItem = {
  to: string;
  label: string;
  end?: boolean;
  prefetch?: (client: QueryClient) => void;
};

type ModuleConfig = {
  ariaLabel: string;
  items: ModuleSectionItem[];
};

const prefetchers = new Map<string, (client: QueryClient) => void>();

export function registerSectionPrefetch(to: string, prefetch: (client: QueryClient) => void) {
  prefetchers.set(to, prefetch);
}

const modules: Record<ModuleKey, ModuleConfig> = {
  library: {
    ariaLabel: "媒体库分区",
    items: [
      { to: "/library", label: "媒体", end: true },
      { to: "/library/assets", label: "媒体目录", end: true },
      { to: "/library/import", label: "人工入库", end: false },
      { to: "/library/upgrades", label: "洗版中心", end: true },
    ],
  },
  subscriptions: {
    ariaLabel: "订阅分区",
    items: [
      { to: "/subscriptions", label: "订阅列表", end: true },
      { to: "/subscriptions/gaps", label: "缺集管理", end: true },
      { to: "/subscriptions/archived", label: "已归档", end: true },
    ],
  },
  resources: {
    ariaLabel: "资源分区",
    items: [
      { to: "/resources", label: "资源检索", end: true },
      { to: "/resources/files", label: "云端文件", end: true },
      { to: "/resources/transfers", label: "获取记录", end: false },
      { to: "/resources/recycle", label: "回收", end: true },
    ],
  },
  jobs: {
    ariaLabel: "任务分区",
    items: [
      { to: "/jobs/inbox", label: "待我处理", end: true },
      { to: "/jobs/queue", label: "作业队列", end: true },
    ],
  },
  system: {
    ariaLabel: "系统分区",
    items: [
      { to: "/system/status", label: "状态", end: true },
      { to: "/system/config", label: "配置", end: false },
      { to: "/system/maintenance", label: "计划与维护", end: true },
      { to: "/system/logs", label: "运行日志", end: true },
      { to: "/system/updates", label: "更新", end: true },
    ],
  },
};

const SYSTEM_PREFIXES = ["/system", "/manage", "/config", "/maintenance"];

export function isSystemPath(pathname: string) {
  return SYSTEM_PREFIXES.some(prefix => Boolean(matchPath({ path: prefix, end: false }, pathname)));
}

export function ModuleSections({ module }: { module: ModuleKey }) {
  const client = useQueryClient();
  const { pathname } = useLocation();
  const config = modules[module];

  const triggerPrefetch = (to: string) => {
    if (pathname === to) return;
    prefetchers.get(to)?.(client);
  };

  return <>
    <nav className="module-section-nav" aria-label={config.ariaLabel}>
      {config.items.map(({ to, label, end = true }) => (
        <Button key={to} variant="ghost" asChild>
          <NavLink
            to={to}
            end={end}
            onPointerEnter={prefetchers.has(to) ? () => triggerPrefetch(to) : undefined}
            onFocus={prefetchers.has(to) ? () => triggerPrefetch(to) : undefined}
          >
            {label}
          </NavLink>
        </Button>
      ))}
    </nav>
    <Suspense fallback={<Loading role="status">正在加载页面…</Loading>}><Outlet /></Suspense>
  </>;
}
