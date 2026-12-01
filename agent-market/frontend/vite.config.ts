import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const backend = process.env.BACKEND_URL ?? "http://localhost:4100";
const proxied = ["/api", "/v1", "/webhooks", "/media", "/providers", "/.well-known", "/healthz", "/mcp", "/a2a"];

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5100,
    proxy: Object.fromEntries(proxied.map((p) => [p, { target: backend, changeOrigin: true }])),
  },
  build: { outDir: "dist", sourcemap: false, chunkSizeWarningLimit: 1500 },
});
