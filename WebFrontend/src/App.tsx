import { Navigate, Route, Routes, useSearchParams } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { LoginPage, useAuth } from "./contexts/AuthContext";
import { AutomationsPage } from "./pages/AutomationsPage";
import { DashboardPage } from "./pages/DashboardPage";
import { DiscoverPage } from "./pages/DiscoverPage";
import { ConfigurationPage } from "./pages/ConfigurationPage";
import { JobsPage } from "./pages/JobsPage";
import { LibraryPage } from "./pages/LibraryPage";
import { LogsPage } from "./pages/LogsPage";
import { ResourcesPage } from "./pages/ResourcesPage";
import { SubscriptionsPage } from "./pages/SubscriptionsPage";

export function App() {
  const auth = useAuth();
  if (auth.loading) return <div className="app-loading">MediaVault</div>;
  if (!auth.authenticated) return <LoginPage />;
  return (
    <AppShell>
      <Routes>
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/discover" element={<DiscoverPage />} />
        <Route path="/subscriptions" element={<SubscriptionsPage />} />
        <Route path="/library" element={<LibraryPage />} />
        <Route path="/jobs" element={<JobsPage />} />
        <Route path="/resources" element={<ResourcesPage />} />
        <Route path="/config" element={<ConfigurationPage />} />
        <Route path="/integrations" element={<LegacyConfigurationRedirect section="services" defaultTab="115" />} />
        <Route path="/automations" element={<AutomationsPage />} />
        <Route path="/logs" element={<LogsPage />} />
        <Route path="/settings" element={<LegacyConfigurationRedirect section="runtime" defaultTab="paths" />} />
        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Routes>
    </AppShell>
  );
}

function LegacyConfigurationRedirect({ section, defaultTab }: { section: "services" | "runtime"; defaultTab: string }) {
  const [params] = useSearchParams();
  const next = new URLSearchParams(params);
  next.set("section", section);
  if (!next.get("tab")) next.set("tab", defaultTab);
  return <Navigate replace to={`/config?${next.toString()}`} />;
}
