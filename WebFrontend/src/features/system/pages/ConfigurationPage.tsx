import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { lazy, type ReactNode, Suspense } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { configTabUrl, maintenanceOrigin } from "../config/configPaths";
import { ApiError } from "../../../api";
import { isSection, looksRevisioned, revisioned, useSettingsQuery } from "../config/persistent/model";
import { ErrorState, Loading, PageHeader } from "../../../shared/ui";

const AccountSettings = lazy(() => import("../config/AccountSettings").then(module => ({ default: module.AccountSettings })));
const Drives = lazy(() => import("../config/Pan115Panel").then(module => ({ default: module.Drives })));
const ExternalSources = lazy(() => import("../config/ExternalSourcesPanel").then(module => ({ default: module.ExternalSources })));
const Pansou = lazy(() => import("../config/PansouPanel").then(module => ({ default: module.Pansou })));
const TelegramAccount = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramAccount })));
const TelegramChannels = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramChannels })));
const TelegramBot = lazy(() => import("../config/TelegramPanel").then(module => ({ default: module.TelegramBot })));
const RuntimeSettings = lazy(() => import("../config/RuntimePanels").then(module => ({ default: module.RuntimeSettings })));
const PlayerSubscriptionSettings = lazy(() => import("../config/PlayerSubscriptionSettings").then(module => ({ default: module.PlayerSubscriptionSettings })));

const SettingsEditor = lazy(() => import("../config/persistent/SettingsEditor").then(m=>({default:m.SettingsEditor})));
const ConfigTransfer = lazy(() => import("../config/persistent/ConfigTransfer").then(m=>({default:m.ConfigTransfer})));

type ConfigItem = { tab: string; label: string; render: () => ReactNode };

const groups: Array<{ label: string; items: ConfigItem[] }> = [
  {
    label: "账号与连接",
    items: [
      { tab: "115", label: "115 网盘", render: () => <Drives /> },
      { tab: "telegram", label: "Telegram 账号", render: () => <TelegramAccount /> },
      { tab: "player", label: "播放器订阅", render: () => <PlayerSubscriptionSettings /> },
      { tab: "bot", label: "入库通知 Bot", render: () => <TelegramBot /> },
      { tab: "account", label: "登录账号", render: () => <AccountSettings /> },
    ],
  },
  { label: "资源来源", items: [
      { tab: "pansou", label: "PanSou", render: () => <Pansou /> },
      { tab: "sources", label: "外部来源", render: () => <ExternalSources /> },
      { tab: "channels", label: "资源频道", render: () => <TelegramChannels /> },
  ]},
  {
    label: "运行设置",
    items: [
      { tab: "paths", label: "基础路径", render: () => <RuntimeSettings key="paths" tab="paths" /> },
      { tab: "network", label: "网络与代理", render: () => <RuntimeSettings key="network" tab="network" /> },
      { tab: "resources", label: "资源策略", render: () => <RuntimeSettings key="resources" tab="resources" /> },
      { tab: "retention", label: "数据保留", render: () => <RuntimeSettings key="retention" tab="retention" /> },
    ],
  },

];
const backup = {tab:"backup",label:"配置导入与导出",render:()=>null};
const items = [...groups.flatMap(group=>group.items), backup];

const LEGACY_SECTION_LANDING: Record<string, string> = { services: "115", runtime: "paths" };

export function ConfigurationPage() {
  const navigate = useNavigate();
  const { tab: routeTab } = useParams();
  const [params] = useSearchParams();
  const origin = maintenanceOrigin(params);
  const requested = routeTab || params.get("tab") || LEGACY_SECTION_LANDING[params.get("section") || ""];
  const active = items.find((item) => item.tab === requested) ?? items[0];
  const settings = useSettingsQuery();
  const snapshot = revisioned(settings.data) ? settings.data : null;
  const navGroups = snapshot ? groups.map(group=>group.label==="运行设置"?{...group,items:[...group.items,backup]}:group) : groups;
  const revisedPanel = () => {
    if (!isSection(active.tab) && active.tab!=="backup") return active.render();
    if (settings.isLoading) return <Loading/>;
    // Do not fall back to legacy writes on a failed/incomplete revisioned response.
    if (settings.isError && (!settings.data || settings.error instanceof ApiError && [401,403,404].includes(settings.error.status))) return <ErrorState error={settings.error}/>;
    if (!snapshot && (looksRevisioned(settings.data) || active.tab==="backup")) return <ErrorState error={new Error("当前服务未提供完整的配置管理接口")}/>;
    if (!snapshot) return active.render(); // pre-7.1 server
    const panel = active.tab==="backup" ? <ConfigTransfer snapshot={snapshot}/> : active.tab==="telegram"
      ? <TelegramAccount persistent={snapshot}/>
      : <SettingsEditor key={active.tab} section={active.tab} snapshot={snapshot}/>;
    return <>{settings.isError && <ErrorState error={settings.error} action={<Button onClick={()=>void settings.refetch()}>重新读取配置</Button>}/>}<div inert={settings.isError || undefined}>{panel}</div></>;
  };
  return <>
    <PageHeader title="配置中心" extra={origin && <Button asChild variant="outline"><Link to={`/system/maintenance?operation=${encodeURIComponent(origin)}`}>返回维护事项</Link></Button>} />
    <div className="config-detail-layout">
      <nav className="config-detail-nav" aria-label="配置分区">
        {navGroups.map((group) => <div key={group.label}><p>{group.label}</p>{group.items.map((item) => <Button key={item.tab} variant="ghost" className="justify-start" asChild><Link to={configTabUrl(item.tab, origin)} aria-current={active.tab === item.tab ? "page" : undefined}>{item.label}</Link></Button>)}</div>)}
      </nav>
      <NativeSelect className="config-section-select" aria-label="配置项" value={active.tab} onChange={(event) => navigate(configTabUrl(event.target.value, origin))}>
        {navGroups.map((group) => <optgroup key={group.label} label={group.label}>{group.items.map((item) => <option key={item.tab} value={item.tab}>{item.label}</option>)}</optgroup>)}
      </NativeSelect>
      <div className="config-panel">
        <Suspense fallback={<Loading />}>
          {revisedPanel()}
        </Suspense>
      </div>
    </div>
  </>;
}
