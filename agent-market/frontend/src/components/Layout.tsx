// Two service shells on one origin. AgentPort (`/`): the gateway to the agent economy — market, registration,
// A2A·MCP·API integration, standards, provider settlement, account wallet — under a top header. Delego (`/delego`):
// the A2A AI agent service — delegation conversations, spend policy, wallet, history, its own A2A endpoint — in an
// AI-assistant shell with a left sidebar. The account is shared.
import { useEffect, useState, type ReactNode } from "react";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../lib/auth";
import { formatAmount } from "../lib/format";
import { useMediaQuery } from "../lib/hooks";
import { DELEGO, SERVICE, isCurrentPath, loginFor, serviceOf } from "../lib/service";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import { DelegoMark, ServiceMark } from "./Brand";
import { DelegoSidebar } from "./DelegoSidebar";
import { ErrorBoundary } from "./ErrorBoundary";
import { Icon } from "./Icon";
import { ServiceToggle } from "./ServiceToggle";
import { Button, LinkButton, cx } from "./ui";

export { BrandMark } from "./Brand";

interface NavItem {
  to: string;
  label: string;
  end?: boolean;
  /** other paths under which this item is shown as current */
  also?: string[];
}

export const AGENTPORT_NAV: NavItem[] = [
  { to: "/market", label: "Market", also: ["/agents/"] },
  { to: "/publish", label: "Publish agent" },
  { to: "/integrations", label: "Integrations" },
  { to: "/standards/mandatepay", label: "Standards" },
  { to: "/provider", label: "Providers" },
  { to: "/wallet", label: "Wallet" },
];

/** AgentPort's top header. */
function Header() {
  const { user, balance, loading, logout } = useAuth();
  const { system, envLabel, envTitle, payment } = useSystem();
  const toast = useToast();
  const navigate = useNavigate();
  const location = useLocation();
  const [open, setOpen] = useState(false);
  const meta = SERVICE.agentport;

  useEffect(() => {
    setOpen(false);
  }, [location.pathname]);

  const onLogout = async () => {
    await logout();
    toast.info("Signed out");
    navigate(meta.home);
  };

  return (
    <header className="site-header site-header-agentport">
      <div className="header-inner">
        <Link to={meta.home} className="brand" aria-label={`${meta.name} home`}>
          <ServiceMark service="agentport" />
          <span className="brand-name">{meta.name}</span>
          {system && (
            <span className="brand-env" title={envTitle}>
              {envLabel}
            </span>
          )}
        </Link>

        <nav id="main-nav" className={open ? "main-nav open" : "main-nav"} aria-label={`${meta.name} menu`}>
          {AGENTPORT_NAV.map((n) => {
            const current = isCurrentPath(n.to, location.pathname, n.end, n.also);
            return (
              <NavLink key={n.to} to={n.to} end={n.end} className={() => (current ? "nav-link active" : "nav-link")} aria-current={current ? "page" : undefined}>
                {n.label}
              </NavLink>
            );
          })}
        </nav>

        <div className="header-right">
          {loading ? null : user ? (
            <>
              <Link to="/wallet" className="balance-pill" title={`Account wallet balance (${payment.coin ?? "USDC"} on ${payment.name})`}>
                <span className="balance-dot" aria-hidden="true" />
                <span className="balance-amount">{balance !== null ? formatAmount(balance, 4) : "…"}</span>
                <span className="balance-coin">{payment.coin ?? "USDC"}</span>
              </Link>
              <span className="user-chip" title={user.username}>
                <span className="user-avatar" aria-hidden="true">
                  {(user.display_name || user.username).slice(0, 1).toUpperCase()}
                </span>
                <span className="user-name">{user.display_name || user.username}</span>
                {user.role === "admin" && (
                  <span className="role-chip" title="Operator: runs provider settlement and sees the full ledger">
                    Operator
                  </span>
                )}
              </span>
              <Button variant="ghost" size="sm" onClick={onLogout}>
                Sign out
              </Button>
            </>
          ) : (
            <LinkButton to={loginFor(location.pathname + location.search)} size="sm">
              Sign in
            </LinkButton>
          )}
          <button
            type="button"
            className="nav-toggle"
            aria-expanded={open}
            aria-controls="main-nav"
            aria-label={open ? "Close menu" : "Open menu"}
            onClick={() => setOpen((v) => !v)}
          >
            <span aria-hidden="true">{open ? "✕" : "☰"}</span>
          </button>
        </div>
        <ServiceToggle current="agentport" />
      </div>
    </header>
  );
}

function AgentPortFooter() {
  const { system, payment, review, publicUrl, addressUrl } = useSystem();
  // the receiving address on the payment chain, and the review contract on the review chain
  const payTo = addressUrl(system?.hsp.pay_to, "payment");
  const resolver = review.onchain ? addressUrl(system?.reviews?.resolver, "review") : undefined;
  return (
    <footer className="site-footer">
      <div className="container footer-inner">
        <div className="footer-brand">
          <ServiceMark service="agentport" size={22} />
          <span>
            <strong>AgentPort</strong> · The Gateway to Agent Economy
          </span>
        </div>
        <nav className="footer-links" aria-label="AgentPort links">
          <Link to={DELEGO.home}>Delego — A2A AI agent →</Link>
          <a href={`${publicUrl}/a2a/agents`} target="_blank" rel="noopener noreferrer">
            A2A registry ↗
          </a>
          <a href={`${publicUrl}/.well-known/agent-card.json`} target="_blank" rel="noopener noreferrer">
            Agent Card ↗
          </a>
          {(payTo || payment.explorer) && (
            <a href={payTo ?? (payment.explorer as string)} target="_blank" rel="noopener noreferrer" title="Where call payments arrive">
              {payment.name} explorer ↗
            </a>
          )}
          {resolver && (
            <a href={resolver} target="_blank" rel="noopener noreferrer" title="Contract that holds the on-chain reviews">
              Reviews on {review.name} ↗
            </a>
          )}
          <a href={`${publicUrl}/docs`} target="_blank" rel="noopener noreferrer">
            API docs ↗
          </a>
        </nav>
      </div>
    </footer>
  );
}

