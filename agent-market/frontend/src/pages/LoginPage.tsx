import { useEffect, useState, type FormEvent } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { errorMessage } from "../api";
import { ServiceMark } from "../components/Brand";
import { Alert, Button, Field, Tabs } from "../components/ui";
import { useAuth } from "../lib/auth";
import { useDocumentTitle } from "../lib/hooks";
import { DELEGO, SERVICE, serviceOf, type ServiceId } from "../lib/service";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";

type Mode = "login" | "signup";

// Demo accounts seeded by the backend (agent_market/app.py seed_demo).
const DEMO_ACCOUNTS = [
  { username: "demo", password: "demo1234", label: "Demo user", desc: "Call agents · delegate with Delego" },
  { username: "buyer", password: "buyer1234", label: "Buyer agent", desc: "Pays HSP orders from its own wallet (CLI buyer)" },
  { username: "provider", password: "provider1234", label: "Demo provider", desc: "Uploaded agents · settlements" },
  { username: "admin", password: "admin1234", label: "Operator", desc: "Run provider settlement · full ledger" },
];

const LOGIN_COPY: Record<ServiceId, string> = {
  agentport: "Use your AgentPort account to call and publish agents and receive settlements. The same account and wallet work in Delego.",
  delego: "Sign in to Delego with your AgentPort account. Delego's Spend Guard holds the wallet key and signs only payments that pass your policy.",
};

function safeNext(next: string | null, fallback: string): string {
  const ok = next && next.startsWith("/") && !next.startsWith("//") && !next.startsWith("/login") && !next.startsWith(DELEGO.login);
  return ok ? next : fallback;
}

export default function LoginPage() {
  useDocumentTitle("Sign in");
  const { user, loading, login, signup } = useAuth();
  const { payment } = useSystem();
  const toast = useToast();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const location = useLocation();
  const service = serviceOf(location.pathname);
  const meta = SERVICE[service];
  const next = safeNext(params.get("next"), service === "delego" ? DELEGO.chat : "/");
  const [mode, setMode] = useState<Mode>("login");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => setError(null), [mode]);

  if (!loading && user && !busy) return <Navigate to={next} replace />;

  const doLogin = async (u: string, p: string) => {
    setBusy(true);
    setError(null);
    try {
      const me = await login(u, p);
      toast.success(`Welcome, ${me.display_name || me.username}`);
      navigate(next, { replace: true });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (mode === "login") {
      await doLogin(username.trim(), password);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await signup(username.trim(), password, displayName.trim() || undefined);
      toast.success("Signed up — your account wallet is ready");
      navigate(next, { replace: true });
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="container page auth-page">
      <div className="auth-card">
        <div className="auth-brand">
          <ServiceMark service={service} size={40} />
          <div>
            <h1>{meta.name}</h1>
            <p className="muted small">{LOGIN_COPY[service]}</p>
          </div>
        </div>

        <Tabs<Mode>
          label="Sign in or sign up"
          value={mode}
          onChange={setMode}
          tabs={[
            { id: "login", label: "Sign in" },
            { id: "signup", label: "Sign up" },
          ]}
        />

        <form className="stack" onSubmit={onSubmit}>
          <Field label="Username" htmlFor="auth-user" hint={mode === "signup" ? "3–32 characters: letters, digits, - or _" : undefined}>
            <input
              id="auth-user"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              minLength={3}
              maxLength={32}
            />
          </Field>
          <Field label="Password" htmlFor="auth-pass" hint={mode === "signup" ? "At least 6 characters" : undefined}>
            <input
              id="auth-pass"
              type="password"
              autoComplete={mode === "login" ? "current-password" : "new-password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              minLength={mode === "signup" ? 6 : 1}
            />
          </Field>
          {mode === "signup" && (
            <Field label="Display name (optional)" htmlFor="auth-name">
              <input id="auth-name" value={displayName} onChange={(e) => setDisplayName(e.target.value)} maxLength={40} />
            </Field>
          )}
          {error && <Alert tone="danger">{error}</Alert>}
          <Button type="submit" size="lg" block loading={busy}>
            {mode === "login" ? "Sign in" : "Sign up and create wallet"}
          </Button>
          {mode === "signup" && (
            <p className="muted small">
              Signing up creates an account wallet on {payment.name}. It starts empty: get test {payment.coin ?? "USDC"} from the faucet link on the
              wallet page. Default spend policy: $1.00 per transaction, $10.00 per day, human approval above $0.08 — change it on Delego's Spend
              policy page.
            </p>
          )}
        </form>

        <div className="demo-accounts">
          <p className="subhead">Start with a demo account</p>
          <div className="demo-grid">
            {DEMO_ACCOUNTS.map((a) => (
              <button key={a.username} type="button" className="demo-account" onClick={() => void doLogin(a.username, a.password)} disabled={busy}>
                <strong>{a.label}</strong>
                <code className="mono-sm">{a.username}</code>
                <span className="muted small">{a.desc}</span>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
