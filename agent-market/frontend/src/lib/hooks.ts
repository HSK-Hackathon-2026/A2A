import { useCallback, useEffect, useRef, useState } from "react";
import { errorMessage } from "../api";
import { SERVICE, serviceOf } from "./service";

export interface AsyncState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => Promise<void>;
  setData: (updater: T | null | ((prev: T | null) => T | null)) => void;
}

/** Whether a CSS media query matches, kept up to date. */
export function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => typeof window !== "undefined" && window.matchMedia(query).matches);
  useEffect(() => {
    const mql = window.matchMedia(query);
    const on = () => setMatches(mql.matches);
    on();
    mql.addEventListener("change", on);
    return () => mql.removeEventListener("change", on);
  }, [query]);
  return matches;
}

/** Runs `fn` on mount and whenever `deps` change; exposes reload for manual refresh. */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[], enabled = true): AsyncState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(enabled);
  const fnRef = useRef(fn);
  const seq = useRef(0);

  useEffect(() => {
    fnRef.current = fn;
  });

  const reload = useCallback(async () => {
    const id = ++seq.current;
    setLoading(true);
    try {
      const result = await fnRef.current();
      if (id === seq.current) {
        setData(result);
        setError(null);
      }
    } catch (e) {
      if (id === seq.current) setError(errorMessage(e));
    } finally {
      if (id === seq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!enabled) {
      setLoading(false);
      return;
    }
    void reload();
    return () => {
      seq.current++;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, enabled]);

  return { data, error, loading, reload, setData };
}

export function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(t);
  }, [value, ms]);
  return v;
}

/** Calls `cb` every `ms` milliseconds while `ms` is not null. */
export function useInterval(cb: () => void, ms: number | null): void {
  const ref = useRef(cb);
  useEffect(() => {
    ref.current = cb;
  });
  useEffect(() => {
    if (ms === null) return;
    const t = window.setInterval(() => ref.current(), ms);
    return () => window.clearInterval(t);
  }, [ms]);
}

/** True while the browser tab is visible (polling pauses in background tabs). */
export function usePageVisible(): boolean {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState !== "hidden");
  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}

export interface PollState<T> {
  data: T | null;
  error: string | null;
  /** true while a foreground (initial / deps change / `reload`) request is in flight */
  loading: boolean;
  /** time of the last successful response */
  updatedAt: number | null;
  /** foreground reload (sets `loading`) */
  reload: () => Promise<void>;
  /** background refresh: supersedes an in-flight request without toggling `loading` */
  refresh: () => Promise<void>;
  setData: (updater: T | null | ((prev: T | null) => T | null)) => void;
}

/**
 * Loads on mount / when `deps` change and re-fetches every `interval` ms while the tab is visible
 * (`null` pauses). Background ticks never overlap a request still in flight and keep the previous data,
 * so a slow backend cannot starve the view and refetches do not flash.
 */
export function usePolling<T>(
  fn: () => Promise<T>,
  deps: unknown[],
  { interval, enabled = true }: { interval: number | null; enabled?: boolean },
): PollState<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(enabled);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const fnRef = useRef(fn);
  const seq = useRef(0);
  const inFlight = useRef(false);
  const visible = usePageVisible();

  useEffect(() => {
    fnRef.current = fn;
  });

  const run = useCallback(async (mode: "load" | "poll" | "refresh") => {
    if (mode === "poll" && inFlight.current) return;
    const id = ++seq.current;
    inFlight.current = true;
    if (mode === "load") setLoading(true);
    try {
      const result = await fnRef.current();
      if (id === seq.current) {
        setData(result);
        setError(null);
        setUpdatedAt(Date.now());
      }
    } catch (e) {
      if (id === seq.current) setError(errorMessage(e));
    } finally {
      if (id === seq.current) {
        inFlight.current = false;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!enabled) {
      setLoading(false);
      return;
    }
    void run("load");
    return () => {
      seq.current++;
      inFlight.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, enabled]);

  useInterval(() => void run("poll"), enabled && visible && interval !== null ? interval : null);

  // catch up as soon as a background tab becomes visible again
  const wasVisible = useRef(visible);
  useEffect(() => {
    if (visible && !wasVisible.current && enabled && interval !== null) void run("poll");
    wasVisible.current = visible;
  }, [visible, enabled, interval, run]);

  const reload = useCallback(() => run("load"), [run]);
  const refresh = useCallback(() => run("refresh"), [run]);
  return { data, error, loading, updatedAt, reload, refresh, setData };
}

/** Current timestamp, refreshed every `ms` while active. */
export function useNow(ms: number, active = true): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const t = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(t);
  }, [ms, active]);
  return now;
}

export function useDocumentTitle(title: string): void {
  useEffect(() => {
    const name = SERVICE[serviceOf(window.location.pathname)].name;
    document.title = title ? `${title} · ${name}` : name;
  }, [title]);
}

/** Copies text to the clipboard, falling back to a hidden textarea when the API is unavailable. */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}
