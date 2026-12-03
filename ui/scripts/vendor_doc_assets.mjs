// Copy the API-doc engines into dist/vendor so /docs and /redoc are served
// fully offline from the same origin (ADR-023 amendment 2026-11-26: owner
// ruled the pages back on; the CDN objection is answered by vendoring).
// Runs as `npm run build`'s postbuild step; dist/vendor/* is covered by the
// existing ui/dist offline tests (no remote URLs allowed in any dist file).
import { copyFileSync, mkdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dist = resolve(here, "..", "dist", "vendor");
mkdirSync(dist, { recursive: true });

const files = [
  ["swagger-ui-dist/swagger-ui.css", "swagger-ui.css"],
  ["swagger-ui-dist/swagger-ui-bundle.js", "swagger-ui-bundle.js"],
  ["swagger-ui-dist/swagger-ui-standalone-preset.js", "swagger-ui-standalone-preset.js"],
  ["redoc/bundles/redoc.standalone.js", "redoc.standalone.js"],
];
for (const [src, dst] of files) {
  copyFileSync(resolve(here, "..", "node_modules", src), join(dist, dst));
}
