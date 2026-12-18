import { useQueryClient } from "@tanstack/react-query";
import { Suspense } from "react";
import { matchPath, NavLink, Outlet, useLocation } from "react-router-dom";
import { fetchUpdateStatus, updateQueryKey, updateStatusFreshMs } from "../features/system-updates/model";

const sections = {
  library: [
    { to: "/library", label: "媒体" },
    { to: "/library/assets", label: "媒体目录" },
    { to: "/library/import", label: "人工入库" },
    { to: "/library/upgrades", label: "洗版中心" },
  ],
  system: [
    { to: "/manage", label: "状态" },
    { to: "/config", label: "配置" },
    { to: "/maintenance", label: "计划与维护" },
    { to: "/manage/updates", label: "更新" },
  ],
};

export function isSystemPath(pathname: string) {
  return sections.system.some(({ to }) => matchPath(to, pathname));
}

export function ModuleSections({ module }: { module: keyof typeof sections }) {
  const client = useQueryClient();
  const { pathname } = useLocation();
  const prepareUpdates = () => {
    if (pathname === "/manage/updates") return;
    void import("../pages/SystemUpdatesPage").catch(() => undefined);
    void client.prefetchQuery({ queryKey: updateQueryKey, queryFn: ({ signal }) => fetchUpdateStatus(signal), staleTime: updateStatusFreshMs });
  };

  return <>
    <nav className="module-section-nav" aria-label={module === "library" ? "媒体库分区" : "系统分区"}>
      {sections[module].map(({ to, label }) => <NavLink key={to} to={to} end={to !== "/library/import"}
        onPointerEnter={to === "/manage/updates" ? prepareUpdates : undefined}
        onFocus={to === "/manage/updates" ? prepareUpdates : undefined}>{label}</NavLink>)}
    </nav>
    <Suspense fallback={<div className="empty" role="status">正在加载页面…</div>}><Outlet /></Suspense>
  </>;
}
