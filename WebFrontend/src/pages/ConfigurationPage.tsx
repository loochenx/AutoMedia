import { ChevronDown } from "lucide-react";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { PageHeader } from "../components/UI";
import {
  Drives, Emby, Pansou, TelegramAccount, TelegramBot, TelegramChannels,
} from "./configServices";
import { RuntimeSettings } from "./configRuntime";

/**
 * 配置中心过去是三层：侧栏「配置中心」→ 一级分段「服务连接 / 运行设置」→
 * 二级分段 5 项。两级用的是同一种分段控件，只有尺寸微差，层级读不出来；
 * 390pt 上二级的第 4 项只露出一个「T」，第 5 项完全看不见，还没有任何溢出
 * 提示。现在拍平成一层目录：桌面挂在左边，手机折进一个可展开的列表——竖着
 * 排就没有溢出这回事了。
 */
const groups = [
  {
    label: "服务连接",
    items: [
      { tab: "115", label: "115 网盘", panel: <Drives /> },
      { tab: "emby", label: "Emby 与分类映射", panel: <Emby /> },
      { tab: "pansou", label: "PanSou", panel: <Pansou /> },
      { tab: "telegram", label: "Telegram 账号", panel: <TelegramAccount /> },
      { tab: "channels", label: "资源频道", panel: <TelegramChannels /> },
      { tab: "bot", label: "入库通知 Bot", panel: <TelegramBot /> },
    ],
  },
  {
    label: "运行参数",
    items: [
      { tab: "paths", label: "基础路径", panel: <RuntimeSettings tab="paths" /> },
      { tab: "network", label: "网络与代理", panel: <RuntimeSettings tab="network" /> },
      { tab: "resources", label: "资源策略", panel: <RuntimeSettings tab="resources" /> },
      { tab: "retention", label: "数据保留", panel: <RuntimeSettings tab="retention" /> },
    ],
  },
];

const items = groups.flatMap((group) => group.items);
const known = new Set(items.map((item) => item.tab));

// 旧地址带的是分区名而不是具体页。分区没了，但书签还在，落到它原来的第一项。
const LEGACY_SECTION_LANDING: Record<string, string> = {
  services: "115",
  runtime: "paths",
};

/**
 * /integrations 与 /settings 的重定向落点。带过来的页签认得就留着；认不得就落回
 * 分区的第一项——「安全状态」已经删了，它的书签必须有地方去，不能落进 115。
 */
export function legacyConfigPath(tab: string | null, fallback: string): string {
  return `/config?tab=${known.has(tab || "") ? tab : fallback}`;
}

export function ConfigurationPage() {
  const [params, setParams] = useSearchParams();
  const [menuOpen, setMenuOpen] = useState(false);
  const requested = params.get("tab") || "";
  const active = items.find((item) => item.tab === requested)
    || items.find((item) => item.tab === LEGACY_SECTION_LANDING[params.get("section") || ""])
    || items[0];

  const select = (tab: string) => {
    setMenuOpen(false);
    setParams({ tab });
  };

  return (
    <>
      <PageHeader title="配置中心" />
      <div className="config-layout">
        <nav className={`config-nav${menuOpen ? " open" : ""}`} aria-label="配置分区">
          <button
            type="button"
            className="config-nav-toggle"
            aria-label={`配置分区：${active.label}`}
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((current) => !current)}
          >
            {active.label}<ChevronDown size={16} />
          </button>
          <div className="config-nav-list">
            {groups.map((group) => (
              <section key={group.label}>
                <p>{group.label}</p>
                {group.items.map((item) => (
                  <button
                    key={item.tab}
                    type="button"
                    aria-current={active.tab === item.tab ? "page" : undefined}
                    className={active.tab === item.tab ? "active" : ""}
                    onClick={() => select(item.tab)}
                  >
                    {item.label}
                  </button>
                ))}
              </section>
            ))}
          </div>
        </nav>
        <div className="config-panel">{active.panel}</div>
      </div>
    </>
  );
}
