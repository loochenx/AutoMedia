import { Component, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { ErrorState } from "../ui";

export function PanelReadError({ error, retry, busy }: { error: unknown; retry: () => unknown; busy: boolean }) {
  return <ErrorState error={error} action={
    <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => void retry()}>重新读取</Button>
  } />;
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
