import { lazy, Suspense } from "react";
import { Navigate, Route, Routes, useSearchParams } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { LoginPage, UpdateSessionReconnect, useAuth } from "./contexts/AuthContext";
import { legacyConfigPath } from "./pages/configPaths";

const DashboardPage = lazy(() => import("./pages/DashboardPage").then(module => ({ default: module.DashboardPage })));
const ConfigurationPage = lazy(() => import("./pages/ConfigurationPage").then(module => ({ default: module.ConfigurationPage })));
const JobDetailPage = lazy(() => import("./pages/JobDetailPage").then(module => ({ default: module.JobDetailPage })));
const JobsPage = lazy(() => import("./pages/JobsPage").then(module => ({ default: module.JobsPage })));
const LibraryPage = lazy(() => import("./pages/LibraryPage").then(module => ({ default: module.LibraryPage })));
const MaintenancePage = lazy(() => import("./pages/MaintenancePage").then(module => ({ default: module.MaintenancePage })));
const AssetInventoryPage = lazy(() => import("./pages/AssetInventoryPage").then(module => ({ default: module.AssetInventoryPage })));
const TempImportPage = lazy(() => import("./pages/TempImportPage").then(module => ({ default: module.TempImportPage })));
const TempImportHistoryPage = lazy(() => import("./pages/TempImportPage").then(module => ({ default: module.TempImportHistoryPage })));
const MediaDetailPage = lazy(() => import("./pages/MediaDetailPage").then(module => ({ default: module.MediaDetailPage })));
const ResourceDetailPage = lazy(() => import("./pages/ResourceDetailPage").then(module => ({ default: module.ResourceDetailPage })));
const ResourcesPage = lazy(() => import("./pages/ResourcesPage").then(module => ({ default: module.ResourcesPage })));
const SubscriptionDetailPage = lazy(() => import("./pages/SubscriptionDetailPage").then(module => ({ default: module.SubscriptionDetailPage })));
const SubscriptionsPage = lazy(() => import("./pages/SubscriptionsPage").then(module => ({ default: module.SubscriptionsPage })));
const TmdbDetailPage = lazy(() => import("./pages/TmdbDetailPage").then(module => ({ default: module.TmdbDetailPage })));

const ManagePage = lazy(() => import("./pages/ManagePage").then(module => ({ default: module.ManagePage })));
const SystemUpdatesPage = lazy(() => import("./pages/SystemUpdatesPage").then(module => ({ default: module.SystemUpdatesPage })));
const AddSubscriptionPage = lazy(() => import("./pages/AddSubscriptionPage").then(module => ({ default: module.AddSubscriptionPage })));

export function App() {
  const auth = useAuth();
  if (auth.loading) return <div className="app-loading">AutoMedia</div>;
  if (auth.reconnecting && !auth.authenticated) return <UpdateSessionReconnect />;
  if (!auth.authenticated) return <LoginPage />;
  return (
    <AppShell>
      <Suspense fallback={<div className="empty" role="status">正在加载页面…</div>}>
      <Routes>
        <Route path="/" element={<Navigate to="/library" replace />} />
        <Route path="/dashboard" element={<DashboardPage />} />
        {/* 媒体发现已经并进订阅页，旧地址还在书签和外链里。 */}
        <Route path="/discover" element={<LegacyDiscoveryRedirect />} />
        <Route path="/manage" element={<ManagePage />} />
        <Route path="/manage/updates" element={<SystemUpdatesPage />} />
        <Route path="/subscriptions/add" element={<AddSubscriptionPage />} />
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
        <Route path="/integrations" element={<LegacyConfigurationRedirect fallback="115" />} />
        <Route path="/maintenance" element={<MaintenancePage />} />
        <Route path="/maintenance/assets" element={<AssetInventoryPage />} />
        <Route path="/maintenance/temp-import" element={<TempImportPage />} />
        <Route path="/maintenance/temp-import/history/:previewId" element={<TempImportHistoryPage />} />
        {/* 「自动化」升级成「计划与维护」后地址跟着改，旧地址还在书签里。 */}
        <Route path="/automations" element={<Navigate to="/maintenance" replace />} />
        {/* 运行日志并进任务中心成了一个页签，旧地址还在书签和历史里。 */}
        <Route path="/logs" element={<Navigate to="/jobs?view=logs" replace />} />
        <Route path="/settings" element={<LegacyConfigurationRedirect fallback="paths" />} />
        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Routes>
      </Suspense>
    </AppShell>
  );
}

function LegacyConfigurationRedirect({ fallback }: { fallback: string }) {
  const [params] = useSearchParams();
  return <Navigate replace to={legacyConfigPath(params.get("tab"), fallback)} />;
}

function LegacyDiscoveryRedirect() {
  const [params] = useSearchParams();
  const next = new URLSearchParams(params);
  next.delete("discover");
  return <Navigate replace to={`/subscriptions/add${next.size ? `?${next}` : ""}`} />;
}
