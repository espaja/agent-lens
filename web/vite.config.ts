import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const runtimeEnv = (
  globalThis as { process?: { env?: Record<string, string | undefined> } }
).process?.env;
const apiPort = runtimeEnv?.AGENT_LENS_PORT || "4318";
const apiTarget =
  runtimeEnv?.LENS_API_URL || `http://127.0.0.1:${apiPort}`;
const rawWebPort = Number(
  runtimeEnv?.AGENT_LENS_WEB_PORT || runtimeEnv?.LENS_WEB_PORT || "5173",
);
const webPort =
  Number.isInteger(rawWebPort) && rawWebPort > 0 && rawWebPort <= 65535
    ? rawWebPort
    : 5173;

export default defineConfig({
  plugins: [react()],
  // A2UI 0.19 traverses Zod 3 child-list metadata. Use the compatibility
  // entry point shipped with the pinned Zod 4 package across the catalog.
  resolve: { alias: [{ find: /^zod$/, replacement: "zod/v3" }] },
  server: {
    host: "127.0.0.1",
    port: webPort,
    proxy: {
      "/api": {
        target: apiTarget,
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: { manualChunks: { react: ["react", "react-dom", "react-dom/client"] } },
    },
  },
});
