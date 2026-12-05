#!/usr/bin/env node
// Headless-Chrome driver for the Open Analyst web UI, speaking the Chrome DevTools
// Protocol directly (no Playwright/Puppeteer dependency; needs Node >= 22 for the
// global WebSocket). Agent tooling, not product code.
//
//   node driver.mjs fixture <out.csv> [rows]     deterministic sales CSV
//   node driver.mjs smoke [--csv f] [--out dir] [--keep]
//                                                upload -> profile -> Analysis tab ->
//                                                Describe + Aggregate -> screenshots;
//                                                deletes the dataset afterwards
//   import { Page } from "./driver.mjs"          write your own scenario
//
// Env: APP_URL (default http://localhost:5173), API_URL (default
// http://localhost:8000/api/v1), CHROME_PATH (default: macOS Google Chrome).
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const APP_URL = process.env.APP_URL ?? "http://localhost:5173";
export const API_URL = process.env.API_URL ?? "http://localhost:8000/api/v1";
const CHROME = process.env.CHROME_PATH ?? "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// In-page helpers, prepended to every page.eval() body. Locate things the way the
// app labels them (aria-label / visible text), which is also what the RTL tests use.
const PAGE_LIB = `
const norm = (s) => (s || "").replace(/\\s+/g, " ").trim();
const visible = (el) => !!el && !el.closest("[hidden]") && el.getClientRects().length > 0;
function byLabel(label, root = document) {
  const els = [...root.querySelectorAll("[aria-label]")].filter((e) => e.getAttribute("aria-label") === label && visible(e));
  if (els.length) return els[0];
  for (const l of root.querySelectorAll("label")) {
    if (norm(l.textContent) === label && visible(l)) return l.querySelector("input,select") || l;
  }
  return null;
}
function button(name, root = document) {
  const all = [...root.querySelectorAll("button,[role=tab]")].filter(visible);
  return all.find((b) => b.getAttribute("aria-label") === name) || all.find((b) => norm(b.textContent) === name) || null;
}
function setValue(el, value) {
  // React tracks the native value setter; assigning el.value directly is ignored.
  const proto = el.tagName === "SELECT" ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
  el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
  if (el.tagName !== "SELECT") el.dispatchEvent(new Event("change", { bubbles: true }));
}
function region(name) {
  return [...document.querySelectorAll("section[aria-label]")].find((s) => s.getAttribute("aria-label") === name && visible(s)) || null;
}
`;

export class Page {
  /** Launch headless Chrome with a throwaway profile and attach to its tab. */
  static async launch({ port = 9333 } = {}) {
    const profileDir = mkdtempSync(join(tmpdir(), "oa-chrome-"));
    const proc = spawn(CHROME, [
      "--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${profileDir}`,
      "--no-first-run", "--no-default-browser-check", "--window-size=1440,1000", "about:blank",
    ], { stdio: "ignore" });
    proc.on("error", (e) => { throw new Error(`Cannot start Chrome at ${CHROME}: ${e.message} (set CHROME_PATH)`); });
    let targets;
    for (let i = 0; i < 50 && !targets; i += 1) {
      try { targets = await (await fetch(`http://127.0.0.1:${port}/json`)).json(); } catch { await sleep(200); }
    }
    if (!targets) throw new Error(`Chrome did not open its debugging port ${port}`);
    const target = targets.find((t) => t.type === "page");
    const page = new Page(proc, new WebSocket(target.webSocketDebuggerUrl), profileDir);
    await new Promise((r) => page.ws.addEventListener("open", r, { once: true }));
    for (const domain of ["Page", "Runtime", "DOM", "Network"]) await page.send(`${domain}.enable`);
    await page.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
    return page;
  }

