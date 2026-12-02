import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage } from "../api";
import type { CallJob, CallRequest } from "../types";

const POLL_MS = 400;
const MAX_POLL_FAILURES = 15;

/**
 * Starts a paid call (POST /api/v1/me/calls) and polls the job until it leaves `running`.
 * `onFinish` fires once with the final job (and again after a `collect` that settled it).
 * A job that ends `payment_unconfirmed` (HSP has not confirmed yet; the money may have moved) is never started
 * again: `collect()` asks the market for its result (POST …/collect), which never pays twice.
 */
export function useCallJob(onFinish?: (job: CallJob) => void) {
  const [job, setJob] = useState<CallJob | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const alive = useRef(true);
  const finishRef = useRef(onFinish);

  useEffect(() => {
    finishRef.current = onFinish;
  });

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      window.clearTimeout(timer.current);
    };
  }, []);

  const poll = useCallback((id: string, failures = 0) => {
    timer.current = window.setTimeout(
      async () => {
        try {
          const j = await api.getCall(id);
          if (!alive.current) return;
          setJob(j);
          if (j.status === "running") poll(id, 0);
          else finishRef.current?.(j);
        } catch (e) {
          if (!alive.current) return;
          if (failures < MAX_POLL_FAILURES) poll(id, failures + 1);
          else setError(`Couldn't get the call status: ${errorMessage(e)}`);
        }
      },
      failures ? 1000 : POLL_MS,
    );
  }, []);

  const start = useCallback(
    async (body: CallRequest) => {
      window.clearTimeout(timer.current);
      setError(null);
      setJob(null);
      setStarting(true);
      try {
        const j = await api.startCall(body);
        if (!alive.current) return;
        setJob(j);
        if (j.status === "running") poll(j.id);
        else finishRef.current?.(j);
      } catch (e) {
        if (alive.current) setError(errorMessage(e));
      } finally {
        if (alive.current) setStarting(false);
      }
    },
    [poll],
  );

  const [collecting, setCollecting] = useState(false);
  const collect = useCallback(async () => {
    const id = job?.id;
    if (!id) return;
    setError(null);
    setCollecting(true);
    try {
      const j = await api.collectCall(id);
      if (!alive.current) return;
      setJob(j);
      if (j.status !== "payment_unconfirmed") finishRef.current?.(j);
    } catch (e) {
      if (alive.current) setError(errorMessage(e));
    } finally {
      if (alive.current) setCollecting(false);
    }
  }, [job?.id]);

  const reset = useCallback(() => {
    window.clearTimeout(timer.current);
    setJob(null);
    setError(null);
  }, []);

  const running = starting || job?.status === "running";
  return { job, start, reset, collect, collecting, starting, running, error };
}
