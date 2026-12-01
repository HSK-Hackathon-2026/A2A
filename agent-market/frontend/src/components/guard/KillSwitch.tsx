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
      if (target) toast.info("Wallet frozen — every payment signature is now blocked with WALLET_FROZEN");
      else toast.success("Wallet unfrozen — signing resumes under the policy");
    } catch (e) {
      toast.error(`Couldn't change the freeze state: ${errorMessage(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const title = frozen ? "Kill switch on — all signatures blocked" : policyOff ? "Policy disabled — all payments refused" : "Guard active — signs only payments that pass the policy";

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
            Freezing immediately refuses every payment signature from this wallet, whatever the limits or merchant rules say
            (<code>WALLET_FROZEN</code>). The key stays in the guard, and signing resumes as soon as you unfreeze.
          </p>
        )}
      </div>
      <div className={cx("g-ks-actions", confirming && "is-confirming")}>
        {confirming ? (
          <div className="g-confirm" role="group" aria-labelledby={promptId}>
            <p id={promptId}>
              {frozen ? "Unfreeze the wallet? Payments that pass the policy will be signed again." : "Freeze the wallet? Payments in ongoing conversations are blocked right away too."}
            </p>
            <div className="g-confirm-actions">
              <Button size="sm" variant={frozen ? "success" : "danger"} loading={busy} onClick={() => void apply()}>
                {frozen ? "Confirm unfreeze" : "Confirm freeze"}
              </Button>
              <button ref={cancelRef} type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={close}>
                <span>Cancel</span>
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
            title={frozen ? "Click to unfreeze" : "Click to freeze the wallet (blocks all signatures)"}
          >
            <span className="g-ks-switch" aria-hidden="true">
              <span />
            </span>
            <span className="g-ks-btn-label">Freeze wallet</span>
            <span className="g-ks-state" aria-hidden="true">
              {frozen ? "On" : "Off"}
            </span>
          </button>
        )}
      </div>
    </section>
  );
}
