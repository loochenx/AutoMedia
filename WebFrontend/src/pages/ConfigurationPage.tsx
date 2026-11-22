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

export function ConfigurationPage() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const requested = params.get("tab") || LEGACY_SECTION_LANDING[params.get("section") || ""];
  const active = items.find((item) => item.tab === requested) ?? items[0];
  return <>
    <PageHeader title="配置中心" />
    <div className="config-detail-layout">
      <nav className="config-detail-nav" aria-label="配置分区">
        {groups.map((group) => <div key={group.label}><p>{group.label}</p>{group.items.map((item) => <Link key={item.tab} to={`/config?tab=${item.tab}`} aria-current={active.tab === item.tab ? "page" : undefined}>{item.label}</Link>)}</div>)}
      </nav>
      <select className="config-section-select" aria-label="配置项" value={active.tab} onChange={(event) => navigate(`/config?tab=${event.target.value}`)}>
        {groups.map((group) => <optgroup key={group.label} label={group.label}>{group.items.map((item) => <option key={item.tab} value={item.tab}>{item.label}</option>)}</optgroup>)}
      </select>
      <div className="config-panel">{active.panel}</div>
    </div>
  </>;
}
