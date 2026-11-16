import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The API (uvicorn) runs on :8000 by default; proxying avoids any CORS setup.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: { "/api": process.env.API_URL || "http://127.0.0.1:8000" },
  },
});
