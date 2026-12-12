import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built into the Python package so `factory serve` (and the global install) can serve it.
export default defineConfig({
  plugins: [react()],
  publicDir: "public-gen",
  build: {
    outDir: "../src/factory/server/static",
    emptyOutDir: true,
    chunkSizeWarningLimit: 4000,
  },
  server: {
    port: 4601,
    proxy: { "/api": "http://127.0.0.1:4600" },
  },
});
