// Reviews of paid calls: star score, who wrote it, on-chain record, and the buyer's review form.
import { useId, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, api, errorMessage } from "../api";
import { formatCount, formatDateTime, timeAgo } from "../lib/format";
import type { OnchainStatus, Review, ReviewOnchain, ReviewSource, ReviewSubmitted, ReviewViolation } from "../types";
import { Hash } from "./Hash";
import { TierBadge } from "./TierBadge";
import { Alert, Badge, Button, type Tone } from "./ui";

const REASON_MAX = 500;

export function Stars({ score, max = 5 }: { score: number; max?: number }) {
  const n = Math.max(0, Math.min(max, Math.round(score)));
  return (
    <span className="stars" role="img" aria-label={`${n} out of ${max}`}>
      {Array.from({ length: max }, (_, i) => (
        <span key={i} className={i < n ? "star on" : "star"} aria-hidden="true">
          ★
        </span>
      ))}
    </span>
  );
}

const SOURCE: Record<ReviewSource, { label: string; tone: Tone; title: string }> = {
  human: { label: "Person", tone: "neutral", title: "A review left directly by the person who paid" },
  agent: { label: "Agent", tone: "info", title: "A review left through the API by the agent that paid" },
  seed: { label: "Demo history", tone: "warning", title: "History added in advance for the demo. No real payment was made." },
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
  recorded: { label: "Recorded on-chain", tone: "success" },
  unsigned: { label: "Waiting for the buyer's signature", tone: "neutral" },
  legacy: { label: "Earlier contract record", tone: "neutral" },
  waiting: { label: "Waiting to be recorded", tone: "info" },
  pending: { label: "Waiting to be recorded", tone: "info" },
  none: { label: "Not on-chain", tone: "neutral" },
  skipped: { label: "Not on-chain", tone: "neutral" },
  revoked: { label: "Voided on-chain", tone: "warning" },
  revoke_pending: { label: "Voiding", tone: "warning" },
  failed: { label: "Recording failed", tone: "danger" },
  revoke_failed: { label: "Recording failed", tone: "danger" },
  stuck: { label: "Needs a look", tone: "warning" },
  revoke_stuck: { label: "Voiding needs a look", tone: "warning" },
};

/** Where a review stands on-chain. Nothing when on-chain recording is off (`onchain: null`). */
export function OnchainState({ onchain }: { onchain: ReviewOnchain | null }) {
  if (!onchain) return null;
  const s = ONCHAIN[onchain.status] ?? { label: onchain.status, tone: "neutral" as Tone };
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
          <Hash value={onchain.revoke_tx} label="Void transaction" />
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
          title={`View the recording transaction on the ${onchain.network} explorer`}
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

export function ReviewItem({ review, children }: { review: Review; children?: ReactNode }) {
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
            <OnchainState onchain={review.onchain} />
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

function ReviewResult({ review }: { review: ReviewSubmitted }) {
  const held = review.status === "held";
  const c = review.credit;
  return (
    <div className="review-form review-done">
      <Alert tone={held ? "warning" : "success"} title={held ? "Held for review by a person" : "Review recorded"}>
        {held ? "Some wording needs a check, so an operator will look before it is recorded. Until then it does not count toward the seller's credit." : undefined}
      </Alert>
      <ul className="review-list">
        <ReviewItem review={review} />
      </ul>
      {c && (
        <p className="review-credit small">
          Seller tier <TierBadge tier={c.tier} />
          {!c.exempt && (
            <span className="muted">
              {" "}
              · {formatCount(c.counted)} {c.counted === 1 ? "review" : "reviews"} counted{c.average ? ` · average ${c.average}` : ""}
            </span>
          )}
        </p>
      )}
    </div>
  );
}

/** Shown under a succeeded paid call: the payer rates it once (score 1–5 and a reason). */
export function ReviewForm({
  invocationId,
  onSubmitted,
}: {
  invocationId: string;
  onSubmitted?: (review: ReviewSubmitted) => void;
}) {
  const reasonId = useId();
  const [score, setScore] = useState(0);
  const [hover, setHover] = useState(0);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ violations: ReviewViolation[]; message: string | null } | null>(null);
  const [done, setDone] = useState<ReviewSubmitted | null>(null);

  if (done) return <ReviewResult review={done} />;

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
    <form className="review-form" onSubmit={submit} aria-label="Call review">
      <div className="review-form-head">
        <strong>How was this call?</strong>
        <span className="muted small">You can leave one review per paid call.</span>
      </div>
      <div className="star-input" role="radiogroup" aria-label="Score" onMouseLeave={() => setHover(0)}>
        {[1, 2, 3, 4, 5].map((n) => (
          <button
            key={n}
            type="button"
            role="radio"
            aria-checked={score === n}
            aria-label={`${n}`}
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
        Reason for the review
      </label>
      <textarea
        id={reasonId}
        rows={2}
        maxLength={REASON_MAX}
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        placeholder="Briefly describe how the result was"
        disabled={busy}
      />
      <div className="review-form-actions">
        <span className="muted small">
          {reason.length}/{REASON_MAX}
        </span>
        <Button type="submit" size="sm" loading={busy} disabled={!ready}>
          Leave a review
        </Button>
      </div>
      {error && (
        <Alert tone="danger" title="Could not leave the review">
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
