import {
  Activity,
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
  X,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import { ConnectionAlert } from "./ConnectionAlert";
import { GlobalProgress } from "./GlobalProgress";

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
  const moreButton = useRef<HTMLButtonElement>(null);
  const drawer = useRef<HTMLDivElement>(null);

  const toggleSidebar = () => {
    setCollapsed((current) => {
      writeCollapsed(!current);
      return !current;
    });
  };

  const closeMore = () => {
    setMore(false);
    // Send focus back where it came from, or a keyboard user lands at the top
    // of the document every time the drawer shuts.
    moreButton.current?.focus();
  };

  // A drawer that only closes by finding the same small button again is a trap.
  useEffect(() => {
    if (!more) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeMore();
    };
    window.addEventListener("keydown", onKey);
    drawer.current?.focus();
    return () => window.removeEventListener("keydown", onKey);
  }, [more]);

  // Following a link should leave the drawer behind -- including the tabs in
  // the bar underneath it, which are not part of NavItems.
  useEffect(() => setMore(false), [location.pathname]);

  return (
    <div className={`app-shell${collapsed ? " sidebar-collapsed" : ""}`}>
      <GlobalProgress />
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
          ref={moreButton}
          className={more ? "active" : ""}
          aria-expanded={more}
          onClick={() => (more ? closeMore() : setMore(true))}
        >
          {more ? <X size={19} /> : <Menu size={19} />}
          <span>更多</span>
        </button>
      </nav>
      {more && (
        <div
          className="mobile-more"
          onClick={(event) => {
            // Clicks inside the card bubble up here too, so only a hit on the
            // scrim itself counts as tapping outside.
            if (event.target === event.currentTarget) closeMore();
          }}
        >
          <div
            className="mobile-more-card"
            ref={drawer}
            tabIndex={-1}
            role="dialog"
            aria-modal="true"
            aria-label="更多导航"
          >
            <NavItems close={closeMore} />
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
