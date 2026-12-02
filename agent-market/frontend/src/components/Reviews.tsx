// Reviews of paid calls: star score, who wrote it, on-chain record, the buyer's review form, and the panel that
// takes a self-custody buyer's signature so the market can carry the review to the review chain (HashKey Chain).
import { useId, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, api, errorMessage } from "../api";
import { formatCount, formatDateTime, prettyJson, timeAgo } from "../lib/format";
import { useSystem } from "../lib/system";
import type {
  OnchainStatus,
  Review,
  ReviewOnchain,
  ReviewSource,
  ReviewSubmitted,
  ReviewTicket,
  ReviewViolation,
} from "../types";
import { Hash } from "./Hash";
import { TierBadge } from "./TierBadge";
import { Alert, Badge, Button, CopyButton, cx, type Tone } from "./ui";

const REASON_MAX = 500;

export function Stars({ score, max = 5 }: { score: number; max?: number }) {
  const n = Math.max(0, Math.min(max, Math.round(score)));
  return (
    <span className="stars" role="img" aria-label={`Score ${n} out of ${max}`}>
      {Array.from({ length: max }, (_, i) => (
        <span key={i} className={i < n ? "star on" : "star"} aria-hidden="true">
          ★
        </span>
      ))}
    </span>
  );
}

const SOURCE: Record<ReviewSource, { label: string; tone: Tone; title: string }> = {
  human: { label: "Human", tone: "neutral", title: "Written by the person who paid" },
  agent: { label: "Agent", tone: "info", title: "Written over the API by the agent that paid" },
  seed: { label: "Demo history", tone: "warning", title: "Seeded for the demo. No payment was made." },
};

export function ReviewSourceBadge({ source }: { source: string }) {
  const s = SOURCE[source as ReviewSource] ?? { label: source, tone: "neutral" as Tone, title: source };
  return (
    <Badge tone={s.tone} title={s.title}>
      {s.label}
    </Badge>
  );
}

const ONCHAIN: Record<OnchainStatus, { label: string; tone: Tone }> = {
  recorded: { label: "Recorded on chain", tone: "success" },
  market_only: { label: "Market record only (custodial wallet)", tone: "neutral" },
  // a review goes on-chain only with the paying wallet's signature; until then it is the market's record
  unsigned: { label: "Market record · not on chain yet", tone: "neutral" },
  legacy: { label: "Earlier contract record", tone: "neutral" },
  waiting: { label: "Recording pending", tone: "info" },
  pending: { label: "Recording pending", tone: "info" },
  none: { label: "Not on chain", tone: "neutral" },
  skipped: { label: "Not on chain", tone: "neutral" },
  revoked: { label: "Revoked on chain", tone: "warning" },
  revoke_pending: { label: "Revocation pending", tone: "warning" },
  failed: { label: "Recording failed", tone: "danger" },
  revoke_failed: { label: "Recording failed", tone: "danger" },
  stuck: { label: "Recording needs a check", tone: "warning" },
  revoke_stuck: { label: "Revocation needs a check", tone: "warning" },
};

/** Statuses in which the paying wallet can (still) sign the review for the chain. */
const SIGNABLE = new Set<string>(["unsigned", "failed", "skipped"]);

/** Where a review stands on-chain. Nothing when on-chain recording is off (`onchain: null`). `custodial`: the call
 *  was paid from a wallet whose key the market holds, so the review never goes on-chain (market record only). */
export function OnchainState({ onchain, custodial }: { onchain: ReviewOnchain | null; custodial?: boolean }) {
  if (!onchain) return null;
  const status = custodial && (onchain.status === "unsigned" || onchain.status === "none") ? "market_only" : onchain.status;
  const s = ONCHAIN[status] ?? { label: status, tone: "neutral" as Tone };
  if (status === "market_only") {
    return (
      <Badge tone={s.tone} title="The market holds this wallet's key, so it could sign as the buyer too. Such reviews count for the seller's tier but are not put on-chain.">
        {s.label}
      </Badge>
    );
  }
  if (onchain.status !== "recorded") {
    const badge = (
      <Badge tone={s.tone} title={onchain.network}>
        {s.label}
      </Badge>
    );
    if (onchain.status === "revoked" && onchain.revoke_tx) {
      return (
        <span className="onchain-state">
          {badge}
          <Hash value={onchain.revoke_tx} label="Revocation transaction" />
        </span>
      );
    }
    return badge;
  }
  return (
    <span className="onchain-state">
      {onchain.tx_url ? (
        <a
          className="badge badge-success onchain-link"
          href={onchain.tx_url}
          target="_blank"
          rel="noreferrer"
          title={`View the record transaction in the ${onchain.network} explorer`}
        >
          {s.label} <span aria-hidden="true">↗</span>
        </a>
      ) : (
        <Badge tone="success" title={onchain.network}>
          {s.label}
        </Badge>
      )}
      {onchain.uid && <Hash value={onchain.uid} label="Review record UID" />}
    </span>
  );
}

