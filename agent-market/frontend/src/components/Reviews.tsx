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
    <span className="stars" role="img" aria-label={`${max}점 중 ${n}점`}>
      {Array.from({ length: max }, (_, i) => (
        <span key={i} className={i < n ? "star on" : "star"} aria-hidden="true">
          ★
        </span>
      ))}
    </span>
  );
}

const SOURCE: Record<ReviewSource, { label: string; tone: Tone; title: string }> = {
  human: { label: "사람", tone: "neutral", title: "결제한 사람이 직접 남긴 리뷰" },
  agent: { label: "에이전트", tone: "info", title: "결제한 에이전트가 API 로 남긴 리뷰" },
  seed: { label: "시연용 이력", tone: "warning", title: "시연을 위해 미리 넣어 둔 이력입니다. 실제 결제는 없었습니다." },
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
  recorded: { label: "체인 기록됨", tone: "success" },
  unsigned: { label: "구매자 서명 대기", tone: "neutral" },
  legacy: { label: "이전 컨트랙트 기록", tone: "neutral" },
  waiting: { label: "기록 대기", tone: "info" },
  pending: { label: "기록 대기", tone: "info" },
  none: { label: "체인 기록 없음", tone: "neutral" },
  skipped: { label: "체인 기록 없음", tone: "neutral" },
  revoked: { label: "체인에서 무효 처리됨", tone: "warning" },
  revoke_pending: { label: "무효 처리 대기", tone: "warning" },
  failed: { label: "기록 실패", tone: "danger" },
  revoke_failed: { label: "기록 실패", tone: "danger" },
  stuck: { label: "기록 확인 필요", tone: "warning" },
  revoke_stuck: { label: "무효 처리 확인 필요", tone: "warning" },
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
          <Hash value={onchain.revoke_tx} label="취소 거래" />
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
          title={`${onchain.network} 탐색기에서 기록 거래 보기`}
        >
          {s.label} <span aria-hidden="true">↗</span>
        </a>
      ) : (
        <Badge tone="success" title={onchain.network}>
          {s.label}
        </Badge>
      )}
      {onchain.uid && <Hash value={onchain.uid} label="리뷰 기록 UID" />}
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
      <Alert tone={held ? "warning" : "success"} title={held ? "운영자 확인을 기다립니다" : "리뷰가 기록됐습니다"}>
        {held ? "확인이 필요한 문구가 있어 운영자가 본 뒤에 기록합니다. 그 전까지 판매자 신용에는 반영되지 않습니다." : undefined}
      </Alert>
      <ul className="review-list">
        <ReviewItem review={review} />
      </ul>
      {c && (
        <p className="review-credit small">
          판매자 등급 <TierBadge tier={c.tier} />
          {!c.exempt && (
            <span className="muted">
              {" "}
              · 반영된 리뷰 {formatCount(c.counted)}건{c.average ? ` · 평균 ${c.average}점` : ""}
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
    <form className="review-form" onSubmit={submit} aria-label="호출 리뷰">
      <div className="review-form-head">
        <strong>이 호출은 어땠나요?</strong>
        <span className="muted small">결제한 호출마다 한 번 남길 수 있습니다.</span>
      </div>
      <div className="star-input" role="radiogroup" aria-label="점수" onMouseLeave={() => setHover(0)}>
        {[1, 2, 3, 4, 5].map((n) => (
          <button
            key={n}
            type="button"
            role="radio"
            aria-checked={score === n}
            aria-label={`${n}점`}
            className={n <= shown ? "star-btn on" : "star-btn"}
            onClick={() => setScore(n)}
            onMouseEnter={() => setHover(n)}
            disabled={busy}
          >
            ★
          </button>
        ))}
        <span className="star-input-label">{score ? `${score}/5` : "점수를 고르세요"}</span>
      </div>
      <label className="sr-only" htmlFor={reasonId}>
        리뷰 이유
      </label>
      <textarea
        id={reasonId}
        rows={2}
        maxLength={REASON_MAX}
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        placeholder="결과가 어땠는지 짧게 적어 주세요"
        disabled={busy}
      />
      <div className="review-form-actions">
        <span className="muted small">
          {reason.length}/{REASON_MAX}
        </span>
        <Button type="submit" size="sm" loading={busy} disabled={!ready}>
          리뷰 남기기
        </Button>
      </div>
      {error && (
        <Alert tone="danger" title="리뷰를 남기지 못했습니다">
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
