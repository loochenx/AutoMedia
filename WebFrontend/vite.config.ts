import { defineConfig, loadEnv } from "vite";
import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";

export default defineConfig(({ mode }) => {
  // 本地只跑前端时，后端指向谁由 AUTOMEDIA_API_TARGET 决定：默认本机 1158，
  // 想直接对着 NAS 上那套后端调前端就设成 http://192.168.0.4:1158。
  // 用 loadEnv 而不是 process.env，是因为它同时认环境变量和 .env.local，
  // 而且不用为了一个配置项装 @types/node。
  const env = loadEnv(mode, ".", "");
  const target = env.AUTOMEDIA_API_TARGET || "http://127.0.0.1:1158";
  // 跨机时 Host 要跟着目标走，不能把 localhost:5173 带过去。
  const backend = { target, changeOrigin: true };

  return {
    plugins: [react(), tailwindcss()],
    resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
    build: {
      outDir: "dist",
      emptyOutDir: true,
      sourcemap: false,
      rollupOptions: {
        output: {
          manualChunks(id) {
            if (!id.includes("node_modules")) return undefined;
            if (id.includes("/react-dom/") || id.includes("/react-router") || id.includes("/react/") || id.includes("/scheduler/")) {
              return "react-vendor";
            }
            if (id.includes("/@tanstack/")) {
              return "query-vendor";
            }
            if (id.includes("/lucide-react/")) {
              return "icons";
            }
            return undefined;
          },
        },
      },
    },
    server: {
      proxy: {
        "/api": backend,
        "/healthz": backend,
        "/readyz": backend,
      },
    },
  };
});
