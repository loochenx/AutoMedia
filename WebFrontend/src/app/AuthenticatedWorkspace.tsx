import { Loading } from "@/shared/ui/Feedback";
import { Component, type ErrorInfo, lazy, type ReactNode, Suspense } from "react";
import { type Location, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { NativeDecisionBoundary } from "./shell/NativeDecisionBoundary";
import { AppShell } from "./shell/AppShell";
import { ModuleSections, registerSectionPrefetch } from "./shell/ModuleSections";
import { JobTrackerProvider } from "../features/jobs/JobTrackerContext";
import { NavigationProvider } from "./navigation/NavigationContext";
import { fetchUpdateStatus, updateQueryKey, updateStatusFreshMs } from "../features/system/updates/model";
import {
  LegacyConfigurationRedirect,
  LegacyImportHistoryRedirect,
  LegacyManageRedirect,
  LegacyRedirect,
} from "./legacyRedirects";
import { PageFailure } from "./App";

const ConfigurationPage = lazy(() => import("../features/system/pages/ConfigurationPage").then(module => ({ default: module.ConfigurationPage })));
const DecisionPage = lazy(() => import("../features/jobs/pages/DecisionPage").then(module => ({ default: module.DecisionPage })));
const JobDetailPage = lazy(() => import("../features/jobs/pages/JobDetailPage").then(module => ({ default: module.JobDetailPage })));
const JobsPage = lazy(() => import("../features/jobs/pages/JobsPage").then(module => ({ default: module.JobsPage })));
const LibraryPage = lazy(() => import("../features/library/pages/LibraryPage").then(module => ({ default: module.LibraryPage })));
const WashWorkspacePage = lazy(() => import("../features/upgrades/workspace/WashWorkspacePage"));
const UpgradePage = lazy(() => import("../features/upgrades/pages/UpgradePage"));
const MaintenancePage = lazy(() => import("../features/system/pages/MaintenancePage").then(module => ({ default: module.MaintenancePage })));
const AssetInventoryPage = lazy(() => import("../features/assets/pages/AssetInventoryPage").then(module => ({ default: module.AssetInventoryPage })));
const TempImportPage = lazy(() => import("../features/temp-import/pages/TempImportPage").then(module => ({ default: module.TempImportPage })));
const TempImportHistoryPage = lazy(() => import("../features/temp-import/pages/TempImportHistoryPage").then(module => ({ default: module.TempImportHistoryPage })));
const MediaDetailPage = lazy(() => import("../features/library/pages/MediaDetailPage").then(module => ({ default: module.MediaDetailPage })));
const ResourceDetailPage = lazy(() => import("../features/resources/pages/ResourceDetailPage").then(module => ({ default: module.ResourceDetailPage })));
const ResourcesPage = lazy(() => import("../features/resources/pages/ResourcesPage").then(module => ({ default: module.ResourcesPage })));
const CloudFilesPage = lazy(() => import("../features/resources/pages/CloudFilesPage").then(module => ({ default: module.CloudFilesPage })));
const TransfersPage = lazy(() => import("../features/resources/pages/TransfersPage").then(module => ({ default: module.TransfersPage })));
const RecyclePage = lazy(() => import("../features/resources/pages/RecyclePage").then(module => ({ default: module.RecyclePage })));
const SubscriptionGapsPage = lazy(() => import("../features/subscriptions/pages/SubscriptionGapsPage").then(module => ({ default: module.SubscriptionGapsPage })));
const SubscriptionDetailPage = lazy(() => import("../features/subscriptions/pages/SubscriptionDetailPage").then(module => ({ default: module.SubscriptionDetailPage })));
const SubscriptionsPage = lazy(() => import("../features/subscriptions/pages/SubscriptionsPage").then(module => ({ default: module.SubscriptionsPage })));
const TmdbDetailPage = lazy(() => import("../features/subscriptions/pages/TmdbDetailPage").then(module => ({ default: module.TmdbDetailPage })));
const SystemStatusPage = lazy(() => import("../features/system/pages/ManagePage").then(module => ({ default: module.SystemStatusPage })));
const SystemLogsPage = lazy(() => import("../features/system/pages/ManagePage").then(module => ({ default: module.SystemLogsPage })));
const SystemUpdatesPage = lazy(() => import("../features/system/pages/SystemUpdatesPage").then(module => ({ default: module.SystemUpdatesPage })));
const AddSubscriptionPage = lazy(() => import("../features/subscriptions/pages/AddSubscriptionPage").then(module => ({ default: module.AddSubscriptionPage })));

registerSectionPrefetch("/system/updates", (client) => {
  void import("../features/system/pages/SystemUpdatesPage").catch(() => undefined);
  void client.prefetchQuery({
    queryKey: updateQueryKey,
    queryFn: ({ signal }) => fetchUpdateStatus(signal),
    staleTime: updateStatusFreshMs,
  });
});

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
  const state = location.state as { backgroundLocation?: Location } | null;
  const backgroundLocation = state?.backgroundLocation;
  return (
    <NavigationProvider>
      <JobTrackerProvider>
        <AppShell>
          <PageBoundary location={location.pathname + location.search}>
            <Suspense fallback={<Loading role="status">正在加载页面…</Loading>}>
              <NativeDecisionBoundary>
                <Routes location={backgroundLocation || location}>
                  <Route path="/" element={<Navigate to="/library" replace />} />

                  {/* 媒体库 */}
                  <Route element={<ModuleSections module="library" />}>
                    <Route path="/library" element={<LibraryPage />} />
                    <Route path="/library/assets" element={<AssetInventoryPage />} />
                    <Route path="/library/upgrades" element={<UpgradePage />} />
                    <Route path="/library/import" element={<TempImportPage />} />
                    <Route path="/library/import/history/:previewId" element={<TempImportHistoryPage />} />
                  </Route>
                  <Route path="/library/:mediaId" element={<MediaDetailPage />} />
                  <Route path="/library/:mediaId/wash" element={<WashWorkspacePage />} />

                  {/* 订阅 */}
                  <Route element={<ModuleSections module="subscriptions" />}>
                    <Route path="/subscriptions" element={<SubscriptionsPage />} />
                    <Route path="/subscriptions/gaps" element={<SubscriptionGapsPage />} />
                    <Route path="/subscriptions/archived" element={<SubscriptionsPage archived />} />
                  </Route>
                  <Route path="/subscriptions/add" element={<AddSubscriptionPage />} />
                  <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
                  <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />

                  {/* 资源 */}
                  <Route element={<ModuleSections module="resources" />}>
                    <Route path="/resources" element={<ResourcesPage />} />
                    <Route path="/resources/files" element={<CloudFilesPage />} />
                    <Route path="/resources/transfers" element={<TransfersPage />} />
                    <Route path="/resources/transfers/:batchId" element={<TransfersPage />} />
                    <Route path="/resources/recycle" element={<RecyclePage />} />
                  </Route>
                  <Route path="/resources/:resourceId" element={<ResourceDetailPage />} />

                  {/* 任务 */}
                  <Route element={<ModuleSections module="jobs" />}>
                    <Route path="/jobs" element={<JobsPage />} />
                    <Route path="/jobs/inbox" element={<JobsPage section="inbox" />} />
                    <Route path="/jobs/queue" element={<JobsPage section="queue" />} />
                    <Route path="/jobs/follow" element={<JobsPage section="follow" />} />
                  </Route>
                  <Route path="/jobs/decisions/:decisionId" element={<DecisionPage />} />
                  <Route path="/jobs/:jobId" element={<JobDetailPage />} />

                  {/* 系统 */}
                  <Route element={<ModuleSections module="system" />}>
                    <Route path="/system/status" element={<SystemStatusPage />} />
                    <Route path="/system/config" element={<Navigate to="/system/config/115" replace />} />
                    <Route path="/system/config/:tab" element={<ConfigurationPage />} />
                    <Route path="/system/maintenance" element={<MaintenancePage />} />
                    <Route path="/system/logs" element={<SystemLogsPage />} />
                    <Route path="/system/updates" element={<SystemUpdatesPage />} />
                  </Route>

                  {/* 旧链接兼容重定向 */}
                  <Route path="/manage" element={<LegacyManageRedirect />} />
                  <Route path="/manage/updates" element={<LegacyRedirect to="/system/updates" />} />
                  <Route path="/config" element={<LegacyConfigurationRedirect fallback="115" />} />
                  <Route path="/maintenance" element={<LegacyRedirect to="/system/maintenance" />} />
                  <Route path="/dashboard" element={<LegacyRedirect to="/system/status" />} />
                  <Route path="/automations" element={<LegacyRedirect to="/system/maintenance" />} />
                  <Route path="/discover" element={<LegacyRedirect to="/subscriptions/add" remove="discover" />} />
                  <Route path="/logs" element={<LegacyRedirect to="/system/logs" />} />
                  <Route path="/integrations" element={<LegacyConfigurationRedirect fallback="115" />} />
                  <Route path="/settings" element={<LegacyConfigurationRedirect fallback="paths" />} />
                  <Route path="/maintenance/assets" element={<LegacyRedirect to="/library/assets" />} />
                  <Route path="/maintenance/temp-import" element={<LegacyRedirect to="/library/import" />} />
                  <Route path="/maintenance/temp-import/history/:previewId" element={<LegacyImportHistoryRedirect />} />
                  <Route path="*" element={<Navigate to="/library" replace />} />
                </Routes>
                {backgroundLocation && (
                  <Routes>
                    <Route path="/jobs/decisions/:decisionId" element={<DecisionPage modal />} />
                  </Routes>
                )}
              </NativeDecisionBoundary>
            </Suspense>
          </PageBoundary>
        </AppShell>
      </JobTrackerProvider>
    </NavigationProvider>
  );
}
