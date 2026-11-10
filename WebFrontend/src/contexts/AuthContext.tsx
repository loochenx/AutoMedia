import { Eye, EyeOff } from "lucide-react";
import {
  createContext,
  type FormEvent,
  type ReactNode,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { api, configureApi, post } from "../api";

interface AuthState {
  loading: boolean;
  authenticated: boolean;
  login: (password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [loading, setLoading] = useState(true);
  const [authenticated, setAuthenticated] = useState(false);

  const signedOut = () => {
    configureApi({ csrf: null });
    setAuthenticated(false);
  };

  useEffect(() => {
    configureApi({ onUnauthorized: signedOut });
    api<{ authenticated: boolean; csrfToken?: string }>("/api/v1/auth/session")
      .then((session) => {
        setAuthenticated(session.authenticated);
        configureApi({ csrf: session.csrfToken });
      })
      .catch(signedOut)
      .finally(() => setLoading(false));
  }, []);

  const login = async (password: string) => {
    const session = await post<{
      authenticated: boolean;
      csrfToken: string;
    }>("/api/v1/auth/login", { password });
    configureApi({ csrf: session.csrfToken });
    setAuthenticated(true);
  };

  const logout = async () => {
    try {
      await post("/api/v1/auth/logout");
    } catch {
      // Clearing a local HttpOnly session view is still the safe outcome when
      // the server is temporarily unreachable.
    } finally {
      signedOut();
    }
  };

  return (
    <AuthContext.Provider value={{ loading, authenticated, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("AuthProvider 缺失");
  return value;
}

export function LoginPage() {
  const { login } = useAuth();
  const [password, setPassword] = useState("");
  const [reveal, setReveal] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (submitting.current) return;
    // 空密码以前是把按钮置灰。深色底上的暗蓝按钮看起来像坏了，而不像「还差点
    // 什么」——让它一直可按，按下去用同一条报错线路说清楚缺的是什么。
    if (!password) {
      setError("请输入管理员密码");
      return;
    }
    submitting.current = true;
    setBusy(true);
    setError("");
    try {
      await login(password);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "登录失败");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };

  return (
    <main className="login-shell">
      <div className="login-content">
        <header className="login-brand">
          <div className="brand-mark" aria-hidden="true">M</div>
          <h1>MediaAuto</h1>
          <p>登录你的媒体工作台</p>
        </header>
        <form className="login-card" onSubmit={submit}>
          <div className="login-field">
            <label htmlFor="login-password">管理员密码</label>
            <div className="login-password">
              <input
                autoFocus={typeof window.matchMedia === "function" && window.matchMedia("(hover: hover) and (pointer: fine)").matches}
                id="login-password"
                type={reveal ? "text" : "password"}
                autoComplete="current-password"
                enterKeyHint="go"
                aria-invalid={error ? true : undefined}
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
          <button className="button primary" disabled={busy}>
            {busy ? "正在登录…" : "登录"}
          </button>
        </form>
      </div>
    </main>
  );
}
