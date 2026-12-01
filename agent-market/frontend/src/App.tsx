import type { ReactNode } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";
import { Layout } from "./components/Layout";
import { RequireAuth } from "./components/RequireAuth";
import { AuthProvider } from "./lib/auth";
import { DELEGO, delegoChat } from "./lib/service";
import { SystemProvider } from "./lib/system";
import { ToastProvider } from "./lib/toast";
import AgentPage from "./pages/AgentPage";
import ChatPage from "./pages/ChatPage";
import DelegoConnectPage from "./pages/DelegoConnectPage";
import DelegoHistoryPage from "./pages/DelegoHistoryPage";
import DelegoHomePage from "./pages/DelegoHomePage";
import DelegoWalletPage from "./pages/DelegoWalletPage";
import GuardPage from "./pages/GuardPage";
import IntegrationsPage from "./pages/IntegrationsPage";
import LoginPage from "./pages/LoginPage";
import MarketPage from "./pages/MarketPage";
import NotFoundPage from "./pages/NotFoundPage";
import OnboardingPage from "./pages/OnboardingPage";
import PolicyStudioPage from "./pages/PolicyStudioPage";
import ProviderPage from "./pages/ProviderPage";
import PublishPage from "./pages/PublishPage";
import StandardsPage from "./pages/StandardsPage";
import WalletPage from "./pages/WalletPage";

const auth = (page: ReactNode) => <RequireAuth>{page}</RequireAuth>;

/** Paths of the former single app (bookmarks, approval links in older MCP results) → Delego. */
function LegacyDelego({ to }: { to: "chat" | "guard" | "policy" }) {
  const { sessionId } = useParams<{ sessionId?: string }>();
  const { search } = useLocation();
  const target = to === "chat" ? delegoChat(sessionId) : to === "guard" ? DELEGO.guard : DELEGO.policy;
  return <Navigate to={`${target}${search}`} replace />;
}

export default function App() {
  return (
    <BrowserRouter>
      <ToastProvider>
        <SystemProvider>
          <AuthProvider>
            <Layout>
              <Routes>
                {/* ---------------- AgentPort — The Gateway to Agent Economy */}
                <Route path="/" element={<OnboardingPage />} />
                <Route path="/market" element={<MarketPage />} />
                <Route path="/agents/:id" element={<AgentPage />} />
                <Route path="/publish" element={auth(<PublishPage />)} />
                {/* `/mcp` is reserved by the backend (MCP endpoint), so the page lives at /integrations. */}
                <Route path="/integrations" element={<IntegrationsPage />} />
                <Route path="/standards/mandatepay" element={<StandardsPage />} />
                <Route path="/standards" element={<Navigate to="/standards/mandatepay" replace />} />
                <Route path="/provider" element={<ProviderPage />} />
                <Route path="/wallet" element={auth(<WalletPage />)} />
                <Route path="/login" element={<LoginPage />} />

                {/* ---------------- Delego — the A2A AI agent service */}
                <Route path={DELEGO.home} element={<DelegoHomePage />} />
                {/* One route with an optional segment so the page is not remounted when a conversation is created. */}
                <Route path={`${DELEGO.chat}/:sessionId?`} element={auth(<ChatPage />)} />
                {/* Spend policy: scope (what / how much) and method (channel / when) of Delego's spending */}
                <Route path={DELEGO.policy} element={auth(<PolicyStudioPage />)} />
                <Route path={DELEGO.guard} element={auth(<GuardPage />)} />
                <Route path={DELEGO.wallet} element={auth(<DelegoWalletPage />)} />
                <Route path={DELEGO.history} element={auth(<DelegoHistoryPage />)} />
                <Route path={DELEGO.connect} element={<DelegoConnectPage />} />
                <Route path={DELEGO.login} element={<LoginPage />} />

                {/* ---------------- former single-app paths */}
                <Route path="/chat/guard" element={<LegacyDelego to="guard" />} />
                <Route path="/chat/:sessionId?" element={<LegacyDelego to="chat" />} />
                <Route path="/policy" element={<LegacyDelego to="policy" />} />
                <Route path="/mcp" element={<Navigate to="/integrations" replace />} />

                <Route path="*" element={<NotFoundPage />} />
              </Routes>
            </Layout>
          </AuthProvider>
        </SystemProvider>
      </ToastProvider>
    </BrowserRouter>
  );
}
