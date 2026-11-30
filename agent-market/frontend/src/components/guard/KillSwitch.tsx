// Kill switch: freezing the wallet blocks every signature with WALLET_FROZEN (in-page confirmation, no window.confirm).
import { useEffect, useId, useRef, useState } from "react";
import { api, errorMessage } from "../../api";
import { useToast } from "../../lib/toast";
import type { Wallet } from "../../types";
import { Button, cx } from "../ui";

export function KillSwitch({
  wallet,
  onChanged,
  compact = false,
}: {
  wallet: Wallet | null | undefined;
  onChanged: (w: Wallet) => void;
  compact?: boolean;
}) {
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const titleId = useId();
  const promptId = useId();
  const toggleRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  const frozen = !!wallet?.frozen;
  const policyOff = !!wallet && wallet.policy?.enabled === false;

  useEffect(() => {
    if (confirming) cancelRef.current?.focus();
    else if (returnFocus.current) {
      returnFocus.current = false;
      toggleRef.current?.focus();
    }
  }, [confirming]);

  const close = () => {
    returnFocus.current = true;
    setConfirming(false);
  };

  const apply = async () => {
    if (!wallet) return;
    const target = !frozen;
    setBusy(true);
    try {
      const updated = await api.setFrozen(target);
      onChanged(updated && typeof updated === "object" && "frozen" in updated ? updated : { ...wallet, frozen: target });
      close();
      if (target) toast.info("지갑을 동결했습니다 — 이후 모든 결제 서명을 WALLET_FROZEN 으로 차단합니다");
      else toast.success("동결을 해제했습니다 — 정책에 따라 다시 서명합니다");
    } catch (e) {
      toast.error(`동결 상태를 바꾸지 못했습니다: ${errorMessage(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const title = frozen ? "킬 스위치 작동 중 — 모든 서명 차단" : policyOff ? "정책 비활성 — 모든 결제 거부" : "가드 작동 중 — 정책을 통과한 결제만 서명";

  return (
    <section className={cx("g-ks", frozen && "is-frozen", policyOff && !frozen && "is-off", compact && "is-compact")} aria-labelledby={titleId}>
      <span className="g-ks-icon" aria-hidden="true">
        {frozen ? "🧊" : policyOff ? "⏸" : "🛡"}
      </span>
      <div className="g-ks-text">
        <p className="g-ks-title" id={titleId}>
          {title}
        </p>
        {!compact && (
          <p className="g-ks-sub">
            동결하면 한도·가맹점 정책과 무관하게 이 지갑의 모든 결제 서명을 즉시 거부합니다 (<code>WALLET_FROZEN</code>). 키는 가드 안에 그대로
            보관되고, 해제하면 바로 다시 서명합니다.
          </p>
        )}
      </div>
      <div className={cx("g-ks-actions", confirming && "is-confirming")}>
        {confirming ? (
          <div className="g-confirm" role="group" aria-labelledby={promptId}>
            <p id={promptId}>
              {frozen ? "동결을 해제할까요? 정책을 통과한 결제는 다시 서명됩니다." : "지갑을 동결할까요? 진행 중인 대화의 결제도 즉시 차단됩니다."}
            </p>
            <div className="g-confirm-actions">
              <Button size="sm" variant={frozen ? "success" : "danger"} loading={busy} onClick={() => void apply()}>
                {frozen ? "해제 확인" : "동결 확인"}
              </Button>
              <button ref={cancelRef} type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={close}>
                <span>취소</span>
              </button>
            </div>
          </div>
        ) : (
          <button
            ref={toggleRef}
            type="button"
            className={cx("g-ks-btn", frozen && "is-on")}
            aria-pressed={frozen}
            disabled={!wallet}
            onClick={() => setConfirming(true)}
            title={frozen ? "눌러서 동결 해제" : "눌러서 지갑 동결 (모든 서명 차단)"}
          >
            <span className="g-ks-switch" aria-hidden="true">
              <span />
            </span>
            <span className="g-ks-btn-label">지갑 동결</span>
            <span className="g-ks-state" aria-hidden="true">
              {frozen ? "켜짐" : "꺼짐"}
            </span>
          </button>
        )}
      </div>
    </section>
  );
}
