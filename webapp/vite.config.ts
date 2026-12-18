import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// The SPA is served from the same origin as the API in production (FastAPI
// static fallback), so the dev server only has to proxy the JSON/SSE surface.
// Keeping the proxy list explicit documents the API boundary: anything not
// listed here is a client-side asset.
const API_TARGET = process.env.LOOM_API_URL ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: Object.fromEntries(
      [
        "/sessions",
        "/batch",
        "/batches",
        "/pipelines",
        "/settings",
        "/auth",
        "/health",
        "/ready",
        "/metrics",
        "/system",
        // The rest of the surface the SPA actually calls (docs/api-index.md):
        // without these the dev server answers 404 and the skills page, the
        // inbox badge, uploads, the data picker, the pilot status, "download
        // all" and the global SSE stream are dead in development.
        "/skills",
        "/inbox",
        "/data",
        "/uploads",
        "/pilot",
        "/export",
        "/events",
      ].map((path) => [path, { target: API_TARGET, changeOrigin: false }]),
    ),
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    chunkSizeWarningLimit: 900,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (
            id.includes("node_modules/react/") ||
            id.includes("node_modules/react-dom/") ||
            id.includes("node_modules/scheduler/")
          ) {
            return "react";
          }
          if (
            id.includes("node_modules/react-markdown/") ||
            id.includes("node_modules/remark-gfm/")
          ) {
            return "markdown";
          }
          return undefined;
        },
      },
    },
  },
  test: {
    environment: "node",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
