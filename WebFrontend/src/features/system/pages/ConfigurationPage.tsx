import { ReadPanelBoundary } from "@/shared/components/ReadPanelBoundary";
import { lazyScreen } from "@/app/lazyScreen";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { type ReactNode, Suspense } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { configTabUrl, maintenanceOrigin } from "../config/configPaths";
import { ApiError } from "../../../api";
import { isSection, looksRevisioned, revisioned, useSettingsQuery } from "../config/persistent/model";
import { ErrorState, Loading, PageHeader } from "../../../shared/ui";

const AccountSettings = lazyScreen(() => import("../config/AccountSettings").then(module => module.AccountSettings));
const Drives = lazyScreen(() => import("../config/Pan115Panel").then(module => module.Drives));
const ExternalSources = lazyScreen(() => import("../config/ExternalSourcesPanel").then(module => module.ExternalSources));
const Pansou = lazyScreen(() => import("../config/PansouPanel").then(module => module.Pansou));
const TelegramAccount = lazyScreen(() => import("../config/TelegramPanel").then(module => module.TelegramAccount));
const TelegramChannels = lazyScreen(() => import("../config/TelegramPanel").then(module => module.TelegramChannels));
const TelegramBot = lazyScreen(() => import("../config/TelegramPanel").then(module => module.TelegramBot));
const RuntimeSettings = lazyScreen(() => import("../config/RuntimePanels").then(module => module.RuntimeSettings));
const PlayerSubscriptionSettings = lazyScreen(() => import("../config/PlayerSubscriptionSettings").then(module => module.PlayerSubscriptionSettings));

const SettingsEditor = lazyScreen(() => import("../config/persistent/SettingsEditor").then(m => m.SettingsEditor));
const ConfigTransfer = lazyScreen(() => import("../config/persistent/ConfigTransfer").then(m => m.ConfigTransfer));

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
  const read = () => { void settings.refetch({cancelRefetch:false}); };
  const readAction = <Button type="button" variant="outline" disabled={settings.isFetching} onClick={read}>重新读取配置</Button>;
  const revisedPanel = () => {
    if (!isSection(active.tab) && active.tab!=="backup") return active.render();
    if (settings.isLoading) return <Loading/>;
    if (active.tab==="115" && (settings.isError || (!snapshot && looksRevisioned(settings.data)))) {
      return <ErrorState error={new Error("登录凭据：未核实")} action={readAction}/>;
    }
    // Do not fall back to legacy writes on a failed/incomplete revisioned response.
    if (settings.isError && (!settings.data || settings.error instanceof ApiError && [401,403,404].includes(settings.error.status))) return <ErrorState error={settings.error}/>;
    if (!snapshot && (looksRevisioned(settings.data) || active.tab==="backup")) return <ErrorState error={new Error("当前服务未提供完整的配置管理接口")}/>;
    if (!snapshot) return active.render(); // pre-7.1 server
    const panel = active.tab==="backup" ? <ConfigTransfer snapshot={snapshot}/> : active.tab==="telegram"
      ? <TelegramAccount persistent={snapshot}/>
      : <SettingsEditor key={active.tab} section={active.tab} snapshot={snapshot} reading={settings.isFetching} onRead={read}/>;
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
          {active.tab === "115" && snapshot
            ? <ReadPanelBoundary title="115 网盘设置" retry={() => settings.refetch({cancelRefetch:false})} busy={settings.isFetching}>
                {revisedPanel}
              </ReadPanelBoundary>
            : revisedPanel()}
        </Suspense>
      </div>
    </div>
  </>;
}
