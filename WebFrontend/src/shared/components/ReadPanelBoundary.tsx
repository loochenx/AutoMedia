import { Component, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";

export function PanelReadError({ error, retry, busy, partial = false }: {
  error: unknown; retry: () => unknown; busy: boolean; partial?: boolean;
}) {
  return <Alert tone={partial ? "warning" : "error"} className="my-2 flex flex-wrap items-center justify-between gap-2">
    <span>{error instanceof Error ? error.message : "暂时无法读取"}</span>
    <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => void retry()}>重新读取</Button>
  </Alert>;
}

// A failure in an optional read-only panel must not unmount the surrounding
// detail page. Retry only its existing GET, never the underlying operation.
function PanelContent({ render }: { render: () => ReactNode }) {
  return render();
}

export class ReadPanelBoundary extends Component<{
  children: () => ReactNode; title: string; retry: () => Promise<unknown>; busy: boolean;
}, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    if (!this.state.failed) return <PanelContent render={this.props.children} />;
    return <PanelReadError error={new Error(this.props.title + "暂时无法显示")} busy={this.props.busy}
      retry={async () => { await this.props.retry(); this.setState({ failed: false }); }} />;
  }
}
