import { Boxes, CalendarClock, Clapperboard, House, Library, ListTodo, LogOut, PanelLeftClose, PanelLeftOpen, ScanSearch, Settings2 } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";
import { Link, NavLink, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import { ConnectionAlert } from "./ConnectionAlert";
import { useFormDrafts } from "./useFormDrafts";
import { GlobalProgress } from "./GlobalProgress";
import { NotificationBell, NotificationPanel } from "./NotificationBell";

const mainItems = [
  { to: "/dashboard", label: "首页", icon: House },
  { to: "/subscriptions", label: "订阅", icon: Clapperboard },
  { to: "/library", label: "媒体库", icon: Library },
  { to: "/jobs", label: "任务", icon: ListTodo },
  { to: "/manage", label: "管理", icon: Settings2 },
];
const tools = [
  { to: "/maintenance", label: "计划与维护", icon: CalendarClock },
  { to: "/resources", label: "资源检索", icon: ScanSearch },
  { to: "/config", label: "配置中心", icon: Boxes },
];
const COLLAPSED_KEY = "mediaauto.sidebarCollapsed.v1";
function readCollapsed() {
  try { return window.localStorage.getItem(COLLAPSED_KEY) === "true"; } catch { return false; }
}
function isManagement(path: string) {
  return ["/manage", "/config", "/maintenance", "/resources"].some(prefix => path === prefix || path.startsWith(prefix + "/"));
}

export function AppShell({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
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
    <aside className="sidebar">
      <NavLink className="brand" to="/dashboard" aria-label="MediaAuto 首页"><span className="brand-mark small">M</span><strong>MediaAuto</strong></NavLink>
      <nav aria-label="主导航">
        <section className="nav-group">{mainItems.map(({ to, label, icon: Icon }) => <NavLink key={to} to={to} title={label} aria-label={label}><Icon size={20} aria-hidden="true" /><span>{label}</span></NavLink>)}</section>
        <section className="nav-group"><p>管理工具</p>{tools.map(({ to, label, icon: Icon }) => <NavLink key={to} to={to} title={label} aria-label={label}><Icon size={20} aria-hidden="true" /><span>{label}</span></NavLink>)}</section>
      </nav>
      <button className="sidebar-toggle" onClick={toggle} title={collapsed ? "展开侧栏" : "收起侧栏"} aria-label={collapsed ? "展开侧栏" : "收起侧栏"}>{collapsed ? <PanelLeftOpen size={20} /> : <PanelLeftClose size={20} />}<span>收起侧栏</span></button>
      <button className="logout" onClick={() => void logout()} title="退出登录"><LogOut size={20} /><span>退出登录</span></button>
    </aside>
    <div className="app-topbar"><NavLink to="/dashboard" className="topbar-brand">MediaAuto</NavLink><NotificationBell onOpen={() => setNotifications(true)} /></div>
    <main ref={main} className="main-content" id="main-content" tabIndex={-1}>
      <ConnectionAlert />
      {children}
      {location.pathname === "/manage" && <div className="manage-session"><button type="button" className="logout" onClick={() => void logout()}><LogOut size={18} />退出登录</button></div>}
    </main>
    <nav className="mobile-nav" aria-label="底部导航">{mainItems.map(({ to, label, icon: Icon }) => {
      const active = to === "/manage" ? isManagement(location.pathname) : location.pathname === to || location.pathname.startsWith(to + "/");
      return <Link key={to} to={to} className={active ? "active" : ""} aria-current={active ? "page" : undefined}><Icon size={22} aria-hidden="true" /><span>{label}</span></Link>;
    })}</nav>
    {notifications && <NotificationPanel onClose={() => setNotifications(false)} />}
  </div>;
}