  constructor(proc, ws, profileDir) {
    Object.assign(this, { proc, ws, profileDir, id: 0, pending: new Map() });
    this.console = []; this.exceptions = []; this.requests = []; this.responses = [];
    ws.addEventListener("message", (event) => {
      const msg = JSON.parse(event.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve: ok, reject } = this.pending.get(msg.id); this.pending.delete(msg.id);
        msg.error ? reject(new Error(msg.error.message)) : ok(msg.result);
      } else if (msg.method === "Runtime.consoleAPICalled") {
        this.console.push({ type: msg.params.type, text: msg.params.args.map((a) => a.value ?? a.description).join(" ") });
      } else if (msg.method === "Network.requestWillBeSent") {
        this.requests.push({ method: msg.params.request.method, url: msg.params.request.url });
      } else if (msg.method === "Network.responseReceived") {
        this.responses.push({ status: msg.params.response.status, url: msg.params.response.url });
      } else if (msg.method === "Runtime.exceptionThrown") {
        this.exceptions.push(msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text);
      }
    });
  }

  send(method, params = {}) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((ok, reject) => this.pending.set(id, { resolve: ok, reject }));
  }

  /** Run a function body in the page (with PAGE_LIB in scope); `return` a JSON value. */
  async eval(body) {
    const expression = `(async () => { ${PAGE_LIB}\n${body} })()`;
    const res = await this.send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (res.exceptionDetails) throw new Error(res.exceptionDetails.exception?.description ?? res.exceptionDetails.text);
    return res.result.value;
  }

  async nav(url = APP_URL) { await this.send("Page.navigate", { url }); await this.waitFor("document.readyState === 'complete'"); }

  /** Poll a page-side JS expression (PAGE_LIB in scope) until truthy. */
  async waitFor(predicate, timeout = 15000, what = predicate) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      if (await this.eval(`return !!(${predicate});`).catch(() => false)) return;
      await sleep(100);
    }
    throw new Error(`Timed out waiting for: ${what}`);
  }

  waitText(text, timeout) {
    return this.waitFor(`document.body.innerText.includes(${JSON.stringify(text)})`, timeout, `text "${text}"`);
  }

  /** Click a visible button/tab by aria-label or exact text. */
  async click(name) {
    const ok = await this.eval(`const b = button(${JSON.stringify(name)}); if (!b) return false; b.click(); return true;`);
    if (!ok) throw new Error(`No visible button "${name}"`);
    await sleep(50);
  }

  /** Set a <select>/<input> found by aria-label or <label> text (works for date/time inputs). */
  async select(label, value) {
    const ok = await this.eval(`const e = byLabel(${JSON.stringify(label)}); if (!e) return false; setValue(e, ${JSON.stringify(value)}); return true;`);
    if (!ok) throw new Error(`No control labelled "${label}"`);
    await sleep(30);
  }
  fill(label, value) { return this.select(label, value); }

  /** Toggle a checkbox/radio by its label text. */
  async check(label) {
    const ok = await this.eval(`const e = byLabel(${JSON.stringify(label)}); if (!e) return false; e.click(); return true;`);
    if (!ok) throw new Error(`No checkbox/radio "${label}"`);
    await sleep(30);
  }

  async upload(selector, path) {
    const { root } = await this.send("DOM.getDocument", { depth: -1, pierce: true });
    const { nodeId } = await this.send("DOM.querySelector", { nodeId: root.nodeId, selector });
    await this.send("DOM.setFileInputFiles", { nodeId, files: [resolve(path)] });
  }

  async screenshot(path) {
    const { data } = await this.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, Buffer.from(data, "base64"));
    return path;
  }

  /** Dataset id of the most recent upload, read from the app's own API calls. */
  datasetId() {
    return this.requests.map((r) => r.url.match(/datasets\/([0-9a-f-]{36})/)?.[1]).filter(Boolean).at(-1) ?? null;
  }

  close() {
    try { this.ws.close(); } catch { /* already closed */ }
    this.proc.kill();
    setTimeout(() => rmSync(this.profileDir, { recursive: true, force: true }), 500).unref();
  }
}

/** Delete a dataset (and, by cascade, its analysis records) through the API. */
export async function deleteDataset(datasetId) {
  const res = await fetch(`${API_URL}/datasets/${datasetId}`, { method: "DELETE" });
  return res.status;
}

