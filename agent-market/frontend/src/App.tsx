import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { RequireAuth } from "./components/RequireAuth";
import { AuthProvider } from "./lib/auth";
import { SystemProvider } from "./lib/system";
import { ToastProvider } from "./lib/toast";
import AgentPage from "./pages/AgentPage";
import ChatPage from "./pages/ChatPage";
import GuardPage from "./pages/GuardPage";
import HomePage from "./pages/HomePage";
import IntegrationsPage from "./pages/IntegrationsPage";
import LoginPage from "./pages/LoginPage";
import NotFoundPage from "./pages/NotFoundPage";
import PolicyStudioPage from "./pages/PolicyStudioPage";
import ProviderPage from "./pages/ProviderPage";
import PublishPage from "./pages/PublishPage";
import StandardsPage from "./pages/StandardsPage";
import WalletPage from "./pages/WalletPage";

export default function App() {
  return (
    <BrowserRouter>
      <ToastProvider>
        <SystemProvider>
          <AuthProvider>
            <Layout>
              <Routes>
                <Route path="/" element={<HomePage />} />
                <Route path="/agents/:id" element={<AgentPage />} />
                {/* 지출 가드 (part of 대화형 에이전트): the static `guard` segment outranks `/chat/:sessionId?`. */}
                <Route
                  path="/chat/guard"
                  element={
                    <RequireAuth>
                      <GuardPage />
                    </RequireAuth>
                  }
                />
                {/* One route with an optional segment so the page is not remounted when a session is created. */}
                <Route
                  path="/chat/:sessionId?"
                  element={
                    <RequireAuth>
                      <ChatPage />
                    </RequireAuth>
                  }
                />
                <Route
                  path="/publish"
                  element={
                    <RequireAuth>
                      <PublishPage />
                    </RequireAuth>
                  }
                />
                {/* `/mcp` is reserved by the backend SPA fallback (API prefix), so the page lives at /integrations. */}
                {/* 지출 정책: scope (what / how much) and method (channel / when) of the agent's spending */}
                <Route
                  path="/policy"
                  element={
                    <RequireAuth>
                      <PolicyStudioPage />
                    </RequireAuth>
                  }
                />
                <Route path="/integrations" element={<IntegrationsPage />} />
                <Route path="/mcp" element={<IntegrationsPage />} />
                <Route path="/standards/mandatepay" element={<StandardsPage />} />
                <Route path="/standards" element={<Navigate to="/standards/mandatepay" replace />} />
                <Route
                  path="/wallet"
                  element={
                    <RequireAuth>
                      <WalletPage />
                    </RequireAuth>
                  }
                />
                <Route path="/provider" element={<ProviderPage />} />
                <Route path="/login" element={<LoginPage />} />
                <Route path="*" element={<NotFoundPage />} />
              </Routes>
            </Layout>
          </AuthProvider>
        </SystemProvider>
      </ToastProvider>
    </BrowserRouter>
  );
}
