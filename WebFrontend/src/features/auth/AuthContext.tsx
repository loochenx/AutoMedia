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
  reconnecting?: boolean;
  notice: string;
  updateAccount: (username: string, currentPassword: string, newPassword: string | null) => Promise<void>;
  login: (username: string, password: string, remember: boolean) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const [loading, setLoading] = useState(true);
  const [authenticated, setAuthenticated] = useState(false);
  const [notice, setNotice] = useState("");
  const [reconnecting, setReconnecting] = useState(false);

  const signedOut = useCallback(() => {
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
    let retry: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController;
    let generation = 0;
    let backoff = 1000;
    const check = async () => {
      const request = ++generation;
      clearTimeout(retry);
      controller?.abort();
      const current = new AbortController();
      controller = current;
      const timeout = setTimeout(() => current.abort(), 8000);
      try {
        const session = await api<SessionStatus>("/api/v1/auth/session", { signal: controller.signal });
        if (disposed || generation !== request) return;
        backoff = 1000;
        if (session.authenticated) {
          configureApi({ csrf: session.csrfToken });
          setAuthenticated(true);
          setReconnecting(false);
        } else signedOut();
      } catch (error) {
        if (disposed || generation !== request) return;
        const unavailable = !(error instanceof ApiError) || error.status >= 500;
        if (unavailable) {
          // A timeout does not prove a logout. Hide potentially stale private data
          // until the server confirms the session; do not erase saved work.
          configureApi({ csrf: null });
          setAuthenticated(false);
          setReconnecting(true);
          retry = setTimeout(() => void check(), backoff);
          backoff = Math.min(backoff * 2, 30_000);
        } else signedOut();
      } finally {
        clearTimeout(timeout);
        if (!disposed && generation === request) setLoading(false);
      }
    };
    const refresh = () => void check();
    const changed = (event: StorageEvent) => {
      if (event.key === "automedia.auth.changed") refresh();
    };
    window.addEventListener("storage", changed);
    window.addEventListener("automedia:refresh-session", refresh);
    refresh();
    return () => {
      disposed = true;
      clearTimeout(retry);
      controller?.abort();
      window.removeEventListener("storage", changed);
      window.removeEventListener("automedia:refresh-session", refresh);
    };
  }, [signedOut]);

  const login = async (username: string, password: string, remember: boolean) => {
    const session = await post<LoginResult>("/api/v1/auth/login", { username, password, ...(remember ? { remember: true } : {}) });
    client.clear();
    setNotice("");
    configureApi({ csrf: session.csrfToken });
    setAuthenticated(true);
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  const updateAccount = async (username: string, currentPassword: string, newPassword: string | null) => {
    await post("/api/v1/auth/account", { username, currentPassword, newPassword });
    setNotice("账号已更新，请重新登录。");
    signedOut();
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  const logout = async () => {
    try {
      await timedApi("/api/v1/auth/logout", { method: "POST" });
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        throw new Error("退出结果未确认，请重试。", { cause: error });
      }
    }
    signedOut();
    writeStored("automedia.auth.changed", String(Date.now()));
  };

  return (
    <AuthContext.Provider value={{ loading, authenticated, reconnecting, notice, login, logout, updateAccount }}>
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
  const saved = ["/system/updates", "/manage/updates"].includes(window.location.pathname) ? readSavedRun() : null;
  return <main className="login-shell"><section className="login-content panel" role="status">
    <h1>正在重新连接</h1>
    {saved && <p>最后进度：{runHeading(saved.run, saved.operation)}</p>}
    {saved && <p className="muted">会话恢复后继续跟踪。</p>}
    <button type="button" onClick={() => window.dispatchEvent(new Event("automedia:refresh-session"))}>重新连接</button>
  </section></main>;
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
            <label htmlFor="login-username">用户名</label>
            <input id="login-username" name="username" placeholder="automedia" autoComplete="username" autoCapitalize="none"
              autoFocus={typeof window.matchMedia === "function" && window.matchMedia("(hover: hover) and (pointer: fine)").matches}
              spellCheck={false} value={username} onChange={event => setUsername(event.target.value)}
              aria-invalid={invalidField === "username" || invalidField === "both" ? true : undefined}
              aria-describedby="login-error" enterKeyHint="next" />
          </div>
          <div className="login-field">
            <label htmlFor="login-password">密码</label>
            <div className="login-password">
              <input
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
              <button
                type="button"
                className="quiet"
                aria-label={reveal ? "隐藏密码" : "显示密码"}
                aria-pressed={reveal}
                onClick={() => setReveal((current) => !current)}
              >
                {reveal ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
            {/* 这一行常驻，平时是空的：live region 要先在 DOM 里、后填内容，读屏才
                播得出来；顺带它占的位置不会随着报错出现把整张卡往上顶一格。 */}
            <span className="form-error" id="login-error" role="alert">{error}</span>
          </div>
          <label className="remember-login"><input type="checkbox" checked={remember}
            onChange={e => setRemember(e.target.checked)} />记住登录（30 天）</label>
          <button className="button primary" disabled={busy}>
            {busy ? "正在登录…" : "登录"}
          </button>
        </form>
      </div>
    </main>
  );
}
