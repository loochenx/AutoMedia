import {
  Boxes,
  CalendarClock,
  Clapperboard,
  House,
  Library,
  ListTodo,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  ScanSearch,
  X,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { NavLink, useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import { ConnectionAlert } from "./ConnectionAlert";
import { GlobalProgress } from "./GlobalProgress";
import { NotificationBell, NotificationPanel, unreadLabel, useNotifications } from "./NotificationBell";

const groups = [
  {
    label: "",
    items: [{ to: "/dashboard", label: "首页", icon: House }],
  },
  {
    label: "媒体",
    items: [
      { to: "/subscriptions", label: "订阅", icon: Clapperboard },
      { to: "/library", label: "媒体库", icon: Library },
    ],
  },
  {
    // Plan, then run, then read the result: the order is the order things
    // happen in, which is why 计划与维护 sits here rather than under 配置.
    // 资源检索排在最后，因为它是出事之后才会点开的东西：它装的不是成品，是
    // PanSou 与 Telegram 索引到的分享链接原料。摆在「媒体」组里叫「网络资源
    // 库」，和「媒体库」并排，暗示的是一个可以浏览的仓库。
    label: "运行",
    items: [
      { to: "/maintenance", label: "计划与维护", icon: CalendarClock },
      { to: "/jobs", label: "任务中心", icon: ListTodo },
      { to: "/resources", label: "资源检索", icon: ScanSearch },
    ],
  },
  {
    label: "配置",
    items: [
      { to: "/config?tab=115", label: "配置中心", icon: Boxes },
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

// 底栏曾经自己抄一份标签和图标，于是同一个页面在侧栏叫「媒体库」、在底栏叫
// 「媒体」，用的还是「订阅」的图标。现在只写路径，标签与图标从 groups 里取，
// 两处不一致在物理上就不成立了。订阅也补进来，不必再点「更多」才进得去。
const MOBILE_PATHS = ["/dashboard", "/subscriptions", "/library", "/jobs"];

const navItemsByPath = new Map(
  groups.flatMap((group) => group.items).map((item) => [item.to, item]),
);

const mobileMain = MOBILE_PATHS.map((path) => {
  const item = navItemsByPath.get(path);
  if (!item) throw new Error(`底栏引用了侧栏里没有的入口：${path}`);
  return item;
});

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
  // 面板由外壳挂一次，两个铃铛按钮都只负责把它打开——见 NotificationBell
  // 里那段注释：抽屉一关，挂在抽屉里的面板会跟着卸载。
  const [notifications, setNotifications] = useState(false);
  const unread = useNotifications().data?.unread || 0;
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
        <NotificationBell onOpen={() => setNotifications(true)} />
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
        {/* 名字比看到的那两个字长：页头的溢出菜单也叫「更多」，同屏两个读屏分不
            出谁是谁。「更多导航」含着可见的「更多」，仍满足 label in name。 */}
        <button
          ref={moreButton}
          className={more ? "active" : ""}
          aria-expanded={more}
          aria-label={unreadLabel("更多导航", unread)}
          onClick={() => (more ? closeMore() : setMore(true))}
        >
          {more ? <X size={19} /> : <Menu size={19} />}
          <span>更多</span>
          {/* 手机上铃铛在抽屉里，关着的时候没有任何地方能说「有事发生了」。
              红点打在开抽屉的这个按钮上，未读数进它的 aria-label。 */}
          {unread > 0 && !more && <span className="bell-dot" aria-hidden="true" />}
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
            <NotificationBell
              onOpen={() => { closeMore(); setNotifications(true); }}
            />
            <NavItems close={closeMore} />
            <button className="logout" onClick={() => void logout()}>
              <LogOut size={17} />
              <span>退出登录</span>
            </button>
          </div>
        </div>
      )}
      {notifications && (
        <NotificationPanel onClose={() => setNotifications(false)} />
      )}
    </div>
  );
}
