#!/usr/bin/env node
/**
 * niblit-build.js — cross-platform build orchestrator for the complete Niblit runtime.
 *
 * Usage (via package.json scripts):
 *   npm run build          — full desktop-runtime build (Tauri + PyInstaller)
 *   npm run build:ui       — installs Python package + builds niblit-ui (Vite)
 *   npm run tauri:build    — full production build: validates all sibling repos,
 *                            bundles niblit-cloud-server via PyInstaller, builds
 *                            niblit-ui (Tauri), then bundles niblit core via
 *                            PyInstaller producing dist/niblit/niblit.exe.
 *
 * Build steps (tauri:build / --tauri):
 *   1. Validate all required sibling repositories exist.
 *   2. Install the Niblit Python package in editable mode (`pip install -e .`).
 *   3. Build niblit-ui (Tauri) — produces the desktop .exe.
 *   4. Bundle niblit-cloud-server via PyInstaller → dist/_staged/cloud/.
 *   5. Stage the Tauri UI exe into dist/_staged/niblit-ui.exe.
 *   6. Bundle niblit core via PyInstaller (niblit.spec) → dist/niblit/niblit.exe.
 *
 * Build steps (build / no --tauri):
 *   1. Install the Niblit Python package in editable mode.
 *   2. Discover niblit-ui and run `npm run build` (Vite dev server bundle).
 *
 * Environment overrides:
 *   NIBLIT_UI_PATH          — absolute path to the niblit-ui repository
 *   NIBLIT_UI_ROOT          — alias for NIBLIT_UI_PATH
 *   NIBLIT_CLOUD_SERVER_PATH — absolute path to the niblit-cloud-server repository
 *   NIBLIT_LEAN_ALGOS_ROOT  — absolute path to the niblit-lean-algos repository
 *   NIBLIT_CLOUD_PYTHON / NIBLIT_LEAN_PYTHON — service build interpreters
 *   NIBLIT_BUILD_STAGING_DIR / NIBLIT_BUILD_DIST_DIR / NIBLIT_BUILD_WORK_DIR
 *   NIBLIT_SKIP_UI_BUILD    — set to 1 to reuse the existing Tauri executable
 *   PYTHON                  — path to the Python executable (default: python / python3)
 *   NIBLIT_SKIP_PYINSTALLER — set to 1 to skip PyInstaller bundling steps
 */

"use strict";

const { spawnSync } = require("child_process");
const path = require("path");
const fs = require("fs");
const crypto = require("crypto");

const tauriMode = process.argv.includes("--tauri");
const repoRoot = path.resolve(__dirname, "..");
const { buildPaths, buildEnvironment, tauriExecutable } = require('./build-paths');
const paths = buildPaths(repoRoot);
const stagedDir = paths.staged;
const distDir = paths.dist;
const buildWorkDir = paths.work;
// The Core spec reads this same staging path; never let it consume old sidecars.
Object.assign(process.env, buildEnvironment(paths));
if (process.argv.includes('--plan')) {
  console.log(JSON.stringify({ ...paths, servicesStarted: false, filesWritten: false }, null, 2));
  process.exit(0);
}
// Scoped builds redirect TEMP/TMP to a per-build directory on the selected
// build volume. Create every scoped working directory before launching native
// toolchains: MSVC link.exe must be able to create its lnk{GUID}.tmp files
// there. Previously the path was exported but never created, causing LNK1104.
for (const directory of [paths.work, paths.staged, paths.temp, paths.cache, paths.frontend, paths.tsInfo]) {
  if (directory) fs.mkdirSync(directory, { recursive: true });
}
const skipUiBuild = process.env.NIBLIT_SKIP_UI_BUILD === "1";

// ── Helpers ───────────────────────────────────────────────────────────────────

