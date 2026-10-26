import { ChevronRight } from "lucide-react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { PageHeader } from "../components/UI";
import { Drives, Pansou, TelegramAccount, TelegramBot, TelegramChannels } from "./configServices";
import { RuntimeSettings } from "./configRuntime";
import { PlayerSubscriptionSettings } from "./PlayerSubscriptionSettings";

const groups = [
  { label: "服务连接", items: [
    { tab: "115", label: "115 网盘", panel: <Drives /> }, { tab: "player", label: "播放器订阅", panel: <PlayerSubscriptionSettings /> }, { tab: "pansou", label: "PanSou", panel: <Pansou /> }, { tab: "telegram", label: "Telegram 账号", panel: <TelegramAccount /> }, { tab: "channels", label: "资源频道", panel: <TelegramChannels /> }, { tab: "bot", label: "入库通知 Bot", panel: <TelegramBot /> },
  ] },
  { label: "运行参数", items: [
    { tab: "paths", label: "基础路径", panel: <RuntimeSettings key="paths" tab="paths" /> }, { tab: "network", label: "网络与代理", panel: <RuntimeSettings key="network" tab="network" /> }, { tab: "resources", label: "资源策略", panel: <RuntimeSettings key="resources" tab="resources" /> }, { tab: "retention", label: "数据保留", panel: <RuntimeSettings key="retention" tab="retention" /> },
  ] },
];
const items = groups.flatMap((group) => group.items);

const LEGACY_SECTION_LANDING: Record<string, string> = { services: "115", runtime: "paths" };

export { legacyConfigPath } from "./configPaths";

function ConfigurationDirectory() {
  return <div className="config-directory">
    {groups.map((group) => <section className="config-directory-group" key={group.label}>
      <h2>{group.label}</h2>
      <div className="config-directory-list">{group.items.map((item) => <Link key={item.tab} to={`/config?tab=${item.tab}`}><span>{item.label}</span><ChevronRight size={18} /></Link>)}</div>
    </section>)}
  </div>;
}

export function ConfigurationPage() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const requested = params.get("tab") || LEGACY_SECTION_LANDING[params.get("section") || ""] || "";
  const active = items.find((item) => item.tab === requested);
  if (!active) return <><PageHeader title="配置中心" /><ConfigurationDirectory /></>;
  return <>
    <PageHeader title={active.label} actions={[{ key: "back", label: "返回配置中心", onSelect: () => navigate("/config") }]} />
    <div className="config-detail-layout">
      <nav className="config-detail-nav" aria-label="配置分区">{groups.map((group) => <section key={group.label}><p>{group.label}</p>{group.items.map((item) => <Link key={item.tab} to={`/config?tab=${item.tab}`} aria-current={active.tab === item.tab ? "page" : undefined}>{item.label}</Link>)}</section>)}</nav>
      <div className="config-panel">{active.panel}</div>
    </div>
  </>;
}
