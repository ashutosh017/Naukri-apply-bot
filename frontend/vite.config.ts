import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    // `npm run dev` serves the UI with hot reload and sends API calls to the Python app.
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
});
