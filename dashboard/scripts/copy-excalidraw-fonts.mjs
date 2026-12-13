// Self-host Excalidraw's fonts so the dashboard works offline (window.EXCALIDRAW_ASSET_PATH).
import { cpSync, mkdirSync, rmSync } from "node:fs";

const from = "node_modules/@excalidraw/excalidraw/dist/prod/fonts";
const to = "public-gen/excalidraw-assets/fonts";
rmSync("public-gen", { recursive: true, force: true });
mkdirSync(to, { recursive: true });
cpSync(from, to, { recursive: true });
console.log(`copied Excalidraw fonts to ${to}`);
