// Error boundary: a render error shows what happened and a way out instead of a blank white page.
// `scope="page"` sits inside the service shell (header / sidebar stay usable) and clears itself when `resetKey`
// (the path) changes; `scope="app"` wraps everything as the last line of defence.
import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button } from "./ui";

interface Props {
  children: ReactNode;
  scope?: "page" | "app";
  resetKey?: string;
}

interface State {
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`[${this.props.scope ?? "page"}] render error:`, error, info.componentStack);
  }

  componentDidUpdate(prev: Props): void {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null });
  }

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    const app = this.props.scope === "app";
    return (
      <div className={app ? "crash crash-app" : "crash"} role="alert">
        <div className="crash-card">
          <span className="crash-icon" aria-hidden="true">
            ⚠️
          </span>
          <h1>Something went wrong on this page</h1>
          <p>The page hit an unexpected error and could not be shown. Reloading usually fixes it.</p>
          <code className="crash-detail">{error.message || String(error)}</code>
          <div className="crash-actions">
            <Button onClick={() => window.location.reload()}>Reload</Button>
            {app ? (
              <a className="btn btn-secondary btn-md" href="/">
                AgentPort home
              </a>
            ) : (
              <Button variant="secondary" onClick={() => this.setState({ error: null })}>
                Try again
              </Button>
            )}
          </div>
        </div>
      </div>
    );
  }
}
