// OpenCode 2.x server plugin for the Windows user who runs OpenCode.
// Only supply a missing credential for this exact VPS Model Bridge endpoint.
import { execFile } from "node:child_process";
import { win32 } from "node:path";

const providerID = "claude-vps";
const endpoint = "https://gateway.example.invalid/api/v1/chat/completions";

function registryKey(output) {
  // Remove only the final line ending and the matching blank lines around
  // a formatted reg.exe result. Any extra row belongs to the value.
  const rows = output.split(/\r?\n/);
  if (rows.pop() !== "") return;
  if (rows[0] === "") {
    rows.shift();
    if (rows.pop() !== "") return;
  }
  if (rows.length === 2 && /^HKEY_CURRENT_USER\\Environment$/i.test(rows[0])) rows.shift();
  if (rows.length !== 1) return;
  // Keep the separators on both sides of the type identical, preserving spaces in the key.
  const match = /^[ \t]*CLAUDE_VPS_API_KEY([ \t]+)(REG_SZ|REG_EXPAND_SZ)\1(.+)$/i.exec(rows[0]);
  if (!match) return;
  const [, , type, key] = match;
  // Only literal keys. Never resolve references to other environment variables.
  if (type.toUpperCase() === "REG_EXPAND_SZ" && /%[^%]+%/.test(key)) return;
  return key;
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
      if (key && key.length >= 32 && !/[^!-~]/.test(key))
        request.headers.set("authorization", "Bearer " + key);
    }, { providerID });
  },
};
