import { useEffect, useState, type ReactNode } from "react";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../lib/auth";
import { formatAmount } from "../lib/format";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import { GUARD_PATH } from "./guard/links";
import { Button, LinkButton } from "./ui";

export const NAV_ITEMS: { to: string; label: string; end?: boolean }[] = [
  { to: "/", label: "마켓", end: true },
  { to: "/chat", label: "대화형 에이전트" },
  { to: "/policy", label: "지출 정책" },
  { to: "/publish", label: "에이전트 등록" },
  { to: "/integrations", label: "MCP·API 연동" },
  { to: "/standards/mandatepay", label: "표준" },
  { to: "/wallet", label: "지갑·내역" },
  { to: "/provider", label: "공급자·정산" },
];

export function BrandMark({ size = 30 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="brand-mark">
      <defs>
        <linearGradient id="am-brand" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#5b4cf0" />
          <stop offset="1" stopColor="#a855f7" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#am-brand)" />
      <path d="M11 20.5 L21 11.5" stroke="#fff" strokeOpacity=".7" strokeWidth="2" strokeLinecap="round" strokeDasharray="2 3" />
      <circle cx="10" cy="21.5" r="3.6" fill="#fff" />
      <circle cx="22" cy="10.5" r="3.6" fill="#fff" />
      <circle cx="22.5" cy="22" r="4.6" fill="#ffd166" stroke="#fff" strokeWidth="1.4" />
      <path d="M22.5 19.6v4.8M21.2 20.8h2.1a.9.9 0 0 1 0 1.8h-1.6a.9.9 0 0 0 0 1.8h2" stroke="#7a4d00" strokeWidth="0.9" fill="none" strokeLinecap="round" />
    </svg>
  );
}

function Header() {
  const { user, balance, loading, logout } = useAuth();
  const { system } = useSystem();
  const toast = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const [open, setOpen] = useState(false);

  useEffect(() => {
    setOpen(false);
  }, [location.pathname]);

  const onLogout = async () => {
    await logout();
    toast.info("로그아웃했습니다");
    navigate("/");
  };

  return (
    <header className="site-header">
      <div className="header-inner">
        <Link to="/" className="brand" aria-label="Agent Market 홈">
          <BrandMark />
          <span className="brand-name">Agent Market</span>
          {system && (
            <span className="brand-env" title={`HSP ${system.hsp.mode}`}>
              {system.hsp.mode === "sandbox" ? "SANDBOX" : system.hsp.mode.toUpperCase()}
            </span>
          )}
        </Link>

        <nav id="main-nav" className={open ? "main-nav open" : "main-nav"} aria-label="주 메뉴">
          {NAV_ITEMS.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.end} className={({ isActive }) => (isActive ? "nav-link active" : "nav-link")}>
              {n.label}
            </NavLink>
          ))}
        </nav>

        <div className="header-right">
          {loading ? null : user ? (
            <>
              <Link to="/wallet" className="balance-pill" title="내 지갑 잔액 (USDC)">
                <span className="balance-dot" aria-hidden="true" />
                <span className="balance-amount">{balance !== null ? formatAmount(balance, 4) : "…"}</span>
                <span className="balance-coin">USDC</span>
              </Link>
              <span className="user-chip" title={user.username}>
                <span className="user-avatar" aria-hidden="true">
                  {(user.display_name || user.username).slice(0, 1).toUpperCase()}
                </span>
                <span className="user-name">{user.display_name || user.username}</span>
                {user.role === "admin" && (
                  <span className="role-chip" title="운영자: 공급자 정산 실행, 전체 원장 보기">
                    운영자
                  </span>
                )}
              </span>
              <Button variant="ghost" size="sm" onClick={onLogout}>
                로그아웃
              </Button>
            </>
          ) : (
            <LinkButton to={`/login?next=${encodeURIComponent(location.pathname)}`} size="sm">
              로그인
            </LinkButton>
          )}
          <button
            type="button"
            className="nav-toggle"
            aria-expanded={open}
            aria-controls="main-nav"
            aria-label={open ? "메뉴 닫기" : "메뉴 열기"}
            onClick={() => setOpen((v) => !v)}
          >
            <span aria-hidden="true">{open ? "✕" : "☰"}</span>
          </button>
        </div>
      </div>
    </header>
  );
}

function Footer() {
  const { gatewayUrl, publicUrl } = useSystem();
  return (
    <footer className="site-footer">
      <div className="container footer-inner">
        <div className="footer-brand">
          <BrandMark size={22} />
          <span>
            <strong>Agent Market</strong> · HSP 위에서 호출마다 정산되는 AI 에이전트 마켓
          </span>
        </div>
        <nav className="footer-links" aria-label="바로가기">
          <Link to={GUARD_PATH}>지출 가드 (정책·승인·결정 로그)</Link>
          <a href={`${gatewayUrl}/`} target="_blank" rel="noopener noreferrer">
            HSP Gateway 탐색기 ↗
          </a>
          <a href={`${publicUrl}/docs`} target="_blank" rel="noopener noreferrer">
            API 문서 ↗
          </a>
          <a href={`${publicUrl}/.well-known/agent-card.json`} target="_blank" rel="noopener noreferrer">
            Agent Card ↗
          </a>
        </nav>
      </div>
    </footer>
  );
}

/** The chat itself is a full-height app; the guard page under it (/chat/guard) is a normal scrolling page. */
function isChatApp(pathname: string): boolean {
  if (!pathname.startsWith("/chat")) return false;
  return !(pathname === GUARD_PATH || pathname.startsWith(`${GUARD_PATH}/`));
}

export function Layout({ children }: { children: ReactNode }) {
  const location = useLocation();
  const appMode = isChatApp(location.pathname);
  return (
    <div className={appMode ? "shell shell-app" : "shell"}>
      <a href="#main" className="skip-link">
        본문으로 건너뛰기
      </a>
      <Header />
      <main id="main" className={appMode ? "main-app" : "main"}>
        {children}
      </main>
      {!appMode && <Footer />}
    </div>
  );
}
