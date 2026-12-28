import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  publicDir: "../assets",
  server: {
    proxy: { "/api": "http://127.0.0.1:8423" },
  },
  build: {
    outDir: "../src/duckets/web/dist",
    emptyOutDir: true,
    // The server's security policy blocks a font tucked into the CSS, and dev mode doesn't show it.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
  },
});
