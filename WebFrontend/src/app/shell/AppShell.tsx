import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Clapperboard, Library, ListTodo, LogOut, PanelLeftClose, PanelLeftOpen, ScanSearch, Settings2 } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Link, matchPath, useLocation } from "react-router-dom";
import { useAuth } from "../../features/auth/AuthContext";
import { useJobFollow } from "../../features/jobs/JobTrackerContext";
import { useActionFeedback } from "../../hooks";
import { ConnectionAlert } from "./ConnectionAlert";
import { useFormDrafts } from "../navigation/useFormDrafts";
import { useNavObstruction } from "./useNavObstruction";
import { GlobalProgress } from "./GlobalProgress";
import { ExpressLivePill } from "./ExpressLivePill";
import { NotificationBell, NotificationPanel } from "./NotificationBell";
import { isSystemPath } from "./ModuleSections";
import { ActionNotice } from "../../shared/ui";

const mainItems = [
  { to: "/library", label: "媒体库", icon: Library },
  { to: "/subscriptions", label: "订阅", icon: Clapperboard },
  { to: "/resources", label: "资源", icon: ScanSearch },
  { to: "/jobs", label: "任务", icon: ListTodo },
  { to: "/system/status", label: "系统", icon: Settings2, matches: isSystemPath },
];
const COLLAPSED_KEY = "automedia.sidebarCollapsed.v1";
function readCollapsed() {
  try { return window.localStorage.getItem(COLLAPSED_KEY) === "true"; } catch { return false; }
}
function NavigationLinks() {
  const { pathname } = useLocation();
  const follow = useJobFollow();
  return mainItems.map(({ to, label, icon: Icon, matches }) => {
    const active = matches ? matches(pathname) : Boolean(matchPath({ path: to, end: false }, pathname));
    const showFollow = to === "/jobs" && follow.count > 0;
    return <Button key={to} variant="ghost" className="justify-start" asChild><Link to={to} title={showFollow ? `${label} · ${follow.summary}` : label}
      aria-label={label} aria-describedby={showFollow ? "job-follow-status" : undefined} className={active ? "active" : undefined}
      aria-current={active ? "page" : undefined}>
      <span className="nav-icon" aria-hidden="true">
        <Icon size={20} />
        {showFollow && <Badge variant="secondary" className="task-follow-count" aria-hidden="true">{follow.count > 9 ? "9+" : follow.count}</Badge>}
      </span>
      <span className="nav-label">{label}</span>
    </Link></Button>;
  });
}

export function AppShell({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
  const follow = useJobFollow();
  const sessionAction = useActionFeedback();
  const signOut = () => void sessionAction.run(logout);
  const main = useRef<HTMLElement | null>(null);
  const mobileNav = useNavObstruction();
  useFormDrafts(main);
  useEffect(() => {
    const root = main.current;
    if (!root) return;
    const viewport = window.visualViewport;
    let frame = 0;
    const revealField = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const field = document.activeElement;
        if (window.innerWidth > 767 || !field?.matches("input, select, textarea") ||
            !root.contains(field) || field.closest("dialog")) return;
        const bounds = field.getBoundingClientRect();
        const top = Math.max(viewport?.offsetTop || 0, document.querySelector(".app-topbar")?.getBoundingClientRect().bottom || 0);
        let bottom = viewport ? viewport.offsetTop + viewport.height : window.innerHeight;
        for (const bar of document.querySelectorAll(".mobile-nav, .subscription-create-footer, .form-footer")) {
          if (bar.contains(field) || bar.closest("dialog")) continue;
          const rect = bar.getBoundingClientRect();
          if (rect.height && rect.bottom > top && (bar.matches(".mobile-nav, .subscription-create-footer") || rect.bottom > bounds.top)) bottom = Math.min(bottom, rect.top);
        }
        if (bounds.top < top || bounds.bottom > bottom) field.scrollIntoView({ block: "center", behavior: "instant" });
      });
    };
    root.addEventListener("focusin", revealField);
    viewport?.addEventListener("resize", revealField);
    return () => {
      cancelAnimationFrame(frame);
      root.removeEventListener("focusin", revealField);
      viewport?.removeEventListener("resize", revealField);
    };
  }, []);
  const [notifications, setNotifications] = useState(false);
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const toggle = () => setCollapsed(current => {
    try { window.localStorage.setItem(COLLAPSED_KEY, String(!current)); } catch { /* Optional browser preference. */ }
    return !current;
  });
  return <div className={`app-shell${collapsed ? " sidebar-collapsed" : ""}`}>
    <a className="skip-link" href="#main-content">跳到页面内容</a>
    <GlobalProgress />
    <span id="job-follow-status" className="notify-unread-label" aria-live="polite" aria-atomic="true">{follow.summary}</span>
    <aside className="sidebar">
      <Link className="brand" to="/library" aria-label="AutoMedia 首页"><img className="brand-mark" src="/automedia.svg" alt="" width={34} height={34} /><strong>AutoMedia</strong></Link>
      <nav aria-label="主导航">
        <div className="nav-group"><NavigationLinks /></div>
      </nav>
      <Button variant="ghost" type="button" className="sidebar-toggle" onClick={toggle} title={collapsed ? "展开侧栏" : "收起侧栏"} aria-label={collapsed ? "展开侧栏" : "收起侧栏"}>{collapsed ? <PanelLeftOpen size={20} /> : <PanelLeftClose size={20} />}<span>收起侧栏</span></Button>
      <Button variant="ghost" type="button" className="logout" disabled={sessionAction.busy} onClick={signOut} title="退出登录" aria-label="退出登录"><LogOut size={20} /><span>退出登录</span></Button>
    </aside>
    <div className="app-topbar"><Link to="/library" className="topbar-brand"><img className="brand-mark" src="/automedia.svg" alt="" width={24} height={24} />AutoMedia</Link><NotificationBell onOpen={() => setNotifications(true)} /></div>
    <main ref={main} className="main-content" id="main-content" tabIndex={-1}>
      <ConnectionAlert />
      <ActionNotice feedback={sessionAction.feedback} />
      {children}
    </main>
    <nav ref={mobileNav} className="mobile-nav" aria-label="底部导航"><NavigationLinks /></nav>
    <ExpressLivePill />
    {notifications && <NotificationPanel onClose={() => setNotifications(false)} />}
  </div>;
}
