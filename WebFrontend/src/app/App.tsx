import { Button } from "@/components/ui/button";
import { lazy, Suspense } from "react";
import { LoginPage, UpdateSessionReconnect, useAuth } from "../features/auth/AuthContext";

const AuthenticatedWorkspace = lazy(() =>
  import("./AuthenticatedWorkspace").then(module => ({ default: module.AuthenticatedWorkspace })),
);

export function PageFailure() {
  return <section className="empty" role="alert">
    <p>页面加载失败</p>
    <Button variant="outline" type="button" onClick={() => window.location.reload()}>重新加载</Button>
  </section>;
}

export function App() {
  const auth = useAuth();
  if (auth.loading) return <div className="app-loading">AutoMedia</div>;
  if (auth.reconnecting && !auth.authenticated) return <UpdateSessionReconnect />;
  if (!auth.authenticated) return <LoginPage />;
  return (
    <Suspense fallback={<div className="app-loading">AutoMedia</div>}>
      <AuthenticatedWorkspace />
    </Suspense>
  );
}
