import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { lazy, type ReactNode, Suspense } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { configTabUrl, maintenanceOrigin } from "../config/configPaths";
import { Loading, PageHeader } from "../../../shared/ui";

const AccountSettings = lazy(() => import("../config/AccountSettings").then(module => ({ default: module.AccountSettings })));
const Drives = lazy(() => import("../config/Pan115Panel").then(module => ({ default: module.Drives })));
const ExternalSources = lazy(() => import("../config/ExternalSourcesPanel").then(module => ({ default: module.ExternalSources })));
const Pansou = lazy(() => import("../config/PansouPanel").then(module => ({ default: module.Pansou })));
const TelegramAccount = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramAccount })));
const TelegramChannels = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramChannels })));
const TelegramBot = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramBot })));
const RuntimeSettings = lazy(() => import("../config/RuntimePanels").then(module => ({ default: module.RuntimeSettings })));
const PlayerSubscriptionSettings = lazy(() => import("../config/PlayerSubscriptionSettings").then(module => ({ default: module.PlayerSubscriptionSettings })));

type ConfigItem = { tab: string; label: string; render: () => ReactNode };

const groups: Array<{ label: string; items: ConfigItem[] }> = [
  {
    label: "服务连接",
    items: [
      { tab: "115", label: "115 网盘", render: () => <Drives /> },
      { tab: "player", label: "播放器订阅", render: () => <PlayerSubscriptionSettings /> },
      { tab: "pansou", label: "PanSou", render: () => <Pansou /> },
      { tab: "telegram", label: "Telegram 账号", render: () => <TelegramAccount /> },
      { tab: "sources", label: "外部来源", render: () => <ExternalSources /> },
      { tab: "channels", label: "资源频道", render: () => <TelegramChannels /> },
      { tab: "bot", label: "入库通知 Bot", render: () => <TelegramBot /> },
    ],
  },
  {
    label: "运行参数",
    items: [
      { tab: "paths", label: "基础路径", render: () => <RuntimeSettings key="paths" tab="paths" /> },
      { tab: "network", label: "网络与代理", render: () => <RuntimeSettings key="network" tab="network" /> },
      { tab: "resources", label: "资源策略", render: () => <RuntimeSettings key="resources" tab="resources" /> },
      { tab: "retention", label: "数据保留", render: () => <RuntimeSettings key="retention" tab="retention" /> },
    ],
  },
  { label: "安全", items: [{ tab: "account", label: "登录账号", render: () => <AccountSettings /> }] },
];
const items = groups.flatMap((group) => group.items);

const LEGACY_SECTION_LANDING: Record<string, string> = { services: "115", runtime: "paths" };

export function ConfigurationPage() {
  const navigate = useNavigate();
  const { tab: routeTab } = useParams();
  const [params] = useSearchParams();
  const origin = maintenanceOrigin(params);
  const requested = routeTab || params.get("tab") || LEGACY_SECTION_LANDING[params.get("section") || ""];
  const active = items.find((item) => item.tab === requested) ?? items[0];
  return <>
    <PageHeader title="配置中心" extra={origin && <Button asChild variant="outline"><Link to={`/system/maintenance?operation=${encodeURIComponent(origin)}`}>返回维护事项</Link></Button>} />
    <div className="config-detail-layout">
      <nav className="config-detail-nav" aria-label="配置分区">
        {groups.map((group) => <div key={group.label}><p>{group.label}</p>{group.items.map((item) => <Button key={item.tab} variant="ghost" className="justify-start" asChild><Link to={configTabUrl(item.tab, origin)} aria-current={active.tab === item.tab ? "page" : undefined}>{item.label}</Link></Button>)}</div>)}
      </nav>
      <NativeSelect className="config-section-select" aria-label="配置项" value={active.tab} onChange={(event) => navigate(configTabUrl(event.target.value, origin))}>
        {groups.map((group) => <optgroup key={group.label} label={group.label}>{group.items.map((item) => <option key={item.tab} value={item.tab}>{item.label}</option>)}</optgroup>)}
      </NativeSelect>
      <div className="config-panel">
        <Suspense fallback={<Loading />}>
          {active.render()}
        </Suspense>
      </div>
    </div>
  </>;
}
