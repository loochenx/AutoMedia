import { Navigate, Route, Routes, useSearchParams } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { LoginPage, useAuth } from "./contexts/AuthContext";
import { DashboardPage } from "./pages/DashboardPage";
import { ConfigurationPage } from "./pages/ConfigurationPage";
import { JobDetailPage } from "./pages/JobDetailPage";
import { JobsPage } from "./pages/JobsPage";
import { LibraryPage } from "./pages/LibraryPage";
import { MaintenancePage } from "./pages/MaintenancePage";
import { MediaDetailPage } from "./pages/MediaDetailPage";
import { ResourceDetailPage } from "./pages/ResourceDetailPage";
import { ResourcesPage } from "./pages/ResourcesPage";
import { SubscriptionDetailPage } from "./pages/SubscriptionDetailPage";
import { SubscriptionsPage } from "./pages/SubscriptionsPage";
import { TmdbDetailPage } from "./pages/TmdbDetailPage";

export function App() {
  const auth = useAuth();
  if (auth.loading) return <div className="app-loading">MediaAuto</div>;
  if (!auth.authenticated) return <LoginPage />;
  return (
    <AppShell>
      <Routes>
        <Route path="/dashboard" element={<DashboardPage />} />
        {/* 媒体发现已经并进订阅页，旧地址还在书签和外链里。 */}
        <Route path="/discover" element={<Navigate to="/subscriptions" replace />} />
        <Route path="/subscriptions" element={<SubscriptionsPage />} />
        {/* 还不是订阅的 TMDB 条目也有自己的详情，点一张卡片的结果才不用先看它订没订过。 */}
        <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
        <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
        <Route path="/library" element={<LibraryPage />} />
        <Route path="/library/:mediaId" element={<MediaDetailPage />} />
        <Route path="/jobs" element={<JobsPage />} />
        <Route path="/jobs/:jobId" element={<JobDetailPage />} />
        <Route path="/resources" element={<ResourcesPage />} />
        <Route path="/resources/:resourceId" element={<ResourceDetailPage />} />
        <Route path="/config" element={<ConfigurationPage />} />
        <Route path="/integrations" element={<LegacyConfigurationRedirect section="services" defaultTab="115" />} />
        <Route path="/maintenance" element={<MaintenancePage />} />
        {/* 「自动化」升级成「计划与维护」后地址跟着改，旧地址还在书签里。 */}
        <Route path="/automations" element={<Navigate to="/maintenance" replace />} />
        {/* 运行日志并进任务中心成了一个页签，旧地址还在书签和历史里。 */}
        <Route path="/logs" element={<Navigate to="/jobs?view=logs" replace />} />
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
