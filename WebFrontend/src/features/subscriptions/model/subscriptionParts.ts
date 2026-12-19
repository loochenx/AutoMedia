import type { SubscriptionListItem } from "../../../types";
import { subscriptionStatusLabels } from "../../../uiLabels";
import { subscriptionDone } from "../../library/model/libraryParts";

type Subscription = Pick<SubscriptionListItem, "kind" | "enabled" | "archivedAt" | "releaseDate" | "inventoryState"> & { status?: string | null };
type Segment = "tracking" | "missing" | "done" | "archived" | "paused";

const missingStatuses = new Set(["partial", "missing", "not_in_library"]);

export function subscriptionSegment(item: Subscription): Segment | null {
  if (item.archivedAt) return "archived";
  if (item.enabled === false || item.enabled === 0) return "paused";
  if (item.inventoryState === "unavailable") return null;
  if (subscriptionDone(item)) return "done";
  if (item.kind === "movie") return null;
  if (item.status && missingStatuses.has(item.status)) return "missing";
  return "tracking";
}

const badgeValues = { tracking: "running", missing: "partial", done: "subscribed_done", archived: "archived", paused: "paused" };

function upcomingMovieRelease(item: Subscription) {
  const date = item.releaseDate;
  if (item.kind !== "movie" || subscriptionDone(item) || !date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const today = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai",
    year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
  const release = new Date(`${date}T00:00:00Z`);
  if (!Number.isFinite(release.getTime()) || release.toISOString().slice(0, 10) !== date || date <= today) return null;
  const year = date.slice(0, 4) === today.slice(0, 4) ? "" : `${release.getUTCFullYear()}年`;
  return `${year}${release.getUTCMonth() + 1}月${release.getUTCDate()}日`;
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
