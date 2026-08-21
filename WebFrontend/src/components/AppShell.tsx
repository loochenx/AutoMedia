import {
  Activity,
  Bot,
  Boxes,
  CalendarClock,
  Clapperboard,
  Compass,
  Database,
  House,
  Library,
  ListTodo,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { type ReactNode, useState } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import { ConnectionAlert } from "./ConnectionAlert";

const groups = [
  {
    label: "",
    items: [{ to: "/dashboard", label: "首页", icon: House }],
  },
  {
    label: "媒体",
    items: [
      { to: "/discover", label: "媒体发现", icon: Compass },
      { to: "/subscriptions", label: "我的订阅", icon: Clapperboard },
      { to: "/library", label: "媒体库", icon: Library },
      { to: "/resources", label: "网络资源库", icon: Database },
    ],
  },
  {
    // Plan, then run, then read the result: the order is the order things
    // happen in, which is why 自动化 sits here rather than under 配置.
    label: "运行",
    items: [
      { to: "/automations", label: "自动化", icon: CalendarClock },
      { to: "/jobs", label: "任务中心", icon: ListTodo },
      { to: "/logs", label: "运行日志", icon: Activity },
    ],
  },
  {
    label: "配置",
    items: [
      { to: "/config?section=services&tab=115", label: "配置中心", icon: Boxes },
    ],
  },
];

const COLLAPSED_KEY = "mediaauto.sidebarCollapsed.v1";

// Storage is not guaranteed -- Safari's private mode throws on write -- and a
// remembered sidebar width is not worth taking the whole shell down for.
function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(COLLAPSED_KEY) === "true";
  } catch {
    return false;
  }
}

function writeCollapsed(value: boolean): void {
  try {
    window.localStorage.setItem(COLLAPSED_KEY, String(value));
  } catch {
    // The preference just does not survive a reload.
  }
}

const mobileMain = [
  { to: "/dashboard", label: "首页", icon: House },
  { to: "/library", label: "媒体", icon: Clapperboard },
  { to: "/jobs", label: "任务", icon: ListTodo },
];

function NavItems({ close }: { close?: () => void }) {
  return (
    <>
      {groups.map((group, index) => (
        <section className="nav-group" key={group.label || index}>
          {group.label && <p>{group.label}</p>}
          {group.items.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              onClick={close}
              title={label}
              className={({ isActive }) => (isActive ? "active" : "")}
            >
              <Icon size={18} />
              <span>{label}</span>
            </NavLink>
          ))}
        </section>
      ))}
    </>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
  const [more, setMore] = useState(false);
  // Collapsing is a per-machine preference -- a 13" laptop wants the 160px
  // back, a desktop does not -- so it is remembered locally rather than saved
  // with the account settings.
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const location = useLocation();

  const toggleSidebar = () => {
    setCollapsed((current) => {
      writeCollapsed(!current);
      return !current;
    });
  };

  return (
    <div className={`app-shell${collapsed ? " sidebar-collapsed" : ""}`}>
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark small">M</span>
          <strong>MediaAuto</strong>
        </div>
        <nav><NavItems /></nav>
        <button
          className="sidebar-toggle"
          onClick={toggleSidebar}
          title={collapsed ? "展开侧栏" : "收起侧栏"}
          aria-label={collapsed ? "展开侧栏" : "收起侧栏"}
        >
          {collapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}
          <span>收起侧栏</span>
        </button>
        <button className="logout" onClick={() => void logout()} title="退出登录">
          <LogOut size={17} />
          <span>退出登录</span>
        </button>
      </aside>
      <main className="main-content">
        <ConnectionAlert />
        {children}
      </main>
      <nav className="mobile-nav">
        {mobileMain.map(({ to, label, icon: Icon }) => (
          <NavLink key={to} to={to}>
            <Icon size={19} />
            <span>{label}</span>
          </NavLink>
        ))}
        <button
          className={more ? "active" : ""}
          onClick={() => setMore((value) => !value)}
        >
          {more ? <X size={19} /> : <Menu size={19} />}
          <span>更多</span>
        </button>
      </nav>
      {more && (
        <div className="mobile-more" key={location.pathname}>
          <div className="mobile-more-card">
            <NavItems close={() => setMore(false)} />
            <button className="logout" onClick={() => void logout()}>
              <LogOut size={17} />
              <span>退出登录</span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
