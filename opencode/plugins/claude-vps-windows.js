// OpenCode 2.x server plugin for the Windows user who runs OpenCode.
// Only supply a missing credential for this exact Claude VPS endpoint.
import { execFile } from "node:child_process";
import { win32 } from "node:path";

const providerID = "claude-vps";
const endpoint = "https://gateway.example.invalid/api/v1/chat/completions";

function registryKey(output) {
  const match = /^[ \t]*CLAUDE_VPS_API_KEY[ \t]+(REG_SZ|REG_EXPAND_SZ)[ \t]+([!-~]+)[ \t]*\r?$/im.exec(output);
  if (!match || match[2].length < 32) return;
  // Only literal keys. Never resolve references to other environment variables.
  if (match[1].toUpperCase() === "REG_EXPAND_SZ" && /%[^%]+%/.test(match[2])) return;
  return match[2];
}

function readUserKey() {
  const root = process.env.SystemRoot || process.env.SYSTEMROOT;
  if (!root || !win32.isAbsolute(root)) return;
  const system32 = win32.join(root, "System32");
  return new Promise((resolve) => {
    // Read one HKCU value. Never pass the key as an argument or write it to disk.
    execFile(
      win32.join(system32, "reg.exe"),
      ["query", "HKCU\\Environment", "/v", "CLAUDE_VPS_API_KEY"],
      { cwd: system32, encoding: "utf8", windowsHide: true, timeout: 3000, maxBuffer: 16384 },
      (error, output) => resolve(error ? undefined : registryKey(output)),
    );
  });
}

export default {
  id: "claude-vps-windows",
  async setup(ctx) {
    if (process.platform !== "win32" || new URL(endpoint).hostname.endsWith(".invalid")) return;
    await ctx.session.hook("http.request", async ({ model, request }) => {
      if (model.providerID !== providerID || request.method !== "POST" || request.url !== endpoint) return;
      if (request.headers.has("authorization")) return;
      const key = await readUserKey();
      if (key) request.headers.set("authorization", "Bearer " + key);
    }, { providerID });
  },
};