export function ReviewItem({ review, custodial, children }: { review: Review; custodial?: boolean; children?: ReactNode }) {
  return (
    <li className="review-item">
      <div className="review-head">
        <Stars score={review.score} />
        <span className="review-score">{review.score}/5</span>
        <ReviewSourceBadge source={review.source} />
        <span className="muted small" title={formatDateTime(review.created_at)}>
          {timeAgo(review.created_at)}
        </span>
        {review.onchain && (
          <span className="review-chain">
            <OnchainState onchain={review.onchain} custodial={custodial} />
          </span>
        )}
      </div>
      <p className="review-reason">{review.reason}</p>
      {children}
    </li>
  );
}

export function ReviewList({ reviews }: { reviews: Review[] }) {
  return (
    <ul className="review-list">
      {reviews.map((r) => (
        <ReviewItem key={r.id} review={r} />
      ))}
    </ul>
  );
}

/** 403 review_rejected / 422 review_output_rejected → the rules the review broke. */
function reviewViolations(err: unknown): ReviewViolation[] | null {
  if (!(err instanceof ApiError) || (err.status !== 403 && err.status !== 422)) return null;
  const d = err.detail as { violations?: unknown } | null;
  return d && Array.isArray(d.violations) ? (d.violations as ReviewViolation[]) : null;
}

function ReviewResult({ review, custodial }: { review: ReviewSubmitted; custodial?: boolean }) {
  const held = review.status === "held";
  const c = review.credit;
  const [onchain, setOnchain] = useState(review.onchain);
  return (
    <div className="review-form review-done">
      <Alert tone={held ? "warning" : "success"} title={held ? "Waiting for an operator check" : "Review recorded"}>
        {held
          ? "Some of the wording needs a look, so the operator reads it before it is recorded. Until then it does not count toward the seller's credit."
          : undefined}
      </Alert>
      <ul className="review-list">
        <ReviewItem review={{ ...review, onchain }} custodial={custodial} />
      </ul>
      {c && (
        <p className="review-credit small">
          Seller tier <TierBadge tier={c.tier} />
          {!c.exempt && (
            <span className="muted">
              {`· ${formatCount(c.counted)} ${c.counted === 1 ? "review" : "reviews"} counted${c.average ? ` · average ${c.average}` : ""}`}
            </span>
          )}
        </p>
      )}
      {!held && onchain && (
        <OnchainRecordPanel
          review={{ ...review, onchain }}
          custodial={custodial}
          onChange={(o) => setOnchain(o)}
        />
      )}
    </div>
  );
}