function run(cmd, opts = {}) {
  if (process.env.NIBLIT_BUILD_NO_INSTALL === '1' && /(?:\bpip\s+install\b|\bnpm(?:\.cmd)?\s+install\b)/i.test(cmd.replace(/["']/g, ''))) {
    throw new Error('Scoped builds reuse dependencies; installation requires a separately reviewed action.');
  }
  console.log(`[niblit-build] $ ${cmd}`);
  const result = spawnSync(cmd, {
    shell: true,
    stdio: "inherit",
    ...opts,
  });
  if (result.status !== 0) {
    const exitCode = result.status ?? 1;
    console.error(`[niblit-build] Command failed with exit code ${exitCode}: ${cmd}`);
    process.exit(exitCode);
  }
}

function resolvePython() {
  if (process.env.PYTHON) return process.env.PYTHON;
  for (const name of ['niblit-env', '.venv', 'venv']) {
    const interpreter = path.join(repoRoot, name, process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
    if (fs.existsSync(interpreter)) return interpreter;
  }
  return process.platform === "win32" ? "python" : "python3";
}

function resolveNpm() {
  return process.platform === "win32" ? "npm.cmd" : "npm";
}

function quoteArg(value) {
  const text = String(value);
  return `"${text.replace(/"/g, '\\"')}"`;
}

function repositoryPython(repoRoot, overrideName) {
  if (overrideName && process.env[overrideName]) return process.env[overrideName];
  const pythonRelativePath = process.platform === "win32" ? "Scripts/python.exe" : "bin/python";
  for (const envName of ["venv", ".venv"]) {
    const existingPython = path.join(repoRoot, envName, pythonRelativePath);
    if (fs.existsSync(existingPython)) return existingPython;
  }
  if (process.env.NIBLIT_BUILD_NO_INSTALL === '1') {
    throw new Error('Required existing service interpreter unavailable; configure its explicit Python override.');
  }
  const venvRoot = path.join(repoRoot, ".venv");
  const venvPython = path.join(venvRoot, pythonRelativePath);
  console.log(`[niblit-build] Creating isolated build environment: ${venvRoot}`);
  run([pythonBin, "-m", "venv", venvRoot].map(quoteArg).join(" "), { cwd: repoRoot });
  if (!fs.existsSync(venvPython)) {
    console.error(`[niblit-build] Failed to create service virtual environment: ${venvRoot}`);
    process.exit(1);
  }
  return venvPython;
}

function hasPythonModule(python, module, env = process.env) {
  const result = spawnSync(python, ["-c", `import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('${module}') else 1)`], { env });
  return result.status === 0;
}

function applyLeanEnv(env, leanRoot) {
  if (!leanRoot) {
    return env;
  }
  return {
    ...env,
    NIBLIT_LEAN_ALGOS_ROOT: leanRoot,
    NIBLIT_LEAN_ALGOS: leanRoot,
  };
}

// ── Repository discovery ──────────────────────────────────────────────────────
// All find* functions mirror the search order in modules/niblit_ui_launcher.py
// so both the build script and the Python runtime find the same repos.

/**
 * Discover the niblit-ui repository root.
 * Checks (in order): NIBLIT_UI_PATH env, NIBLIT_UI_ROOT env, sibling dirs.
 */
function findUiRoot() {
  const candidates = [
    process.env.NIBLIT_UI_PATH || "",
    process.env.NIBLIT_UI_ROOT || "",
    path.resolve(repoRoot, "..", "niblit-ui"),
    path.resolve(repoRoot, "..", "Niblit-ui"),
    path.resolve(repoRoot, "niblit-ui"),
  ].filter(Boolean);

  for (const candidate of candidates) {
    if (fs.existsSync(path.join(candidate, "package.json"))) {
      return candidate;
    }
  }
  return null;
}

/**
 * Discover the niblit-cloud-server repository root.
 * Checks: NIBLIT_CLOUD_SERVER_PATH env, then sibling dirs.
 * Marker file: app/main.py (FastAPI entry point).
 */
function findCloudServerRoot() {
  const candidates = [
    process.env.NIBLIT_CLOUD_SERVER_PATH || "",
    path.resolve(repoRoot, "..", "niblit-cloud-server"),
    path.resolve(repoRoot, "..", "Niblit-cloud-server"),
  ].filter(Boolean);

  for (const candidate of candidates) {
    if (fs.existsSync(path.join(candidate, "app", "main.py"))) {
      return candidate;
    }
  }
  return null;
}

/**
 * Confirm niblit-lean-algos is present (already a subdirectory inside this repo).
 * Falls back to the sibling directory if the subdirectory is absent.
 */
function findLeanAlgosRoot() {
  const envRoot = process.env.NIBLIT_LEAN_ALGOS_ROOT || process.env.NIBLIT_LEAN_ALGOS || "";
  if (envRoot && fs.existsSync(path.join(envRoot, "niblit_bridge"))) {
    return path.resolve(envRoot);
  }
  const sibling = path.resolve(repoRoot, "..", "niblit-lean-algos");
  if (fs.existsSync(path.join(sibling, "niblit_bridge"))) {
    return sibling;
  }
  const internal = path.join(repoRoot, "niblit-lean-algos");
  if (fs.existsSync(path.join(internal, "niblit_bridge"))) {
    return internal;
  }
  return null;
}

// ── Locate the Tauri-built executable ────────────────────────────────────────

/**
 * After `npm run tauri:build`, Tauri places the unwrapped Windows exe at:
 *   src-tauri/target/release/<binary-name>.exe
 *
 * This function returns that path, or null if not found.
 */
function findTauriExe(uiRoot) {
  // Cargo.toml names this binary niblit-ui. Never pick a stale unrelated exe.
  const executable = tauriExecutable(uiRoot);
  return fs.existsSync(executable) && fs.statSync(executable).isFile() ? executable : null;
}

// ── Step helpers ──────────────────────────────────────────────────────────────

const pythonBin = resolvePython();
const npmBin = resolveNpm();
const skipPyInstaller = (process.env.NIBLIT_SKIP_PYINSTALLER || "").trim() === "1";
const label = tauriMode ? "tauri:build" : "build";

// Validate inputs without importing Core, installing packages or touching output.
if (tauriMode || process.argv.includes('--check')) {
  const audit = spawnSync(pythonBin, [path.join(__dirname, 'check-build-contract.py')],
    { cwd: repoRoot, stdio: 'inherit' });
  if (audit.status !== 0) process.exit(audit.status ?? 1);
  if (process.argv.includes('--check')) process.exit(0);
}

console.log(`[niblit-build] ════════════════════════════════════════`);
console.log(`[niblit-build]  Niblit build  (${label})`);
console.log(`[niblit-build] ════════════════════════════════════════`);

// ── Step 0 (tauri mode only): Validate all sibling repositories ───────────────

if (tauriMode) {
  console.log("\n[niblit-build] Step 0 — Validating sibling repositories…");

  const uiRootEarly = findUiRoot();
  if (!uiRootEarly) {
    console.error("[niblit-build] ❌ niblit-ui not found.");
    console.error("[niblit-build]    Set NIBLIT_UI_PATH to the niblit-ui directory,");
    console.error("[niblit-build]    or place niblit-ui as a sibling of this repository.");
    process.exit(1);
  }
  console.log(`[niblit-build]   ✅ niblit-ui          → ${uiRootEarly}`);

  const cloudRootEarly = findCloudServerRoot();
  if (!cloudRootEarly) {
    console.error("[niblit-build] ❌ niblit-cloud-server not found.");
    console.error("[niblit-build]    Set NIBLIT_CLOUD_SERVER_PATH to the niblit-cloud-server directory,");
    console.error("[niblit-build]    or place niblit-cloud-server as a sibling of this repository.");
    process.exit(1);
  }
  console.log(`[niblit-build]   ✅ niblit-cloud-server → ${cloudRootEarly}`);

  const leanRootEarly = findLeanAlgosRoot();
  if (!leanRootEarly) {
    console.error("[niblit-build] ❌ niblit-lean-algos not found.");
    console.error("[niblit-build]    Set NIBLIT_LEAN_ALGOS_ROOT to the niblit-lean-algos directory,");
    console.error("[niblit-build]    or place niblit-lean-algos inside this repository or as a sibling.");
    process.exit(1);
  }
  console.log(`[niblit-build]   ✅ niblit-lean-algos   → ${leanRootEarly}`);

  console.log("[niblit-build] ✅ Repository validation complete.");
}

// ── Step 1: Install the Python package ───────────────────────────────────────

console.log("\n[niblit-build] Step 1 — Installing Python package (pip install -e .)…");
if (tauriMode && ["PyInstaller", "aiohttp", "ddgs", "pypdf"].every((name) => hasPythonModule(pythonBin, name))) {
  console.log("[niblit-build] ✅ Core build dependencies are available; reusing the existing environment.");
} else try {
  const editableTarget = tauriMode && !skipPyInstaller ? '".[build]"' : '"."';
  run(`${quoteArg(pythonBin)} -m pip install -e ${editableTarget}`, { cwd: repoRoot });
  console.log("[niblit-build] ✅ Python package installed.");
} catch (err) {
  // Non-fatal: package may already be installed or pip unavailable in CI.
  console.warn(`[niblit-build] ⚠️  Python install warning — continuing (${err.message})`);
}

// ── Step 2: Discover niblit-ui ────────────────────────────────────────────────

console.log("\n[niblit-build] Step 2 — Locating niblit-ui…");
const uiRoot = findUiRoot();
const leanRoot = findLeanAlgosRoot();

if (!uiRoot) {
  console.error("[niblit-build] ❌ niblit-ui not found.");
  console.error("[niblit-build]    Set NIBLIT_UI_PATH or NIBLIT_UI_ROOT to the niblit-ui directory,");
  console.error("[niblit-build]    or place niblit-ui as a sibling of this repository.");
  process.exit(1);
}
console.log(`[niblit-build] ✅ Found niblit-ui at: ${uiRoot}`);
if (tauriMode && !leanRoot) {
  console.error(
    "[niblit-build] ❌ niblit-lean-algos not found.\n" +
    "[niblit-build]    The packaged desktop runtime requires the Lean execution layer."
  );
  process.exit(1);
}
if (leanRoot) {
  Object.assign(process.env, applyLeanEnv(process.env, leanRoot));
}

// ── Step 3: Build niblit-ui ───────────────────────────────────────────────────

console.log(`\n[niblit-build] Step 3 — Building niblit-ui (${label})…`);

if (skipUiBuild) {
  console.log("[niblit-build] ⏭ NIBLIT_SKIP_UI_BUILD=1 — using the existing Tauri executable.");
} else {
  const nodeModules = path.join(uiRoot, "node_modules");
  if (!fs.existsSync(nodeModules)) {
    console.log("[niblit-build]    node_modules not found — running npm install first…");
    run(`${npmBin} install`, { cwd: uiRoot });
  }

  const buildEnv = applyLeanEnv({ ...process.env, NIBLIT_CLOUD_AUTOSTART: "1", VITE_NIBLIT_USE_DEMO: "0" }, leanRoot);
  // A developer .env may point at an old bridge. The R27 packaged test
  // launcher owns Core on 5010; never bake a stale development URL into UI.
  if (tauriMode) {
    const address = process.env.NIBLIT_PACKAGED_API_URL || "http://127.0.0.1:5010";
    const parsed = new URL(address);
    if (parsed.protocol !== 'http:' || parsed.hostname !== '127.0.0.1' || !parsed.port ||
        parsed.username || parsed.password || parsed.search || parsed.hash || parsed.pathname !== '/') {
      throw new Error('Packaged Core address must be an explicit loopback HTTP endpoint');
    }
    buildEnv.VITE_NIBLIT_API_URL = parsed.origin;
  }
  const buildCmd = tauriMode ? `${npmBin} run tauri:build` : `${npmBin} run build`;
  run(buildCmd, { cwd: uiRoot, env: buildEnv });
  console.log(`[niblit-build] ✅ niblit-ui ${label} complete.`);
}

// Release gate: do not ship a Tauri executable whose embedded web assets omit
// the animated startup mark or the View boot log control.
const uiAssetRoot = paths.frontend;
if (!fs.existsSync(uiAssetRoot)) {
  throw new Error(`UI asset output directory missing: ${uiAssetRoot}`);
}
const uiAssetFiles = [];
function collectUiAssets(directory) {
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const full = path.join(directory, entry.name);
    if (entry.isDirectory()) collectUiAssets(full);
    else if (/\.(?:html|js|css)$/i.test(entry.name)) uiAssetFiles.push(full);
  }
}
collectUiAssets(uiAssetRoot);
const uiAssetText = uiAssetFiles.map(file => fs.readFileSync(file, "utf8")).join("\n");
for (const marker of ["View boot log", "boot-logo", "boot-overlay"]) {
  if (!uiAssetText.includes(marker)) {
    throw new Error(`Packaged UI boot experience is incomplete; missing marker: ${marker}`);
  }
}
if (!/(?:@keyframes|animation:)/i.test(uiAssetText)) {
  throw new Error("Packaged UI boot animation CSS was not found.");
}
console.log("[niblit-build] ✅ UI boot logo, animation and View boot log assets verified.");

// ── Steps 4–6: Full packaging (tauri mode only) ───────────────────────────────

if (!tauriMode) {
  console.log("\n[niblit-build] ✅ Niblit build finished (dev mode — no PyInstaller packaging).");
  process.exit(0);
}

if (skipPyInstaller) {
  console.log("\n[niblit-build] ⏭  NIBLIT_SKIP_PYINSTALLER=1 — skipping PyInstaller steps.");
  console.log("[niblit-build] ✅ Niblit tauri:build finished (no packaging).");
  process.exit(0);
}

// ── Step 4: Bundle niblit-cloud-server via PyInstaller ────────────────────────

console.log("\n[niblit-build] Step 4 — Bundling niblit-cloud-server via PyInstaller…");

const cloudRoot = findCloudServerRoot(); // already validated above
const stagedCloudDir = path.join(stagedDir, "cloud");
const cloudVenvPython = repositoryPython(cloudRoot, "NIBLIT_CLOUD_PYTHON");
const cloudRequirements = path.join(cloudRoot, "requirements.txt");
if (fs.existsSync(cloudRequirements) && process.env.NIBLIT_BUILD_NO_INSTALL !== '1') {
  run([cloudVenvPython, "-m", "pip", "install", "-r", cloudRequirements].map(quoteArg).join(" "), { cwd: cloudRoot });
}
if (!hasPythonModule(cloudVenvPython, "PyInstaller")) {
  run([cloudVenvPython, "-m", "pip", "install", "pyinstaller>=6.0"].map(quoteArg).join(" "), { cwd: cloudRoot });
}
const cloudPython = cloudVenvPython;
const cloudBuildEnv = { ...process.env };

// Ensure staging directory exists.
fs.mkdirSync(stagedDir, { recursive: true });

// Build: pyinstaller --onedir --name niblit-cloud --distpath <staged>
//        app/main.py
// We pass --noconfirm to overwrite any previous output silently.
const cloudSpec = path.join(cloudRoot, "niblit-cloud-server.spec");
if (!fs.existsSync(cloudSpec)) {
  console.error("[niblit-build] Cloud-server spec not found: " + cloudSpec);
  process.exit(1);
}
const cloudPyinstallerCmd = [
  cloudPython, "-m", "PyInstaller", "--noconfirm",
  "--distpath", stagedDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_cloud"),
  cloudSpec,
].map(quoteArg).join(" ");
const nativeLlamaRoot = process.env.NIBLIT_LLAMA_CPP_ROOT || path.join(require("os").homedir(), "llama_migration", "llama.cpp");
if (!cloudBuildEnv.NIBLIT_LLAMA_CPP_ROOT && fs.existsSync(nativeLlamaRoot)) {
  cloudBuildEnv.NIBLIT_LLAMA_CPP_ROOT = nativeLlamaRoot;
}
console.log(`[niblit-build] Native llama.cpp build root: ${cloudBuildEnv.NIBLIT_LLAMA_CPP_ROOT || "not found; optional sidecar omitted"}`);
run(cloudPyinstallerCmd, { cwd: cloudRoot, env: cloudBuildEnv });

const cloudExe = path.join(stagedCloudDir, process.platform === "win32" ? "niblit-cloud.exe" : "niblit-cloud");
if (!fs.existsSync(cloudExe)) {
  console.error(`[niblit-build] ❌ Expected cloud-server bundle not found at: ${cloudExe}`);
  process.exit(1);
}
console.log(`[niblit-build] ✅ Cloud-server bundle: ${stagedCloudDir}`);

// ── Step 5: Stage niblit-lean-algos ──────────────────────────────────────────
// Mirrors how niblit-cloud-server is staged in Step 4.  Installs Python deps
// then copies niblit_bridge/, algorithms/, and lean.json into dist/_staged/lean-algos/
// so that niblit.spec can include them as data files (lean-algos/*).

console.log("\n[niblit-build] Step 5 — Staging niblit-lean-algos…");

const leanRootFinal = findLeanAlgosRoot(); // already validated in Step 0
const stagedLeanDir = path.join(stagedDir, "lean-algos");
fs.mkdirSync(stagedLeanDir, { recursive: true });
const leanPython = repositoryPython(leanRootFinal, "NIBLIT_LEAN_PYTHON");

// Install the Lean runtime dependencies and build its repository-owned spec.
const leanReqsFile = path.join(leanRootFinal, "requirements.txt");
if (fs.existsSync(leanReqsFile) && process.env.NIBLIT_BUILD_NO_INSTALL !== '1') {
  run([leanPython, "-m", "pip", "install", "-r", leanReqsFile].map(quoteArg).join(" "), { cwd: leanRootFinal });
}
if (!hasPythonModule(leanPython, "PyInstaller")) {
  run([leanPython, "-m", "pip", "install", "pyinstaller>=6.0"].map(quoteArg).join(" "), { cwd: leanRootFinal });
}
const leanSpec = path.join(leanRootFinal, "niblit-lean-algos.spec");
if (!fs.existsSync(leanSpec)) {
  console.error("[niblit-build] Lean-algos spec not found: " + leanSpec);
  process.exit(1);
}
const leanPyinstallerCmd = [
  leanPython, "-m", "PyInstaller", "--noconfirm",
  "--distpath", stagedDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_lean"),
  leanSpec,
].map(quoteArg).join(" ");
run(leanPyinstallerCmd, { cwd: leanRootFinal });

const leanExe = path.join(stagedLeanDir, process.platform === "win32" ? "niblit-lean-algos.exe" : "niblit-lean-algos");
if (!fs.existsSync(leanExe)) {
  console.error("[niblit-build] Expected Lean runtime executable not found: " + leanExe);
  process.exit(1);
}
console.log(`[niblit-build] ✅ niblit-lean-algos staged: ${stagedLeanDir}`);

// Build the evidence-only Lean analysis API as its own supervised sidecar.
// It is distinct from the Lean paper/trading runtime and has no broker path.
console.log("\n[niblit-build] Step 5b — Bundling Lean analysis API…");
const leanAnalysisSpec = path.join(leanRootFinal, "niblit-lean-analysis.spec");
if (!fs.existsSync(leanAnalysisSpec)) {
  throw new Error("Lean analysis spec not found: " + leanAnalysisSpec);
}
const leanAnalysisPyinstallerCmd = [
  leanPython, "-m", "PyInstaller", "--noconfirm",
  "--distpath", stagedDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_lean_analysis"),
  leanAnalysisSpec,
].map(quoteArg).join(" ");
run(leanAnalysisPyinstallerCmd, { cwd: leanRootFinal });
const stagedLeanAnalysisDir = path.join(stagedDir, "lean-analysis");
const leanAnalysisExe = path.join(stagedLeanAnalysisDir,
  process.platform === "win32" ? "niblit-lean-analysis.exe" : "niblit-lean-analysis");
if (!fs.existsSync(leanAnalysisExe)) {
  throw new Error("Packaged Lean analysis executable missing: " + leanAnalysisExe);
}
console.log(`[niblit-build] ✅ Lean analysis sidecar: ${leanAnalysisExe}`);

// The strategy worker owns the Freqtrade dependencies and recorded data.
const freqtradeRoot = path.resolve(process.env.NIBLIT_FREQTRADE_ROOT || path.join(repoRoot, "..", "freqtrade"));
if (!fs.existsSync(path.join(freqtradeRoot, "freqtrade", "strategy", "interface.py"))) {
  throw new Error("The local Freqtrade checkout is required; set NIBLIT_FREQTRADE_ROOT to its directory.");
}
const freqtradePython = repositoryPython(freqtradeRoot, "NIBLIT_FREQTRADE_PYTHON");
if (!["freqtrade", "PyInstaller", "scipy", "pyarrow", "talib", "pandas_ta"].every(name => hasPythonModule(freqtradePython, name))) {
  run([freqtradePython, "-m", "pip", "install", "-e", freqtradeRoot, "scipy", "pyinstaller>=6.0"]
    .map(quoteArg).join(" "), { cwd: freqtradeRoot });
}
run([freqtradePython, "-m", "PyInstaller", "--noconfirm", "--distpath", stagedDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_freqtrade"),
  path.join(leanRootFinal, "freqtrade_worker.spec")].map(quoteArg).join(" "), { cwd: leanRootFinal });

// ── Step 6: Stage the Tauri UI executable ────────────────────────────────────

console.log("\n[niblit-build] Step 6 — Staging Tauri UI executable…");

const tauriExeSrc = findTauriExe(uiRoot);
if (!tauriExeSrc) {
  console.error("[niblit-build] ❌ Expected Tauri executable not found: " + tauriExecutable(uiRoot));
  console.error("[niblit-build]    Ensure the niblit-ui tauri:build step completed successfully.");
  process.exit(1);
}

const tauriExeDest = path.join(stagedDir, "niblit-ui.exe");
fs.copyFileSync(tauriExeSrc, tauriExeDest);
console.log(`[niblit-build] ✅ Staged Tauri exe: ${tauriExeDest}`);

// ── Step 6b: Build the inbound MCP transport sidecar ─────────────────────────
// The gateway is a separate transport process, but every tool call still
// forwards through the packaged Core's governed /v1/external facade.
console.log("\n[niblit-build] Step 6b — Bundling Niblit MCP gateway…");
const mcpSpec = path.join(repoRoot, "niblit-mcp-gateway.spec");
if (!fs.existsSync(mcpSpec)) throw new Error("Niblit MCP gateway spec missing: " + mcpSpec);
const mcpPyinstallerCmd = [
  pythonBin, "-m", "PyInstaller", "--noconfirm",
  "--distpath", stagedDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_mcp"),
  mcpSpec,
].map(quoteArg).join(" ");
run(mcpPyinstallerCmd, { cwd: repoRoot });
const mcpGatewayExe = path.join(stagedDir, "niblit-mcp-gateway",
  process.platform === "win32" ? "niblit-mcp-gateway.exe" : "niblit-mcp-gateway");
if (!fs.existsSync(mcpGatewayExe)) throw new Error("Packaged MCP gateway executable missing: " + mcpGatewayExe);
console.log(`[niblit-build] ✅ MCP gateway sidecar: ${mcpGatewayExe}`);

// ── Step 7: Bundle niblit core via PyInstaller ────────────────────────────────

console.log("\n[niblit-build] Step 7 — Bundling Niblit core via PyInstaller (niblit.spec)…");

const specFile = path.join(repoRoot, "niblit.spec");
if (!fs.existsSync(specFile)) {
  console.error(`[niblit-build] ❌ niblit.spec not found at: ${specFile}`);
  process.exit(1);
}

const corePyinstallerCmd = [
  pythonBin,
  "-m", "PyInstaller",
  "--noconfirm",
  "--distpath", distDir,
  "--workpath", path.join(buildWorkDir, "_pyinstaller_core"),
  specFile,
].map(quoteArg).join(" ");

run(corePyinstallerCmd, { cwd: repoRoot });

const finalExe = path.join(
  distDir, "niblit",
  process.platform === "win32" ? "niblit.exe" : "niblit"
);
if (!fs.existsSync(finalExe)) {
  console.error(`[niblit-build] ❌ Expected final executable not found at: ${finalExe}`);
  process.exit(1);
}

for (const relative of [
  "niblit-ui.exe",
  "niblit_core.py",
  "niblit_learning.py",
  path.join("cloud", process.platform === "win32" ? "niblit-cloud.exe" : "niblit-cloud"),
  path.join("cloud", "_internal", "llama-runtime", process.platform === "win32" ? "llama-server.exe" : "llama-server"),
  path.join("lean-algos", process.platform === "win32" ? "niblit-lean-algos.exe" : "niblit-lean-algos"),
  path.join("lean-analysis", process.platform === "win32" ? "niblit-lean-analysis.exe" : "niblit-lean-analysis"),
  path.join("freqtrade", process.platform === "win32" ? "niblit-freqtrade-worker.exe" : "niblit-freqtrade-worker"),
  path.join("mcp-gateway", process.platform === "win32" ? "niblit-mcp-gateway.exe" : "niblit-mcp-gateway"),
  path.join("config", "external_principals.json"),
  path.join("config", "external_exposure.json"),
  path.join("config", "repositories.json"),
]) {
  const required = path.join(path.dirname(finalExe), relative);
  if (!fs.existsSync(required)) {
    console.error(`[niblit-build] Required packaged component missing: ${required}`);
    process.exit(1);
  }
}

const finalBundleDir = path.dirname(finalExe);
// Ship the native Core-managed subclass and its existing six-rule dependencies
// as source assets; this never changes a private profile or starts Freqtrade.
const nativeStrategyDir=path.join(finalBundleDir,"integrations","freqtrade");
const nativeLabDir=path.join(nativeStrategyDir,"niblit_lab");
fs.mkdirSync(nativeLabDir,{recursive:true});
fs.writeFileSync(path.join(nativeLabDir,"__init__.py"),"");
for (const name of ["NiblitLabManager.py","NiblitCoreManaged.py"]) {
  fs.copyFileSync(path.join(repoRoot,"deploy","freqtrade-lab",name),path.join(nativeStrategyDir,name));
}
fs.copyFileSync(path.join(repoRoot,"modules","demo_strategy.py"),path.join(nativeLabDir,"demo_strategy.py"));
fs.copyFileSync(path.join(repoRoot,"modules","freqtrade_core_claim.py"),path.join(nativeLabDir,"core_claim.py"));
for (const name of ["strategy_manager.py","position_exit_policy.py"]) {
  const content=fs.readFileSync(path.join(repoRoot,"modules",name),"utf8").replace("from modules.demo_strategy import","from .demo_strategy import");
  fs.writeFileSync(path.join(nativeLabDir,name),content);
}
fs.copyFileSync(path.join(repoRoot,"modules","freqtrade_chart_adapter.py"),path.join(nativeStrategyDir,"niblit_chart_plot.py"));

// Do not ship manual/live-trading launchers in the paper-only R27 test candidate.
for (const launcher of ["Start-Niblit-R27-Testing.ps1", "Start-Niblit-R27-Testing.cmd", "Stop-Niblit-R27-Testing.ps1", "New-Niblit-R27-TestToken.ps1"]) {
  const source = path.join(repoRoot, "scripts", launcher);
  if (!fs.existsSync(source)) throw new Error("Required R27 test launcher source missing: " + source);
  fs.copyFileSync(source, path.join(finalBundleDir, launcher));
}
for (const launcher of ["Start-Niblit-R27-Testing.ps1", "Start-Niblit-R27-Testing.cmd", "Stop-Niblit-R27-Testing.ps1", "New-Niblit-R27-TestToken.ps1"]) {
  const packaged = path.join(finalBundleDir, launcher);
  if (!fs.existsSync(packaged)) throw new Error("Required R27 test launcher was not packaged: " + packaged);
}
// Deliberately omit legacy/manual trading launchers from this paper-only test candidate.
fs.copyFileSync(path.join(repoRoot, "docs", "FREQTRADE_DESKTOP_PROFILES.md"), path.join(finalBundleDir, "FREQTRADE_DESKTOP_PROFILES.md"));
fs.copyFileSync(path.join(repoRoot, "docs", "NIBLIT_TESTING_GUIDE.md"), path.join(finalBundleDir, "NIBLIT_TESTING_GUIDE.md"));
for (const doc of ["R27_PACKAGED_TESTING.md", "R27_FINAL_REPORT.md", "R27_RUNTIME_OPERATIONS.md",
  "R27_TEST_AND_ACCEPTANCE_MATRIX.md", "R27_EXTERNAL_INTEGRATION_ARCHITECTURE.md",
  "R27_EXTERNAL_INTEGRATION_SECURITY_MODEL.md", "R27_MCP_API_CONTRACT.md",
  "R27_REST_OPENAPI_CONTRACT.md", "R27_FREEBUFF_INTEGRATION_GUIDE.md",
  "R27_CHATGPT_CONNECTION_GUIDE.md", "R27_PACKAGE_REPORT_20261129.md"]) {
  const source = path.join(repoRoot, "docs", doc);
  if (fs.existsSync(source)) fs.copyFileSync(source, path.join(finalBundleDir, doc));
}
fs.writeFileSync(path.join(finalBundleDir, "Start-Niblit-Testing.cmd"),
  '@echo off\r\ncall "%~dp0Start-Niblit-R27-Testing.cmd" %*\r\n');
// Memory Laboratory remains disabled in this candidate; no enable/start shortcut is packaged.
// Execute the frozen archive's offline gate; never boot services during packaging.
const preflight = spawnSync(finalExe, ["--release-preflight"], {
  cwd: finalBundleDir, encoding: "utf8", windowsHide: true, timeout: 60000,
});
if (preflight.status !== 0) {
  console.error("[niblit-build] Frozen release preflight failed:", preflight.stderr || preflight.stdout || preflight.error);
  process.exit(1);
}
let preflightReport;
try { preflightReport = JSON.parse(preflight.stdout); }
catch (error) { console.error("[niblit-build] Invalid preflight report:", error.message); process.exit(1); }
if (preflightReport.bundle_files_ready !== true || preflightReport.services_started !== false) {
  console.error("[niblit-build] Offline acceptance contract failed"); process.exit(1);
}
fs.writeFileSync(path.join(finalBundleDir, "release-preflight.json"), JSON.stringify(preflightReport, null, 2));
// Bind the validated operator environment to each fresh release; never ship an
// apparently working executable that silently loses its Freqtrade/Exness paths.
const operatorManifest = process.env.NIBLIT_BUILD_INSTALLATION_MANIFEST || process.env.NIBLIT_INSTALLATION_MANIFEST;
if (!operatorManifest && process.env.NIBLIT_ALLOW_UNBOUND_RELEASE !== '1') {
  throw new Error('Production release requires NIBLIT_BUILD_INSTALLATION_MANIFEST (absolute operator installation manifest).');
}
if (operatorManifest) {
  const { bindRelease } = require('./bind-release-runtime');
  const bound = bindRelease(finalBundleDir, path.resolve(operatorManifest));
  console.log('[niblit-build] Verified release runtime binding:', bound.anchorPath);
}

// Record exact source provenance and hashes for the executable deliverables.
// Dirty worktrees are expected here: the report fingerprints their status
// rather than pretending that uncommitted source equals the last Git commit.
function gitSnapshot(repositoryPath) {
  if (!repositoryPath || !fs.existsSync(repositoryPath)) return null;
  const git = (args) => {
    const result = spawnSync("git", ["-C", repositoryPath, ...args], { encoding: "utf8", windowsHide: true });
    return result.status === 0 ? (result.stdout || "").trim() : null;
  };
  const status = git(["status", "--porcelain=v1", "--untracked-files=all"]) || "";
  return {
    path: repositoryPath,
    branch: git(["branch", "--show-current"]),
    head: git(["rev-parse", "HEAD"]),
    dirty: status.length > 0,
    dirty_entries: status ? status.split(/\r?\n/).filter(Boolean).length : 0,
    dirty_status_sha256: crypto.createHash("sha256").update(status, "utf8").digest("hex"),
  };
}
function sha256File(filePath) {
  const hash = crypto.createHash("sha256");
  const fd = fs.openSync(filePath, "r");
  const buffer = Buffer.alloc(4 * 1024 * 1024);
  try {
    let count;
    while ((count = fs.readSync(fd, buffer, 0, buffer.length, null)) > 0) {
      hash.update(buffer.subarray(0, count));
    }
  } finally {
    fs.closeSync(fd);
  }
  return hash.digest("hex");
}
const artifactPaths = [
  "niblit.exe",
  "niblit-ui.exe",
  "cloud/niblit-cloud.exe",
  "cloud/_internal/llama-runtime/llama-server.exe",
  // llama-server is unusable without its sidecar DLLs, so fingerprint them too.
  "cloud/_internal/llama-runtime/ggml.dll",
  "cloud/_internal/llama-runtime/ggml-base.dll",
  "cloud/_internal/llama-runtime/ggml-cpu.dll",
  "cloud/_internal/llama-runtime/ggml-vulkan.dll",
  "cloud/_internal/llama-runtime/llama.dll",
  "cloud/_internal/llama-runtime/llama-common.dll",
  "cloud/_internal/llama-runtime/mtmd.dll",
  "config/native_llm_architecture.json",
  "lean-algos/niblit-lean-algos.exe",
  "lean-analysis/niblit-lean-analysis.exe",
  "freqtrade/niblit-freqtrade-worker.exe",
  "mcp-gateway/niblit-mcp-gateway.exe",
  "release-preflight.json",
];
const artifactHashes = artifactPaths.map(relative => {
  const absolute = path.join(finalBundleDir, relative);
  if (!fs.existsSync(absolute)) throw new Error("Cannot fingerprint missing release artifact: " + absolute);
  return {
    path: relative.replace(/\\\\/g, "/"),
    size_bytes: fs.statSync(absolute).size,
    sha256: sha256File(absolute),
  };
});
const releaseManifest = {
  schema_version: 1,
  build_id: paths.id,
  created_at: new Date().toISOString(),
  candidate_type: operatorManifest ? "installation-bound" : "unbound-local-test-candidate",
  installation_bound: Boolean(operatorManifest),
  bundle_root: finalBundleDir,
  source_repositories: [
    ["core", repoRoot],
    ["cloud", cloudRoot],
    ["ui", uiRoot],
    ["lean_algorithms", leanRootFinal],
    ["freqtrade", freqtradeRoot],
    ["llama_cpp", nativeLlamaRoot],
  ].map(([name, repositoryPath]) => ({ name, ...gitSnapshot(repositoryPath) })),
  runtime_profile: {
    core_port: 5010,
    cloud_port: 8795,
    lean_analysis_port: 8796,
    trading_api_port: 8111,
    strategy_api_port: 8151,
    mcp_gateway_port: 8895,
    cloud_backend: "llama_server",
    default_model_id: "qwen2.5-coder-3b",
    model_directory: process.env.NIBLIT_GGUF_MODEL_DIR || "D:\\models",
    trading_mode: "observe",
    trading_backend: "paper",
    execution_enabled: false,
    mt5_enabled: false,
    qdrant_read_only: true,
    memory_lab_enabled: false,
  },
  build_tools: {
    python: pythonBin,
    node: process.version,
    llama_cpp_root: nativeLlamaRoot,
  },
  artifacts: artifactHashes,
};
fs.writeFileSync(path.join(finalBundleDir, "release-manifest.json"), JSON.stringify(releaseManifest, null, 2));

console.log("\n[niblit-build] ════════════════════════════════════════");
console.log("[niblit-build]  ✅ Niblit build complete!");
console.log(`[niblit-build]     Executable : ${finalExe}`);
console.log("[niblit-build]     Run Start-Niblit-R27-Testing.cmd for the isolated paper/replay test profile.");
console.log("[niblit-build] ════════════════════════════════════════");
