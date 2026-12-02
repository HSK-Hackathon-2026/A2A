import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { installTranslationGuard } from "./lib/translationGuard";
import "./styles/base.css";
import "./styles/components.css";
import "./styles/stepper.css";
import "./styles/pages.css";
import "./styles/chat.css";
import "./styles/guard.css";
import "./styles/policy.css";
import "./styles/delego.css";
import "./styles/airport.css";

// before React touches the DOM: a translated page must not unmount the app
installTranslationGuard();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ErrorBoundary scope="app">
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
