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
  Settings,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { type ReactNode, useState } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";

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
    ],
  },
  {
    label: "运营",
    items: [
      { to: "/jobs", label: "任务中心", icon: ListTodo },
      { to: "/resources", label: "资源库", icon: Database },
    ],
  },
  {
    label: "配置",
    items: [
      { to: "/integrations", label: "集成管理", icon: Boxes },
      { to: "/automations", label: "自动化", icon: CalendarClock },
    ],
  },
  {
    label: "系统",
    items: [
      { to: "/logs", label: "运行日志", icon: Activity },
      { to: "/settings", label: "系统设置", icon: Settings },
    ],
  },
];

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
  const location = useLocation();

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark small">M</span>
          <div>
            <strong>MediaVault</strong>
            <small>AUTOMATION CONSOLE</small>
          </div>
        </div>
        <nav><NavItems /></nav>
        <button className="logout" onClick={() => void logout()}>
          <LogOut size={17} />
          退出登录
        </button>
      </aside>
      <main className="main-content">{children}</main>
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
              <LogOut size={17} />退出登录
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
