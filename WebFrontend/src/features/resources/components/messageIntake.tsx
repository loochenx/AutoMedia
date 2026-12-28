import { useIgnoreDraftParams } from "../../../app/navigation/DraftContext";
import { Dialog } from "../../../shared/ui";
import { MessageIntakeDialog } from "./message-intake/MessageIntakeDialog";

export { MessageIntakeDialog };
export { linkTail } from "./message-intake/intakeShared";

/** These are modal progress/receipt parameters, not list filters. */
export function withoutIntakeParams(params: URLSearchParams) {
  const next = new URLSearchParams(params);
  for (const name of ["action", "works", "sub", "scan", "batchScan", "intakeOp", "packOp"]) next.delete(name);
  return next;
}

export function MessageIntakeModal({ onClose, onDone }: {
  onClose: () => void; onDone: () => Promise<void>;
}) {
  useIgnoreDraftParams(["intakeOp", "packOp"]);
  return <Dialog title="批量补集" initialFocus="#message-text" onClose={onClose}>
    <MessageIntakeDialog onClose={onClose} onDone={onDone} />
  </Dialog>;
}
