import { Component, type ErrorInfo, lazy, type ReactNode, Suspense } from "react";
import { Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";
import { NativeDecisionBoundary } from "./components/NativeDecisionBoundary";
import { AppShell } from "./components/AppShell";
import { ModuleSections } from "./components/ModuleSections";
import { JobTrackerProvider } from "./contexts/JobTrackerContext";
import { NavigationProvider } from "./contexts/NavigationContext";
import { legacyConfigTab } from "./pages/configPaths";
import { PageFailure } from "./App";

const ConfigurationPage = lazy(() => import("./pages/ConfigurationPage").then(module => ({ default: module.ConfigurationPage })));
const DecisionPage = lazy(() => import("./pages/DecisionPage").then(module => ({ default: module.DecisionPage })));
const JobDetailPage = lazy(() => import("./pages/JobDetailPage").then(module => ({ default: module.JobDetailPage })));
const JobsPage = lazy(() => import("./pages/JobsPage").then(module => ({ default: module.JobsPage })));
const LibraryPage = lazy(() => import("./pages/LibraryPage").then(module => ({ default: module.LibraryPage })));
const UpgradePage = lazy(() => import("./pages/UpgradePage"));
const MaintenancePage = lazy(() => import("./pages/MaintenancePage").then(module => ({ default: module.MaintenancePage })));
const AssetInventoryPage = lazy(() => import("./pages/AssetInventoryPage").then(module => ({ default: module.AssetInventoryPage })));
const TempImportPage = lazy(() => import("./pages/TempImportPage").then(module => ({ default: module.TempImportPage })));
const TempImportHistoryPage = lazy(() => import("./pages/TempImportPage").then(module => ({ default: module.TempImportHistoryPage })));
const MediaDetailPage = lazy(() => import("./pages/MediaDetailPage").then(module => ({ default: module.MediaDetailPage })));
const ResourceDetailPage = lazy(() => import("./pages/ResourceDetailPage").then(module => ({ default: module.ResourceDetailPage })));
const ResourcesPage = lazy(() => import("./pages/ResourcesPage").then(module => ({ default: module.ResourcesPage })));
const SubscriptionGapsPage = lazy(() => import("./pages/SubscriptionGapsPage").then(module => ({ default: module.SubscriptionGapsPage })));
const SubscriptionDetailPage = lazy(() => import("./pages/SubscriptionDetailPage").then(module => ({ default: module.SubscriptionDetailPage })));
const SubscriptionsPage = lazy(() => import("./pages/SubscriptionsPage").then(module => ({ default: module.SubscriptionsPage })));
const TmdbDetailPage = lazy(() => import("./pages/TmdbDetailPage").then(module => ({ default: module.TmdbDetailPage })));

const ManagePage = lazy(() => import("./pages/ManagePage").then(module => ({ default: module.ManagePage })));
const SystemUpdatesPage = lazy(() => import("./pages/SystemUpdatesPage").then(module => ({ default: module.SystemUpdatesPage })));
const AddSubscriptionPage = lazy(() => import("./pages/AddSubscriptionPage").then(module => ({ default: module.AddSubscriptionPage })));

class PageBoundary extends Component<{ children: ReactNode; location: string }, { failed: boolean; location: string }> {
  state = { failed: false, location: this.props.location };
  static getDerivedStateFromProps(props: { location: string }, state: { location: string }) {
    return props.location === state.location ? null : { failed: false, location: props.location };
  }
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("页面渲染失败", error, info);
  }
  render() { return this.state.failed ? <PageFailure /> : this.props.children; }
}

export function AuthenticatedWorkspace() {
  const location = useLocation();
  return (
    <NavigationProvider>
      <JobTrackerProvider>
        <AppShell>
          <PageBoundary location={location.pathname + location.search}>
            <Suspense fallback={<div className="empty" role="status">正在加载页面…</div>}>
              <NativeDecisionBoundary><Routes>
                <Route path="/" element={<Navigate to="/library" replace />} />
                <Route element={<ModuleSections module="library" />}>
                  <Route path="/library" element={<LibraryPage />} />
                  <Route path="/library/assets" element={<AssetInventoryPage />} />
                  <Route path="/library/upgrades" element={<UpgradePage />} />
                  <Route path="/library/import" element={<TempImportPage />} />
                  <Route path="/library/import/history/:previewId" element={<TempImportHistoryPage />} />
                </Route>
                <Route path="/library/:mediaId" element={<MediaDetailPage />} />
                <Route path="/subscriptions" element={<SubscriptionsPage />} />
                <Route path="/subscriptions/gaps" element={<SubscriptionGapsPage />} />
                <Route path="/subscriptions/add" element={<AddSubscriptionPage />} />
                <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
                <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
                <Route path="/resources" element={<ResourcesPage />} />
                <Route path="/resources/:resourceId" element={<ResourceDetailPage />} />
                <Route path="/jobs" element={<JobsPage />} />
                <Route path="/jobs/decisions/:decisionId" element={<DecisionPage />} />
                <Route path="/jobs/:jobId" element={<JobDetailPage />} />
                <Route element={<ModuleSections module="system" />}>
                  <Route path="/manage" element={<ManagePage />} />
                  <Route path="/config" element={<ConfigurationPage />} />
                  <Route path="/maintenance" element={<MaintenancePage />} />
                  <Route path="/manage/updates" element={<SystemUpdatesPage />} />
                </Route>
                {/* Keep bookmarks and saved notification links working across moves. */}
                <Route path="/dashboard" element={<LegacyRedirect to="/manage" />} />
                <Route path="/automations" element={<LegacyRedirect to="/maintenance" />} />
                <Route path="/discover" element={<LegacyRedirect to="/subscriptions/add" remove="discover" />} />
                <Route path="/logs" element={<LegacyRedirect to="/manage" query={{ view: "logs" }} />} />
                <Route path="/integrations" element={<LegacyConfigurationRedirect fallback="115" />} />
                <Route path="/settings" element={<LegacyConfigurationRedirect fallback="paths" />} />
                <Route path="/maintenance/assets" element={<LegacyRedirect to="/library/assets" />} />
                <Route path="/maintenance/temp-import" element={<LegacyRedirect to="/library/import" />} />
                <Route path="/maintenance/temp-import/history/:previewId" element={<LegacyImportHistoryRedirect />} />
                <Route path="*" element={<Navigate to="/library" replace />} />
              </Routes></NativeDecisionBoundary>
            </Suspense>
          </PageBoundary>
        </AppShell>
      </JobTrackerProvider>
    </NavigationProvider>
  );
}

function LegacyRedirect({ to, query, remove }: { to: string; query?: Record<string, string>; remove?: string }) {
  const { search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  if (remove) params.delete(remove);
  for (const [key, value] of Object.entries(query || {})) params.set(key, value);
  return <Navigate replace state={state} to={{ pathname: to, search: params.toString(), hash }} />;
}

function LegacyConfigurationRedirect({ fallback }: { fallback: string }) {
  const { search } = useLocation();
  const requested = new URLSearchParams(search).get("tab");
  return <LegacyRedirect to="/config" query={{ tab: legacyConfigTab(requested, fallback) }} />;
}

function LegacyImportHistoryRedirect() {
  const { previewId = "" } = useParams();
  return <LegacyRedirect to={`/library/import/history/${encodeURIComponent(previewId)}`} />;
}
