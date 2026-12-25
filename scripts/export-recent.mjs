// Standalone local build of the same component used by Overview.
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
const require = createRequire(new URL("../web/package.json", import.meta.url));
const { build } = require("esbuild");
const result = await build({
  absWorkingDir: fileURLToPath(new URL("../",import.meta.url)),
  entryPoints: ["web/src/recent-local.tsx"],
  write: false,
  bundle: true,
  // Use the same A2UI child-list schema as the live app.
  plugins: [{
    name: "reading-catalog",
    setup(b) {
      const path = fileURLToPath(new URL("../web/node_modules/zod/v3/index.js", import.meta.url));
      b.onResolve({ filter: /^zod$/ }, () => ({ path }));
    },
  }],
  minify: true,
  target: "es2022",
  jsx: "automatic",
  outfile: "recent.js",
  define: { "process.env.NODE_ENV": '"production"' },
});
const read = (ext) => result.outputFiles.find((f) => f.path.endsWith(ext)).text;
process.stdout.write(
  `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Backread · 工作概览</title><style>body{margin:0}${read(".css")}</style></head><body><div id="root"></div><script id="reading" type="application/json">__BACKREAD_READING_JSON__</script><script>${read(".js").replace(/<\/script/gi, "<\\/script")}</script></body></html>`,
);
