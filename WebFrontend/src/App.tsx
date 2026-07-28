import { Navigate, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { LoginPage, useAuth } from "./contexts/AuthContext";
import { AutomationsPage } from "./pages/AutomationsPage";
import { DashboardPage } from "./pages/DashboardPage";
import { DiscoverPage } from "./pages/DiscoverPage";
import { IntegrationsPage } from "./pages/IntegrationsPage";
import { JobsPage } from "./pages/JobsPage";
import { LibraryPage } from "./pages/LibraryPage";
import { LogsPage } from "./pages/LogsPage";
import { ResourcesPage } from "./pages/ResourcesPage";
import { SettingsPage } from "./pages/SettingsPage";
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
        <Route path="/integrations" element={<IntegrationsPage />} />
        <Route path="/automations" element={<AutomationsPage />} />
        <Route path="/logs" element={<LogsPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Routes>
    </AppShell>
  );
}
