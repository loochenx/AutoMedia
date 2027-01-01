import { lazyScreen } from "@/app/lazyScreen";
import { retryModuleUrl, systemUpdatesAsset } from "@/app/recoveryAssets";
import { Loading } from "@/shared/ui/Feedback";
import { Component, type ErrorInfo, type ReactNode, Suspense } from "react";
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

const ConfigurationPage = lazyScreen(() => import("../features/system/pages/ConfigurationPage").then(module => module.ConfigurationPage));
const DecisionPage = lazyScreen(() => import("../features/jobs/pages/DecisionPage").then(module => module.DecisionPage), "washWorkspace");
const JobDetailPage = lazyScreen(() => import("../features/jobs/pages/JobDetailPage").then(module => module.JobDetailPage));
const JobsPage = lazyScreen(() => import("../features/jobs/pages/JobsPage").then(module => module.JobsPage));
const LibraryPage = lazyScreen(() => import("../features/library/pages/LibraryPage").then(module => module.LibraryPage));
const WashWorkspacePage = lazyScreen(() => import("../features/upgrades/workspace/WashWorkspacePage").then(module => module.default), "washWorkspace");
const UpgradePage = lazyScreen(() => import("../features/upgrades/pages/UpgradePage").then(module => module.default));
const MaintenancePage = lazyScreen(() => import("../features/system/pages/MaintenancePage").then(module => module.MaintenancePage));
const AssetInventoryPage = lazyScreen(() => import("../features/assets/pages/AssetInventoryPage").then(module => module.AssetInventoryPage));
const TempImportPage = lazyScreen(() => import("../features/temp-import/pages/TempImportPage").then(module => module.TempImportPage));
const TempImportHistoryPage = lazyScreen(() => import("../features/temp-import/pages/TempImportHistoryPage").then(module => module.TempImportHistoryPage));
const MediaDetailPage = lazyScreen(() => import("../features/library/pages/MediaDetailPage").then(module => module.MediaDetailPage));
const ResourceDetailPage = lazyScreen(() => import("../features/resources/pages/ResourceDetailPage").then(module => module.ResourceDetailPage));
const ResourcesPage = lazyScreen(() => import("../features/resources/pages/ResourcesPage").then(module => module.ResourcesPage));
const CloudFilesPage = lazyScreen(() => import("../features/resources/pages/CloudFilesPage").then(module => module.CloudFilesPage));
const TransfersPage = lazyScreen(() => import("../features/resources/pages/TransfersPage").then(module => module.TransfersPage));
const RecyclePage = lazyScreen(() => import("../features/resources/pages/RecyclePage").then(module => module.RecyclePage));
const SubscriptionGapsPage = lazyScreen(() => import("../features/subscriptions/pages/SubscriptionGapsPage").then(module => module.SubscriptionGapsPage));
const SubscriptionDetailPage = lazyScreen(() => import("../features/subscriptions/pages/SubscriptionDetailPage").then(module => module.SubscriptionDetailPage));
const SubscriptionsPage = lazyScreen(() => import("../features/subscriptions/pages/SubscriptionsPage").then(module => module.SubscriptionsPage));
const TmdbDetailPage = lazyScreen(() => import("../features/subscriptions/pages/TmdbDetailPage").then(module => module.TmdbDetailPage));
const SystemStatusPage = lazyScreen(() => import("../features/system/pages/ManagePage").then(module => module.SystemStatusPage));
const SystemLogsPage = lazyScreen(() => import("../features/system/pages/ManagePage").then(module => module.SystemLogsPage));
const loadSystemUpdatesPage = () => import("../features/system/pages/SystemUpdatesPage").then(module => module.SystemUpdatesPage);
const SystemUpdatesPage = lazyScreen(loadSystemUpdatesPage, undefined, async () => {
  if (!systemUpdatesAsset) return loadSystemUpdatesPage();
  const url = retryModuleUrl(systemUpdatesAsset, "SystemUpdatesPage");
  const module = await import(/* @vite-ignore */ url) as typeof import("../features/system/pages/SystemUpdatesPage");
  return module.SystemUpdatesPage;
});
const AddSubscriptionPage = lazyScreen(() => import("../features/subscriptions/pages/AddSubscriptionPage").then(module => module.AddSubscriptionPage));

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
