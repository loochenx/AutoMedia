import { defineConfig, loadEnv, type Plugin } from "vite";
import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";

// Link the retry to the exact direct route entry in the current bundle. Rollup
// resolves its final hashed name, so a stale UI cannot accidentally execute a
// newer build's entry. Fail the build if the normal importer targets a different
// chunk or the route no longer has an explicit, stable public export.
function updatesRecoveryAsset(): Plugin {
  const stub=fileURLToPath(new URL("./src/app/recoveryAssets.ts",import.meta.url));
  const entry=fileURLToPath(new URL("./src/features/system/pages/SystemUpdatesPage.tsx",import.meta.url));
  let ref:string|undefined;
  return {
    name:"automedia-updates-recovery-asset",
    apply:"build",
    enforce:"pre",
    transform(code,id){
      if(id!==stub)return;
      const marker="systemUpdatesAsset: string | null = null";
      if(!code.includes(marker)) this.error("Missing recovery asset marker");
      ref=this.emitFile({type:"chunk",id:entry,name:"SystemUpdatesPage",preserveSignature:"strict"});
      return code.replace(marker, "systemUpdatesAsset: string | null = import.meta.ROLLUP_FILE_URL_"+ref);
    },
    generateBundle(_options,bundle){
      if(!ref)this.error("Missing updates recovery entry");
      const filename=this.getFileName(ref!);
      const chunk=bundle[filename];
      if(chunk?.type!=="chunk" || chunk.facadeModuleId!==entry || !chunk.moduleIds.includes(entry) || !chunk.exports.includes("SystemUpdatesPage") ||
         !/^assets\/SystemUpdatesPage-[\w-]{8}\.js$/.test(filename)) this.error("Unexpected updates route recovery chunk");
      const workspace=Object.values(bundle).find(x=>x.type==="chunk" && x.moduleIds.some(id=>id.endsWith("/app/AuthenticatedWorkspace.tsx")));
      if(workspace?.type!=="chunk" || !workspace.dynamicImports.includes(filename)) this.error("Updates importer and recovery entry do not match");
      // Only this proven direct, CSS-independent route uses a cache-busted
      // import. A future route-specific stylesheet requires normal preload
      // recovery, not importing around it.
      const visited=new Set<string>();
      const checkStyles=(file:string)=>{
        if(visited.has(file))return;
        visited.add(file);
        const item=bundle[file];
        if(item?.type!=="chunk")return;
        const styles=(item as typeof item & {viteMetadata?:{importedCss:Set<string>}}).viteMetadata?.importedCss;
        if(!styles || Array.from(styles).some(css=>!/^assets\/index-[\w-]{8}\.css$/.test(css))) this.error("Updates retry has an unsupported stylesheet dependency");
        item.imports.forEach(checkStyles);
      };
      checkStyles(filename);
    },
  };
}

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
    plugins: [updatesRecoveryAsset(), react(), tailwindcss()],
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
