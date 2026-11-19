import type { SubscriptionListItem } from "../types";
import { subscriptionStatusLabels } from "../uiLabels";
import { subscriptionDone } from "./libraryParts";

type Subscription = Pick<SubscriptionListItem, "kind" | "enabled" | "archivedAt" | "releaseDate"> & { status?: string | null };
type Segment = "tracking" | "missing" | "done" | "archived" | "paused";

const missingStatuses = new Set(["partial", "missing", "not_in_library"]);

export function subscriptionSegment(item: Subscription): Segment | null {
  if (item.archivedAt) return "archived";
  if (item.enabled === false || item.enabled === 0) return "paused";
  if (subscriptionDone(item)) return "done";
  if (item.kind === "movie") return null;
  if (item.status && missingStatuses.has(item.status)) return "missing";
  return "tracking";
}

const badgeValues = { tracking: "running", missing: "partial", done: "subscribed_done", archived: "archived", paused: "paused" };

function upcomingMovieRelease(item: Subscription) {
  const date = item.releaseDate;
  if (item.kind !== "movie" || subscriptionDone(item) || !date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const release = new Date(`${date}T00:00:00`);
  const now = new Date();
  if (!Number.isFinite(release.getTime()) || release.getDate() !== Number(date.slice(8)) || release <= now) return null;
  const year = release.getFullYear() === now.getFullYear() ? "" : `${release.getFullYear()}年`;
  return `${year}${release.getMonth() + 1}月${release.getDate()}日`;
}

export function subscriptionPresentation(item: Subscription) {
  const state = subscriptionSegment(item);
  const upcomingRelease = upcomingMovieRelease(item);
  return {
    upcomingRelease,
    badge: state ? { value: badgeValues[state], label: subscriptionStatusLabels[state] }
      : upcomingRelease ? { value: "unreleased", label: subscriptionStatusLabels.unreleased }
      : item.status === "not_in_library" ? { value: "partial", label: subscriptionStatusLabels.awaitingImport } : null,
  };
}