/** Delego's footer: one quiet centred line, as in AI-assistant apps. */
function DelegoFooter() {
  const { payment, publicUrl } = useSystem();
  return (
    <footer className="dg-footer">
      <p>
        <strong>Delego</strong> · Think, Delegate, and Execute — delegates work to AgentPort agents over A2A and pays within your spend policy
      </p>
      <nav aria-label="Delego links">
        <Link to="/">AgentPort</Link>
        <Link to={DELEGO.guard}>Spend Guard console</Link>
        <a href={`${publicUrl}/a2a/delego/.well-known/agent-card.json`} target="_blank" rel="noopener noreferrer">
          Delego Agent Card ↗
        </a>
        {payment.explorer && (
          <a href={payment.explorer} target="_blank" rel="noopener noreferrer">
            {payment.name} explorer ↗
          </a>
        )}
      </nav>
    </footer>
  );
}

/** Delego's conversation app is full height; every other page scrolls normally. */
function isChatApp(pathname: string): boolean {
  return pathname === DELEGO.chat || pathname.startsWith(`${DELEGO.chat}/`);
}

const FOLD_KEY = "delego.sidebar";

function readFold(): boolean {
  try {
    return window.localStorage.getItem(FOLD_KEY) === "rail";
  } catch {
    return false;
  }
}

function DelegoShell({ appMode, children }: { appMode: boolean; children: ReactNode }) {
  const { pathname } = useLocation();
  const narrow = useMediaQuery("(max-width: 900px)");
  const [folded, setFolded] = useState(readFold);
  const [drawer, setDrawer] = useState(false);
  // the conversation app keeps its own conversation list, so the sidebar folds into a rail there
  const rail = !narrow && (appMode || folded);

  useEffect(() => {
    setDrawer(false);
  }, [pathname]);

  useEffect(() => {
    if (!drawer) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setDrawer(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawer]);

  const fold = () =>
    setFolded((v) => {
      try {
        window.localStorage.setItem(FOLD_KEY, v ? "full" : "rail");
      } catch {
        /* storage unavailable: keep the choice for this visit only */
      }
      return !v;
    });

  return (
    <div className={cx("dg-shell", appMode && "dg-shell-app", rail && "is-rail")}>
      <a href="#main" className="skip-link">
        Skip to content
      </a>
      <DelegoSidebar rail={rail} canFold={!appMode && !narrow} onFold={fold} drawer={narrow && drawer} onCloseDrawer={() => setDrawer(false)} />
      {narrow && drawer && <div className="dg-side-scrim" onClick={() => setDrawer(false)} aria-hidden="true" />}
      <div className="dg-main-col">
        <div className="dg-topbar">
          <button
            type="button"
            className="dg-side-icon dg-topbar-phone"
            onClick={() => setDrawer(true)}
            aria-label="Open menu"
            aria-expanded={drawer}
            aria-controls="delego-sidebar"
          >
            <Icon name="menu" />
          </button>
          <Link to={DELEGO.home} className="dg-topbar-brand dg-topbar-phone" aria-label="Delego home">
            <DelegoMark size={24} />
            <span>Delego</span>
          </Link>
          <Link to={DELEGO.chat} className="dg-side-icon dg-topbar-phone" aria-label="New delegation" title="New delegation">
            <Icon name="plus" />
          </Link>
          <ServiceToggle current="delego" />
        </div>
        <main id="main" className={appMode ? "main-app" : "main dg-main"}>
          <ErrorBoundary resetKey={pathname}>{children}</ErrorBoundary>
        </main>
        {!appMode && <DelegoFooter />}
      </div>
    </div>
  );
}

export function Layout({ children }: { children: ReactNode }) {
  const location = useLocation();
  const service = serviceOf(location.pathname);
  const appMode = isChatApp(location.pathname);

  // theme tokens live on <html> so portals (modals, toasts) follow the current service too; so does the tab icon
  useEffect(() => {
    document.documentElement.dataset.service = service;
    const icon = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
    if (icon) icon.href = service === "delego" ? "/favicon-delego.svg?v=3" : "/favicon.svg?v=3";
  }, [service]);

  if (service === "delego") return <DelegoShell appMode={appMode}>{children}</DelegoShell>;

  return (
    <div className="shell svc-agentport">
      <a href="#main" className="skip-link">
        Skip to content
      </a>
      <Header />
      <main id="main" className="main">
        <ErrorBoundary resetKey={location.pathname}>{children}</ErrorBoundary>
      </main>
      <AgentPortFooter />
    </div>
  );
}
