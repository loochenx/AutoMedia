import { useSearchParams } from "react-router-dom";
import { PageHeader } from "../components/UI";
import { IntegrationsPage } from "./IntegrationsPage";
import { SettingsPage } from "./SettingsPage";

const sections = [
  ["services", "服务连接", "115"],
  ["runtime", "运行设置", "paths"],
] as const;

export function ConfigurationPage() {
  const [params, setParams] = useSearchParams();
  const requested = params.get("section");
  const active = sections.some(([id]) => id === requested) ? requested! : "services";
  const selectSection = (section: string, defaultTab: string) => {
    setParams({ section, tab: defaultTab });
  };

  return (
    <>
      <PageHeader title="配置中心" />
      <div className="tabs configuration-tabs">
        {sections.map(([id, label, defaultTab]) => (
          <button
            key={id}
            className={active === id ? "active" : ""}
            onClick={() => selectSection(id, defaultTab)}
          >
            {label}
          </button>
        ))}
      </div>
      {active === "services" ? <IntegrationsPage embedded /> : <SettingsPage embedded />}
    </>
  );
}

