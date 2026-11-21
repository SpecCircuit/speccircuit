import { defineConfig, mergeConfig } from "vite";
import { API_PORT, WEB_PORT } from "./e2e/ports";
import base from "./vite.config";

// Serves the production build for the browser tests and proxies /api to the scratch
// demo API that e2e/serve_api.py starts. See playwright.config.ts.
export default mergeConfig(
  base,
  defineConfig({
    preview: {
      host: "127.0.0.1",
      port: WEB_PORT,
      strictPort: true,
      proxy: {
        "/api": {
          target: `http://127.0.0.1:${API_PORT}`,
          changeOrigin: true,
          ws: true,
        },
      },
    },
  }),
);
