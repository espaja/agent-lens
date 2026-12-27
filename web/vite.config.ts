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
    manifest: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (
            id.includes("/node_modules/react/") ||
            id.includes("/node_modules/react-dom/") ||
            id.includes("/node_modules/scheduler/") ||
            id.includes("/node_modules/lucide-react/") ||
            id.includes("/src/components/ui/useDialogSurface") ||
            id.includes("/src/components/ui/useRovingTabs") ||
            id.includes("/src/components/manage/useClipboardCopy") ||
            id.includes("/src/utils/timeLabels") ||
            id.includes("/src/utils/matterCopy") ||
            id.includes("/src/components/usage/format") ||
            id.includes("/src/api/checkupClient") ||
            id.includes("/src/api/attentionClient") ||
            id.includes("/src/api/mattersClient")
          ) {
            return "react";
          }
          return undefined;
        },
      },
    },
  },
});
