import { CloudFilesPage } from "./CloudFilesPage";
import { RecyclePage } from "./RecyclePage";
import { TransfersPage } from "./TransfersPage";
import type { StorageView } from "../model/storageShared";

export type { StorageView };

export function ResourceStoragePage({ view }: { view: StorageView }) {
  if (view === "files") return <CloudFilesPage />;
  if (view === "transfers") return <TransfersPage />;
  return <RecyclePage />;
}
