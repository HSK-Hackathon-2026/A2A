// Delego's app sidebar (AI-assistant style): brand, new delegation, the menu, the AgentPort agents Delego delegates to,
// recent conversations, and the account at the bottom. It folds into an icon rail (always in the conversation app,
// which has its own conversation list) and becomes a drawer on small screens.
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../lib/auth";
import { formatAmount, timeAgo } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { DELEGO, delegoChat, isCurrentPath, loginFor } from "../lib/service";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import { AgentPortMark, DelegoMark } from "./Brand";
import { Icon, type IconName } from "./Icon";
import { cx } from "./ui";

const NAV: { to: string; label: string; icon: IconName; end?: boolean; also?: string[] }[] = [
  { to: DELEGO.home, label: "Home", icon: "home", end: true },
  { to: DELEGO.chat, label: "Chat", icon: "chat" },
  { to: DELEGO.policy, label: "Spend policy", icon: "shield", also: [DELEGO.guard] },
  { to: DELEGO.wallet, label: "Wallet", icon: "wallet" },
  { to: DELEGO.history, label: "History", icon: "history" },
  { to: DELEGO.connect, label: "A2A connect", icon: "link" },
];

export function DelegoSidebar({
  rail,
  canFold,
  onFold,
  drawer,
  onCloseDrawer,
}: {
  rail: boolean;
  canFold: boolean;
  onFold: () => void;
  drawer: boolean;
  onCloseDrawer: () => void;
}) {
  const { user, balance, loading, logout } = useAuth();
  const { system, envLabel, envTitle } = useSystem();
  const toast = useToast();
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const uid = user?.id ?? null;
  const sessions = useAsync(() => (uid && !rail ? api.chatSessions() : Promise.resolve(null)), [uid, rail, pathname]);
  const guard = useAsync(() => (uid ? api.guard() : Promise.resolve(null)), [uid, pathname]);
  const registry = useAsync(() => (rail ? Promise.resolve(null) : api.a2aRegistry()), [rail]);
  const pending = guard.data?.stats?.pending_approvals ?? 0;
  const agentCount = registry.data?.agents.length ?? 0;
  const name = user ? user.display_name || user.username : "";

  const onLogout = async () => {
    await logout();
    toast.info("Signed out");
    navigate(DELEGO.home);
  };

  return (
    <aside id="delego-sidebar" className={cx("dg-side", rail && "is-rail", drawer && "is-open")} aria-label="Delego">
      <div className="dg-side-top">
        <Link to={DELEGO.home} className="dg-side-brand" aria-label="Delego home" title={rail ? "Delego" : undefined}>
          <DelegoMark size={28} />
          <span className="dg-side-brand-text">
            <span className="dg-side-name">Delego</span>
            {system && (
              <span className="brand-env dg-side-env" title={envTitle}>
                {envLabel}
              </span>
            )}
          </span>
        </Link>
        {canFold && (
          <button type="button" className="dg-side-icon dg-side-fold" onClick={onFold} aria-label={rail ? "Expand sidebar" : "Collapse sidebar"} title={rail ? "Expand sidebar" : "Collapse sidebar"}>
            <Icon name="panel" />
          </button>
        )}
        <button type="button" className="dg-side-icon dg-side-close" onClick={onCloseDrawer} aria-label="Close menu">
          <Icon name="close" />
        </button>
      </div>

      <Link to={DELEGO.chat} className="dg-side-new" title={rail ? "New delegation" : undefined}>
        <Icon name="plus" />
        <span className="dg-side-label">New delegation</span>
      </Link>

      <nav className="dg-side-nav" aria-label="Delego menu">
        {NAV.map((n) => {
          const current = isCurrentPath(n.to, pathname, n.end, n.also);
          return (
            <Link key={n.to} to={n.to} className={cx("dg-side-link", current && "active")} aria-current={current ? "page" : undefined} title={rail ? n.label : undefined}>
              <Icon name={n.icon} />
              <span className="dg-side-label">{n.label}</span>
              {n.to === DELEGO.wallet && pending > 0 && (
                <span className="dg-side-badge" title={`${pending} awaiting human approval`}>
                  {pending}
                </span>
              )}
            </Link>
          );
        })}
      </nav>

      {!rail && (
        <div className="dg-side-scroll">
          <section className="dg-side-section" aria-labelledby="dg-side-agents">
            <h2 id="dg-side-agents" className="dg-side-heading">
              Agents
            </h2>
            <div className="dg-side-promo">
              <div className="dg-side-promo-top">
                <strong>Delegate to specialist agents</strong>
                <AgentPortMark size={26} />
              </div>
              <p>{agentCount ? `${agentCount} AgentPort agents` : "AgentPort agents"} take tasks over A2A and are paid per call through HSP.</p>
              <Link to="/market" className="dg-side-promo-btn">
                Browse AgentPort agents
              </Link>
            </div>
          </section>

          <section className="dg-side-section" aria-labelledby="dg-side-convs">
            <h2 id="dg-side-convs" className="dg-side-heading">
              Conversations
            </h2>
            {!user ? (
              <p className="dg-side-empty">{loading ? "…" : "Sign in to see your conversations"}</p>
            ) : sessions.data && sessions.data.length > 0 ? (
              <ul className="dg-side-list">
                {sessions.data.slice(0, 8).map((s) => (
                  <li key={s.id}>
                    <Link to={delegoChat(s.id)} className="dg-side-conv" title={s.title || "New conversation"}>
                      <span className="dg-side-conv-title">{s.title || "New conversation"}</span>
                      <span className="dg-side-conv-meta">{timeAgo(s.updated_at)}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="dg-side-empty">{sessions.loading ? "…" : "No recent conversations"}</p>
            )}
          </section>
        </div>
      )}

      <div className="dg-side-foot">
        {user ? (
          <>
            <Link to={DELEGO.wallet} className="dg-side-wallet" title="Balance of the wallet Delego pays from (USDC)">
              <span className="balance-dot" aria-hidden="true" />
              <span className="dg-side-label">
                <span className="dg-side-wallet-amt">{balance !== null ? formatAmount(balance, 4) : "…"}</span> USDC
              </span>
            </Link>
            <div className="dg-side-user">
              <span className="user-avatar" aria-hidden="true" title={rail ? name : undefined}>
                {name.slice(0, 1).toUpperCase()}
              </span>
              <span className="dg-side-user-text dg-side-label">
                <strong>{name}</strong>
                {user.role === "admin" && <span className="role-chip">Operator</span>}
              </span>
              <button type="button" className="dg-side-icon" onClick={() => void onLogout()} aria-label="Sign out" title="Sign out">
                <Icon name="signout" />
              </button>
            </div>
          </>
        ) : (
          !loading && (
            <Link to={loginFor(pathname + search)} className="dg-side-signin" title={rail ? "Sign in" : undefined}>
              <Icon name="signin" />
              <span className="dg-side-label">Sign in</span>
            </Link>
          )
        )}
      </div>
    </aside>
  );
}