/** Deterministic sales CSV: numeric, categorical, boolean, date and text columns. */
export function writeFixture(path, rows = 240) {
  let seed = 42;
  const rand = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31);
  const pick = (xs) => xs[Math.floor(rand() * xs.length)];
  const lines = ["order_id,region,product,revenue,units,discount,active,order_date,notes"];
  for (let i = 1; i <= rows; i += 1) {
    const units = 1 + Math.floor(rand() * 20);
    const revenue = (units * (10 + rand() * 40)).toFixed(2);
    const day = new Date(Date.UTC(2024, 0, 1) + Math.floor(rand() * 365) * 86400000).toISOString().slice(0, 10);
    lines.push([i, pick(["North", "South", "East"]), pick(["Alpha", "Beta", "Gamma"]), revenue, units,
      (rand() * 0.3).toFixed(3), rand() > 0.2, day, `"${pick(["fast delivery", "n/a", "gift wrap"])}"`].join(","));
  }
  mkdirSync(dirname(resolve(path)), { recursive: true });
  writeFileSync(path, `${lines.join("\n")}\n`);
  return path;
}

async function smoke({ csv, out, keep }) {
  const log = (...args) => console.log(...args);
  const page = await Page.launch();
  let datasetId = null;
  try {
    await page.nav();
    await page.waitText("Upload a CSV or Excel file");
    await page.upload("input[type=file]", csv);
    await page.waitFor(`button("Analysis")`, 60000, "upload + profile to finish (Analysis tab)");
    datasetId = page.datasetId();
    log("dataset:", datasetId);
    log("shot:", await page.screenshot(join(out, "01-profile.png")));

    await page.click("Analysis");
    await page.waitText("No analyses yet");

    await page.click("Describe");
    await page.click("Run analysis");
    await page.waitFor(`norm(region("Analysis result")?.querySelector("h3")?.textContent) === "Describe"`, 30000, "describe result");
    log("describe rows:", await page.eval(`return region("Analysis result").querySelectorAll("tbody tr").length;`));

    await page.click("Aggregate");
    await page.check("region");
    await page.select("Aggregation 1 function", "SUM");
    await page.select("Aggregation 1 column", "revenue");
    await page.click("Run analysis");
    await page.waitFor(`norm(region("Analysis result")?.querySelector("h3")?.textContent) === "Aggregate"`, 30000, "aggregate result");
    await page.waitFor(`region("Analysis result").querySelector("canvas")`, 10000, "aggregate chart");
    await sleep(1500); // let the ECharts entry animation finish before the screenshot
    log("aggregate:", await page.eval(`return [...region("Analysis result").querySelectorAll("tbody tr")].map((tr) => norm(tr.textContent));`));
    log("history:", await page.eval(`return region("Analysis history").querySelectorAll("li").length;`), "entries");
    log("shot:", await page.screenshot(join(out, "02-analysis.png")));

    const errors = page.console.filter((m) => m.type === "error");
    log("console errors:", errors.length, "exceptions:", page.exceptions.length);
    if (errors.length || page.exceptions.length) {
      log(JSON.stringify({ errors, exceptions: page.exceptions }, null, 2));
      process.exitCode = 1;
    } else {
      log("SMOKE OK");
    }
  } catch (error) {
    log("SMOKE FAILED:", error.message);
    await page.screenshot(join(out, "failure.png")).then((p) => log("shot:", p)).catch(() => {});
    log("last console:", JSON.stringify(page.console.slice(-10)), JSON.stringify(page.exceptions));
    process.exitCode = 1;
  } finally {
    page.close();
    if (datasetId && !keep) log("cleanup: DELETE dataset ->", await deleteDataset(datasetId));
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [command, ...rest] = process.argv.slice(2);
  const flag = (name) => { const i = rest.indexOf(name); return i >= 0 ? rest[i + 1] : undefined; };
  if (command === "fixture") {
    const [path, rows] = rest;
    if (!path) { console.error("usage: driver.mjs fixture <out.csv> [rows]"); process.exit(2); }
    console.log("wrote", writeFixture(path, rows ? Number(rows) : 240));
  } else if (command === "smoke") {
    const out = resolve(flag("--out") ?? join(tmpdir(), "open-analyst-shots"));
    const csv = flag("--csv") ?? writeFixture(join(out, "sales.csv"));
    await smoke({ csv: resolve(csv), out, keep: rest.includes("--keep") });
  } else {
    console.error("usage: driver.mjs fixture <out.csv> [rows] | smoke [--csv file] [--out dir] [--keep]");
    process.exit(2);
  }
}
