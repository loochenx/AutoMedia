import {
  createContext,
  type FormEvent,
  type ReactNode,
  useContext,
  useEffect,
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
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await login(password);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "登录失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="login-shell">
      <form className="login-card" onSubmit={submit}>
        <div className="brand-mark">M</div>
        <div>
          <p className="eyebrow">MEDIA AUTOMATION</p>
          <h1>MediaVault</h1>
          <p className="muted">登录后管理媒体订阅、资源与入库任务。</p>
        </div>
        <label>
          管理员密码
          <input
            autoFocus
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </label>
        {error && <p className="form-error">{error}</p>}
        <button className="button primary" disabled={busy || !password}>
          {busy ? "正在登录…" : "登录"}
        </button>
      </form>
    </main>
  );
}
