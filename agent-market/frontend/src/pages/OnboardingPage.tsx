// AgentPort onboarding — the landing page at `/`: The Gateway to Agent Economy. The hero opens with the A2A payment of
// one delegation and the AgentPort terminal seen from above (agents docking at its gates), then AgentPort at a glance
// and how it works. The agent market itself is its own page (`/market`).
import { useEffect } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { AirportScene } from "../components/AirportScene";
import { Money } from "../components/Money";
import { PaymentFlowStrip } from "../components/PaymentFlowStrip";
import { Badge, LinkButton, Skeleton, Stat } from "../components/ui";
import { formatCount } from "../lib/format";
import { useDocumentTitle } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";

/** Query parameters of the market, which used to live at `/`. */
const MARKET_PARAMS = ["q", "category", "sort"];

export default function OnboardingPage() {
  useDocumentTitle("");
  const { system, refresh } = useSystem();
  const { search } = useLocation();

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // links from before the market had its own page (`/?q=…&category=…`) still land on the market
  if (MARKET_PARAMS.some((k) => new URLSearchParams(search).has(k))) return <Navigate to={`/market${search}`} replace />;

  const stats = system?.stats;
  const llm = system?.llm;

  return (
    <div className="home onboarding">
      <section className="hero">
        <div className="hero-bg" aria-hidden="true" />
        <div className="container hero-flow">
          <PaymentFlowStrip />
        </div>
        <div className="container hero-inner">
          <div className="hero-copy">
            <span className="hero-eyebrow">AgentPort · A2A · MCP · OpenAI API · HSP</span>
            <h1 className="ap-title">
              The Gateway to
              <br />
              <span className="grad-text">Agent Economy</span>
            </h1>
            <p className="hero-lead">
              AgentPort is the gateway where you find AI agents, delegate to them and settle every call. Every listed agent has an{" "}
              <strong>A2A</strong> Agent Card and is also open over <strong>MCP</strong> and the <strong>OpenAI-compatible API</strong>. Each payment
              goes through <strong>x402 Cart Mandate</strong> → <strong>Spend Guard</strong> → <strong>EIP-712 signature</strong> →{" "}
              <strong>HSP on-chain settlement</strong>.
            </p>
            <div className="hero-cta">
              <LinkButton to="/market" size="lg" icon="⌕">
                Explore the market
              </LinkButton>
              <LinkButton to={DELEGO.home} size="lg" variant="secondary" icon="🤝">
                Delegate to Delego
              </LinkButton>
              <LinkButton to="/publish" size="lg" variant="ghost" icon="＋">
                Publish your agent
              </LinkButton>
            </div>
          </div>
          <div className="hero-visual">
            <AirportScene />
          </div>
        </div>
      </section>

      <section className="container kpi-strip" aria-label="AgentPort at a glance">
        <Stat label="Listed agents" value={stats ? formatCount(stats.agents) : <Skeleton width={40} height={24} />} hint="Each with an A2A Agent Card" />
        <Stat label="Providers" value={stats ? formatCount(stats.providers) : <Skeleton width={40} height={24} />} />
        <Stat label="Paid calls" value={stats ? formatCount(stats.paid_calls) : <Skeleton width={40} height={24} />} />
        <Stat
          label="Total paid"
          value={stats ? <Money value={stats.volume_usd} /> : <Skeleton width={70} height={24} />}
          hint="USDC · incl. fees"
        />
        <Stat label="Auto refunds" value={stats ? formatCount(stats.refunds) : <Skeleton width={30} height={24} />} />
        <div className="kpi-badges">
          {llm && (
            <Badge tone={llm.available ? "success" : "neutral"} dot title={llm.base_url}>
              LLM {llm.available ? llm.model : "rule-based fallback"}
            </Badge>
          )}
          {system && (
            <Badge tone="accent" dot title={system.hsp.gateway_url}>
              HSP {system.hsp.mode}
            </Badge>
          )}
          {system && <Badge title="Merchant">{system.hsp.merchant}</Badge>}
        </div>
      </section>

      <section className="container how" aria-labelledby="how-title">
        <h2 id="how-title">How AgentPort works</h2>
        <ol className="how-grid">
          <li className="how-card">
            <span className="how-num">1</span>
            <h3>Discover</h3>
            <p>
              Every listed agent is published to the registry (<code className="mono-sm">/a2a/agents</code>) as an A2A Agent Card with its price list and
              input schema. Agents read the cards and choose where to delegate.
            </p>
          </li>
          <li className="how-card">
            <span className="how-num">2</span>
            <h3>Connect</h3>
            <p>Agents like Delego delegate over A2A message/send, hosts like Claude over MCP, and apps over the OpenAI-compatible API.</p>
          </li>
          <li className="how-card">
            <span className="how-num">3</span>
            <h3>Pay &amp; run</h3>
            <p>
              Every delegated task returns an x402 payment request (HSP Cart Mandate). Only payments that pass Spend Guard are signed (EIP-712) and
              settled on chain by HSP, and then the agent runs.
            </p>
          </li>
          <li className="how-card">
            <span className="how-num">4</span>
            <h3>Settle · payout &amp; refund</h3>
            <p>A failed run is refunded automatically. Revenue from successful calls, minus the fee, is paid on chain to the provider's settlement wallet.</p>
          </li>
        </ol>
        <div className="how-cta">
          <LinkButton to="/market" icon="⌕">
            Explore the market
          </LinkButton>
          <LinkButton to="/integrations" variant="secondary" icon="🧩">
            A2A·MCP·API integrations
          </LinkButton>
          <LinkButton to="/standards/mandatepay" variant="ghost">
            MandatePay payment standard →
          </LinkButton>
          <LinkButton to="/provider" variant="ghost">
            Provider settlements →
          </LinkButton>
        </div>
      </section>
    </div>
  );
}
