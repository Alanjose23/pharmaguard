import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` with the API on :8000 (`uv run uvicorn pharmaguard.app:app --port 8000`)
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://localhost:8000", "/health": "http://localhost:8000" } },
});
