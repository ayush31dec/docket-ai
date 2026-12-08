import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// `npm run dev` serves the screen on :5173 and forwards /api/* to the FastAPI service (make up -> :8014).
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: { "/api": { target: "http://localhost:8014", rewrite: (p) => p.replace(/^\/api/, "") } },
  },
});