/** Shown under a succeeded paid call: the payer rates it once (score 1–5 and a reason). */
export function ReviewForm({
  invocationId,
  onSubmitted,
  custodial,
}: {
  invocationId: string;
  onSubmitted?: (review: ReviewSubmitted) => void;
  /** the call was paid from the account's custodial wallet: the review stays a market record (never on-chain) */
  custodial?: boolean;
}) {
  const reasonId = useId();
  const [score, setScore] = useState(0);
  const [hover, setHover] = useState(0);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ violations: ReviewViolation[]; message: string | null } | null>(null);
  const [done, setDone] = useState<ReviewSubmitted | null>(null);

  if (done) return <ReviewResult review={done} custodial={custodial} />;

  const ready = score > 0 && reason.trim().length > 0;
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    setError(null);
    try {
      const r = await api.submitReview(invocationId, score, reason.trim());
      setDone(r);
      onSubmitted?.(r);
    } catch (err) {
      const violations = reviewViolations(err);
      setError(violations ? { violations, message: null } : { violations: [], message: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  };

  const shown = hover || score;
  return (
    <form className="review-form" onSubmit={submit} aria-label="Review this call">
      <div className="review-form-head">
        <strong>How was this call?</strong>
        <span className="muted small">One review per paid call.</span>
      </div>
      <div className="star-input" role="radiogroup" aria-label="Score" onMouseLeave={() => setHover(0)}>
        {[1, 2, 3, 4, 5].map((n) => (
          <button
            key={n}
            type="button"
            role="radio"
            aria-checked={score === n}
            aria-label={`${n} out of 5`}
            className={n <= shown ? "star-btn on" : "star-btn"}
            onClick={() => setScore(n)}
            onMouseEnter={() => setHover(n)}
            disabled={busy}
          >
            ★
          </button>
        ))}
        <span className="star-input-label">{score ? `${score}/5` : "Pick a score"}</span>
      </div>
      <label className="sr-only" htmlFor={reasonId}>
        Reason for the score
      </label>
      <textarea
        id={reasonId}
        rows={2}
        maxLength={REASON_MAX}
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        placeholder="Say briefly how the result was"
        disabled={busy}
      />
      <div className="review-form-actions">
        <span className="muted small">
          {reason.length}/{REASON_MAX}
        </span>
        <Button type="submit" size="sm" loading={busy} disabled={!ready}>
          Submit review
        </Button>
      </div>
      {error && (
        <Alert tone="danger" title="Could not submit the review">
          {error.violations.length > 0 ? (
            <ul className="review-violations">
              {error.violations.map((v, i) => (
                <li key={`${v.code}-${i}`}>
                  <strong>{v.name}</strong> — {v.detail}
                </li>
              ))}
            </ul>
          ) : (
            error.message
          )}
        </Alert>
      )}
    </form>
  );
}

const SIGNATURE_RE = /^0x[0-9a-fA-F]{130}$/;

/** 409 bodies of the ticket / signature routes → a readable line (the backend's message when it sends one). */
function onchainError(err: unknown): { code: string | null; message: string } {
  if (err instanceof ApiError && err.detail && typeof err.detail === "object") {
    const d = err.detail as { error?: unknown; message?: unknown };
    return { code: typeof d.error === "string" ? d.error : null, message: typeof d.message === "string" ? d.message : err.message };
  }
  return { code: null, message: errorMessage(err) };
}

function shellQuote(s: string): string {
  return `'${s.replace(/'/g, `'\\''`)}'`;
}

/** The three stages of an on-chain review record, for the author of a review paid from their own wallet. */
function RecordStages({ stage }: { stage: 0 | 1 | 2 }) {
  const { review } = useSystem();
  const steps = ["Recorded in the market", "Signed by the paying wallet", `On ${review.name}`];
  return (
    <ol className="record-stages" aria-label="On-chain record progress">
      {steps.map((label, i) => (
        <li key={label} className={cx("record-stage", i <= stage && "is-done", i === stage + 1 && "is-next")}>
          <span className="record-stage-dot" aria-hidden="true">
            {i <= stage ? "✓" : i + 1}
          </span>
          {label}
        </li>
      ))}
    </ol>
  );
}

/**
 * "Record on chain" for the author of a review whose call was paid from a self-custody wallet: get the market's
 * ticket (it vouches for the payment), sign its EIP-712 typed data with the paying wallet outside the browser, paste
 * the signature here; the market checks it against the paying wallet and carries the review to the review chain.
 * The browser never holds a key. Custodial payers see "Market record only": the market could sign for that wallet.
 */
export function OnchainRecordPanel({
  review,
  custodial,
  onChange,
}: {
  review: Pick<Review, "id" | "invocation_id" | "score" | "reason" | "onchain">;
  custodial?: boolean;
  onChange?: (onchain: ReviewOnchain | null) => void;
}) {
  const { review: chain } = useSystem();
  const sigId = useId();
  const [ticket, setTicket] = useState<ReviewTicket | null>(null);
  const [signature, setSignature] = useState("");
  const [busy, setBusy] = useState<"ticket" | "sign" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [marketOnly, setMarketOnly] = useState(!!custodial);
  const onchain = review.onchain;
  if (!onchain) return null;

  if (marketOnly) {
    return (
      <div className="onchain-panel">
        <p className="onchain-panel-head">
          <OnchainState onchain={onchain} custodial />
        </p>
        <p className="muted small">
          This call was paid from your account wallet, whose key the market holds. The review counts for the seller's tier, but it is not put on{" "}
          {chain.name}: the market could make that wallet's signature on its own. Pay from your own wallet to get a review on chain.
        </p>
      </div>
    );
  }

  const stage: 0 | 1 | 2 = onchain.status === "recorded" ? 2 : onchain.status === "waiting" || onchain.status === "pending" ? 1 : 0;
  const signable = SIGNABLE.has(onchain.status);

  const getTicket = async () => {
    setBusy("ticket");
    setError(null);
    try {
      setTicket(await api.reviewTicket(review.id));
    } catch (e) {
      const { code, message } = onchainError(e);
      if (code === "custody_wallet") setMarketOnly(true);
      else setError(message);
    } finally {
      setBusy(null);
    }
  };

  const sigValid = SIGNATURE_RE.test(signature.trim());
  const send = async (e: FormEvent) => {
    e.preventDefault();
    if (!sigValid || busy) return;
    setBusy("sign");
    setError(null);
    try {
      const r = await api.reviewSignature(review.id, signature.trim());
      setTicket(null);
      setSignature("");
      onChange?.(r.onchain);
    } catch (err) {
      setError(onchainError(err).message);
    } finally {
      setBusy(null);
    }
  };

  const typed = ticket ? prettyJson(ticket.typed_data) : "";
  const cli = ticket
    ? `scripts/a2a-buy.py review --review-id ${ticket.review_id} --invocation ${ticket.invocation_id} --score ${ticket.score} ` +
      `--reason ${shellQuote(ticket.reason)} --policy <owner policy file> --key-file <paying wallet key file>`
    : "";

  return (
    <div className="onchain-panel">
      <div className="onchain-panel-head">
        <strong>Record on chain</strong>
        <OnchainState onchain={onchain} />
      </div>
      <RecordStages stage={stage} />
      {stage === 2 ? (
        <p className="muted small">This review is recorded on {chain.name}, written with your paying wallet's signature.</p>
      ) : stage === 1 ? (
        <p className="muted small">Your signature is in. The market is carrying the review to {chain.name}; this can take a minute.</p>
      ) : !signable ? (
        <p className="muted small">This review cannot be signed for the chain right now.</p>
      ) : !ticket ? (
        <>
          <p className="muted small">
            You paid from your own wallet, so this review can be written on {chain.name} with that wallet's signature. The market vouches for the
            payment; the review itself is yours.
          </p>
          <Button size="sm" variant="secondary" icon="⛓" loading={busy === "ticket"} onClick={() => void getTicket()}>
            Get the ticket to sign
          </Button>
        </>
      ) : (
        <form className="onchain-sign" onSubmit={send} aria-label="Sign the review for the chain">
          <p className="small">
            Sign this EIP-712 typed data with the paying wallet <Hash value={ticket.attester} label="Paying wallet" /> (for example{" "}
            <code className="mono-sm">eth_signTypedData_v4</code>) before {formatDateTime(new Date(ticket.deadline * 1000).toISOString())}, then paste
            the signature below. Only that wallet's signature is accepted.
          </p>
          <div className="snippet">
            <pre className="json-block snippet-code onchain-ticket">{typed}</pre>
            <div className="snippet-copy">
              <CopyButton text={typed} label="Copy JSON" />
            </div>
          </div>
          <p className="muted small">
            Digest <Hash value={ticket.digest} label="EIP-712 digest" head={10} tail={8} /> · review chain {ticket.review_chain_id}
          </p>
          <details className="onchain-cli">
            <summary className="small">Or sign it with the command-line buyer</summary>
            <div className="snippet">
              <pre className="json-block snippet-code">{cli}</pre>
              <div className="snippet-copy">
                <CopyButton text={cli} />
              </div>
            </div>
          </details>
          <label className="field-label" htmlFor={sigId}>
            Signature
          </label>
          <input
            id={sigId}
            className="mono-sm"
            value={signature}
            onChange={(e) => setSignature(e.target.value)}
            placeholder="0x… (130 hex digits: r, s, v)"
            spellCheck={false}
            autoComplete="off"
          />
          {signature.trim() !== "" && !sigValid && <p className="field-error">Paste 0x followed by 130 hex digits</p>}
          <div className="review-form-actions">
            <button type="button" className="link-btn small" onClick={() => setTicket(null)} disabled={!!busy}>
              Cancel
            </button>
            <Button type="submit" size="sm" loading={busy === "sign"} disabled={!sigValid}>
              Send signature
            </Button>
          </div>
        </form>
      )}
      {error && (
        <Alert tone="danger" title="Could not record the review on chain">
          {error}
        </Alert>
      )}
    </div>
  );
}
