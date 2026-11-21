import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Dev server proxies API calls to the FastAPI backend so the control plane and
// the platform share an origin during development.
export default defineConfig({
  plugins: [react()],
  // A linked local @mildford/ui (pnpm mildford:link) has its own React in its node_modules;
  // one copy keeps hooks working. With the published package this changes nothing.
  resolve: { dedupe: ["react", "react-dom"] },
  server: {
    proxy: {
      "/api": {
        target: "http://localhost:8000",
        changeOrigin: true,
        ws: true,
      },
    },
  },
});
