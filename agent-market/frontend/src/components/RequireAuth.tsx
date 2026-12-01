import type { ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { useAuth } from "../lib/auth";
import { loginFor } from "../lib/service";
import { PageLoader } from "./ui";

/** Redirects to the current service's login page (AgentPort `/login`, Delego `/delego/login`) when there is no session. */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { user, loading } = useAuth();
  const location = useLocation();
  if (loading) return <PageLoader label="Checking your session…" />;
  if (!user) return <Navigate to={loginFor(location.pathname + location.search)} replace />;
  return <>{children}</>;
}
