import { useEffect, useState, type FormEvent } from "react";
import { Navigate, useNavigate, useSearchParams } from "react-router-dom";
import { errorMessage } from "../api";
import { BrandMark } from "../components/Layout";
import { Alert, Button, Field, Tabs } from "../components/ui";
import { useAuth } from "../lib/auth";
import { useDocumentTitle } from "../lib/hooks";
import { useToast } from "../lib/toast";

type Mode = "login" | "signup";

// Demo accounts seeded by the backend (agent_market/app.py seed_demo).
const DEMO_ACCOUNTS = [
  { username: "demo", password: "demo1234", label: "데모 사용자", desc: "충전된 지갑으로 스킬 구매" },
  { username: "provider", password: "provider1234", label: "데모 공급자", desc: "업로드한 에이전트·정산 확인" },
  { username: "admin", password: "admin1234", label: "운영자", desc: "공급자 정산 실행 · 전체 원장" },
];

function safeNext(next: string | null): string {
  return next && next.startsWith("/") && !next.startsWith("//") && !next.startsWith("/login") ? next : "/";
}

export default function LoginPage() {
  useDocumentTitle("로그인");
  const { user, loading, login, signup } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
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
      toast.success(`${me.display_name || me.username}님, 환영합니다`);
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
      toast.success("가입 완료 — 지갑에 테스트 USDC 20 이 충전되었습니다");
      navigate(next === "/" ? "/chat" : next, { replace: true });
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
          <BrandMark size={40} />
          <div>
            <h1>Agent Market</h1>
            <p className="muted small">로그인하면 내장 지출 가드가 지키는 보관 지갑이 함께 연결됩니다.</p>
          </div>
        </div>

        <Tabs<Mode>
          label="로그인 방식"
          value={mode}
          onChange={setMode}
          tabs={[
            { id: "login", label: "로그인" },
            { id: "signup", label: "회원가입" },
          ]}
        />

        <form className="stack" onSubmit={onSubmit}>
          <Field label="아이디" htmlFor="auth-user" hint={mode === "signup" ? "3~32자 영문·숫자·-·_" : undefined}>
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
          <Field label="비밀번호" htmlFor="auth-pass" hint={mode === "signup" ? "6자 이상" : undefined}>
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
            <Field label="표시 이름 (선택)" htmlFor="auth-name">
              <input id="auth-name" value={displayName} onChange={(e) => setDisplayName(e.target.value)} maxLength={40} />
            </Field>
          )}
          {error && <Alert tone="danger">{error}</Alert>}
          <Button type="submit" size="lg" block loading={busy}>
            {mode === "login" ? "로그인" : "가입하고 지갑 만들기"}
          </Button>
          {mode === "signup" && (
            <p className="muted small">가입하면 사용자 에이전트 지갑이 만들어지고 테스트 USDC 20 이 지급됩니다. 기본 정책: 건당 $1.00, 일일 $10.00, $0.08 초과 시 승인.</p>
          )}
        </form>

        <div className="demo-accounts">
          <p className="subhead">데모 계정으로 바로 시작</p>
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
