import { Clapperboard, Library, ListTodo, LogOut, PanelLeftClose, PanelLeftOpen, ScanSearch, Settings2 } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";
import { Link, matchPath, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import { useJobFollow } from "../contexts/JobTrackerContext";
import { useActionFeedback } from "../hooks";
import { ConnectionAlert } from "./ConnectionAlert";
import { useFormDrafts } from "./useFormDrafts";
import { GlobalProgress } from "./GlobalProgress";
import { NotificationBell, NotificationPanel } from "./NotificationBell";
import { isSystemPath } from "./ModuleSections";
import { ActionNotice } from "./UI";

const mainItems = [
  { to: "/library", label: "媒体库", icon: Library },
  { to: "/subscriptions", label: "订阅", icon: Clapperboard },
  { to: "/resources", label: "资源", icon: ScanSearch },
  { to: "/jobs", label: "任务", icon: ListTodo },
  { to: "/manage", label: "系统", icon: Settings2, matches: isSystemPath },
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
    const classes = [active && "active", showFollow && "task-nav-target"].filter(Boolean).join(" ") || undefined;
    return <Link key={to} to={to} title={showFollow ? `${label} · ${follow.summary}` : label}
      aria-label={label} aria-describedby={showFollow ? "job-follow-status" : undefined} className={classes}
      aria-current={active ? "page" : undefined}><Icon size={20} aria-hidden="true" /><span>{label}</span>
      {showFollow && <b className="task-follow-count pill" aria-hidden="true">{follow.count}</b>}
    </Link>;
  });
}

export function AppShell({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
  const follow = useJobFollow();
  const sessionAction = useActionFeedback();
  const signOut = () => void sessionAction.run(logout);
  const main = useRef<HTMLElement | null>(null);
  useFormDrafts(main);
  const location = useLocation();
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
      <button className="sidebar-toggle" onClick={toggle} title={collapsed ? "展开侧栏" : "收起侧栏"} aria-label={collapsed ? "展开侧栏" : "收起侧栏"}>{collapsed ? <PanelLeftOpen size={20} /> : <PanelLeftClose size={20} />}<span>收起侧栏</span></button>
      <button className="logout" disabled={sessionAction.busy} onClick={signOut} title="退出登录" aria-label="退出登录"><LogOut size={20} /><span>退出登录</span></button>
    </aside>
    <div className="app-topbar"><Link to="/library" className="topbar-brand"><img className="brand-mark" src="/automedia.svg" alt="" width={24} height={24} />AutoMedia</Link><NotificationBell onOpen={() => setNotifications(true)} /></div>
    <main ref={main} className="main-content" id="main-content" tabIndex={-1}>
      <ConnectionAlert />
      <ActionNotice feedback={sessionAction.feedback} />
      {children}
      {location.pathname === "/manage" && <div className="manage-session"><button type="button" className="logout" disabled={sessionAction.busy} onClick={signOut}><LogOut size={18} />退出登录</button></div>}
    </main>
    <nav className="mobile-nav" aria-label="底部导航"><NavigationLinks /></nav>
    {notifications && <NotificationPanel onClose={() => setNotifications(false)} />}
  </div>;
}
