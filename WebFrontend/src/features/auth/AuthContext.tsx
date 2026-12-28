import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { Eye, EyeOff } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type FormEvent,
  type ReactNode,
  useContext,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { api, ApiError, configureApi, post, timedApi } from "../../api";
import { readSavedRun, saveUpdateIntent, runHeading, updateCacheKey } from "../system/updates/model";
import type { LoginResult, SessionStatus } from "../../types";
import { writeStored } from "../../storage";

interface AuthState {
  loading: boolean;
  authenticated: boolean;
  fileReviewScope: string | null;
  reconnecting?: boolean;
  reconnectInfo: { problem?: number; next?: number };
  notice: string;
  updateAccount: (username: string, currentPassword: string, newPassword: string | null) => Promise<void>;
  login: (username: string, password: string, remember: boolean) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);
const validReviewScope = (value: unknown) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value) ? value : null;

export function useFileReviewSession(): string | null {
  const auth = useContext(AuthContext);
  return auth?.authenticated ? auth.fileReviewScope : null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const [loading, setLoading] = useState(true);
  const [authenticated, setAuthenticated] = useState(false);
  const [fileReviewScope, setFileReviewScope] = useState<string | null>(null);
  const [reconnectInfo, setReconnectInfo] = useState<{ problem?: number; next?: number }>({});
  const [notice, setNotice] = useState("");
  const [reconnecting, setReconnecting] = useState(false);
  const generationRef = useRef(0);
  const activeSession = useRef<string | null>(null);
  const [workspaceGeneration, resetWorkspace] = useState(0);
  const controllerRef = useRef<AbortController | null>(null);
  const retryRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const cancelSessionCheck = useCallback(() => {
    generationRef.current += 1;
    clearTimeout(retryRef.current);
    retryRef.current = undefined;
    controllerRef.current?.abort();
    controllerRef.current = null;
  }, []);

  const signedOut = useCallback(() => {
    activeSession.current = null;
    setFileReviewScope(null);
    configureApi({ csrf: null });
    setAuthenticated(false);
    setReconnecting(false);
    client.clear();
    writeStored(updateCacheKey, "");
    saveUpdateIntent(null);
  }, [client]);

  useEffect(() => {
    configureApi({ onUnauthorized: signedOut });
    let disposed = false;
    let backoff = 1000;
    let minimumRetry = 0;
    const check = async () => {
      clearTimeout(retryRef.current);
      if (minimumRetry > Date.now()) {
        retryRef.current = setTimeout(() => void check(), Math.min(minimumRetry - Date.now(), 2_147_000_000));
        return;
      }
      const request = ++generationRef.current;
      controllerRef.current?.abort();
      const current = new AbortController();
      controllerRef.current = current;
      const timeout = setTimeout(() => current.abort(), 8000);
      try {
        const session = await api<SessionStatus>("/api/v1/auth/session", { signal: current.signal });
        if (disposed || generationRef.current !== request) return;
        backoff = 1000;
        if (session?.authenticated === true && typeof session.csrfToken === "string" && session.csrfToken) {
          if (activeSession.current !== session.csrfToken) {
            // A different browser session must not reuse an observer, a draft
            // confirmation, or a cached list from the previous identity.
            client.clear();
            if (activeSession.current !== null) resetWorkspace(value => value + 1);
          }
          activeSession.current = session.csrfToken;
          configureApi({ csrf: session.csrfToken });
          setFileReviewScope(validReviewScope(session.fileReviewScope));
          setAuthenticated(true);
          setReconnecting(false);
        } else if (session?.authenticated === false) signedOut();
        else throw new ApiError(502, "暂时无法读取登录状态");
      } catch (error) {
        if (disposed || generationRef.current !== request) return;
        if (error instanceof ApiError && error.status === 401) {
          signedOut();
        } else {
          // Neither a disconnected NAS nor a proxy/rate limit invalidates credentials.
          configureApi({ csrf: null });
          setFileReviewScope(null);
          setAuthenticated(false);
          setReconnecting(true);
          const status = error instanceof ApiError ? error.status : 0;
          const transient = status === 0 || status >= 500 || [408, 425, 429].includes(status);
          const wait = error instanceof ApiError ? error.retryAfterMs : null;
          minimumRetry = transient && wait !== null ? Math.min(Number.MAX_SAFE_INTEGER, Date.now() + wait) : 0;
          setReconnectInfo(transient ? { next: minimumRetry || undefined } : { problem: status });
          if (transient) {
            retryRef.current = setTimeout(() => void check(), Math.min(2_147_000_000, Math.max(backoff, minimumRetry - Date.now())));
            backoff = Math.min(backoff * 2, 30_000);
          }
        }
      } finally {
        clearTimeout(timeout);
        if (!disposed && generationRef.current === request) setLoading(false);
      }
    };
    const refresh = () => void check();
    const changed = (event: StorageEvent) => {
      if (event.key !== "automedia.auth.changed") return;
      // Another tab changed login. Hide the old workspace immediately, including
      // while checking the new session (which may fail or be signed out).
      cancelSessionCheck();
      signedOut();
      setLoading(true);
      refresh();
    };
    window.addEventListener("storage", changed);
    window.addEventListener("automedia:refresh-session", refresh);
    refresh();
    return () => {
      disposed = true;
      cancelSessionCheck();
      window.removeEventListener("storage", changed);
      window.removeEventListener("automedia:refresh-session", refresh);
    };
  }, [signedOut, cancelSessionCheck, client]);

  const login = async (username: string, password: string, remember: boolean) => {
    cancelSessionCheck();
    const session = await post<LoginResult>("/api/v1/auth/login", { username, password, ...(remember ? { remember: true } : {}) });
    cancelSessionCheck();
    client.clear();
    setNotice("");
    setReconnecting(false);
    if (activeSession.current !== null && activeSession.current !== session.csrfToken) resetWorkspace(value => value + 1);
    activeSession.current = session.csrfToken;
    setFileReviewScope(validReviewScope(session.fileReviewScope));
    configureApi({ csrf: session.csrfToken });
    setAuthenticated(true);
    setLoading(false);
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  const updateAccount = async (username: string, currentPassword: string, newPassword: string | null) => {
    cancelSessionCheck();
    await post("/api/v1/auth/account", { username, currentPassword, newPassword });
    cancelSessionCheck();
    setNotice("账号已更新，请重新登录。");
    signedOut();
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  const logout = async () => {
    cancelSessionCheck();
    try {
      await timedApi("/api/v1/auth/logout", { method: "POST" });
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        throw new Error("退出结果未确认，请重试。", { cause: error });
      }
    }
    cancelSessionCheck();
    signedOut();
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  return (
    <AuthContext.Provider key={workspaceGeneration} value={{ loading, authenticated, fileReviewScope, reconnecting, reconnectInfo, notice, login, logout, updateAccount }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useOptionalAuth() {
  return useContext(AuthContext);
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("AuthProvider 缺失");
  return value;
}

export function UpdateSessionReconnect() {
  const { reconnectInfo } = useAuth();
  const saved = ["/system/updates", "/manage/updates"].includes(window.location.pathname) ? readSavedRun() : null;
  return <main className="login-shell"><CardSection className="login-content" role="status">
    <h1>{reconnectInfo.problem ? "无法验证登录状态" : "正在重新连接"}</h1>
    {reconnectInfo.problem && <p>访问未成功（{reconnectInfo.problem}），请稍后重试。</p>}
    {saved && <p>最后进度：{runHeading(saved.run, saved.operation)}</p>}
    {saved && <p className="muted">会话恢复后继续跟踪。</p>}
    {reconnectInfo.next ? <p>服务暂不可用，稍后会自动重试。</p> :
      <Button variant="outline" type="button" onClick={() => window.dispatchEvent(new Event("automedia:refresh-session"))}>重新连接</Button>}
  </CardSection></main>;
}

export function LoginPage() {
  const { login, notice } = useAuth();
  const [remember, setRemember] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [reveal, setReveal] = useState(false);
  const [error, setError] = useState("");
  const [invalidField, setInvalidField] = useState<"username" | "password" | "both" | null>(null);
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (submitting.current) return;
    if (!username.trim()) {
      setError("请输入用户名");
      setInvalidField("username");
      return;
    }
    if (!password) {
      setError("请输入密码");
      setInvalidField("password");
      return;
    }
    submitting.current = true;
    setBusy(true);
    setError("");
    setInvalidField(null);
    try {
      await login(username.trim(), password, remember);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "登录失败");
      setInvalidField("both");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };

  return (
    <main className="login-shell">
      <div className="login-content">
        <header className="login-brand">
          <img className="brand-mark" src="/automedia.svg" alt="" width={50} height={50} />
          <h1>AutoMedia</h1>
          <p>登录你的媒体工作台</p>
        </header>
        <form className="login-card" onSubmit={submit}>
          {notice && <p role="status">{notice}</p>}
          <div className="login-field">
            <Label htmlFor="login-username">用户名</Label>
            <Input id="login-username" name="username" placeholder="automedia" autoComplete="username" autoCapitalize="none"
              autoFocus={typeof window.matchMedia === "function" && window.matchMedia("(hover: hover) and (pointer: fine)").matches}
              spellCheck={false} value={username} onChange={event => setUsername(event.target.value)}
              aria-invalid={invalidField === "username" || invalidField === "both" ? true : undefined}
              aria-describedby="login-error" enterKeyHint="next" />
          </div>
          <div className="login-field">
            <Label htmlFor="login-password">密码</Label>
            <div className="login-password">
              <Input
                id="login-password" name="password"
                type={reveal ? "text" : "password"}
                autoComplete="current-password"
                enterKeyHint="go"
                aria-invalid={invalidField === "password" || invalidField === "both" ? true : undefined}
                aria-describedby="login-error"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
              {/* 长密码里错一个字符，密码框自己说不出来；看得见才好排查。 */}
              <Button variant="ghost" size="icon"
                type="button"
                aria-label={reveal ? "隐藏密码" : "显示密码"}
                aria-pressed={reveal}
                onClick={() => setReveal((current) => !current)}
              >
                {reveal ? <EyeOff size={16} /> : <Eye size={16} />}
              </Button>
            </div>
            {/* 这一行常驻，平时是空的：live region 要先在 DOM 里、后填内容，读屏才
                播得出来；顺带它占的位置不会随着报错出现把整张卡往上顶一格。 */}
            <span className="form-error" id="login-error" role="alert">{error}</span>
          </div>
          <Label className="remember-login"><NativeCheckbox checked={remember}
            onChange={e => setRemember(e.target.checked)} />记住登录（30 天）</Label>
          <Button type="submit" disabled={busy}>
            {busy ? "正在登录…" : "登录"}
          </Button>
        </form>
      </div>
    </main>
  );
}
