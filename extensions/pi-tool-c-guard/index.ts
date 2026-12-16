/**
 * Harness-level guard for embedded C (`.c` / `.h`) workflows:
 * - On the first `read` of a `.c`/`.h` file in a session (before the skill is
 *   loaded), appends a lightweight one-line reminder pointing to
 *   `embedded-c-style/SKILL.md`.
 * - Before `edit`/`write` on protected hardware/SDK paths (`hal/`, `bsp/`,
 *   `port/`, `drivers/`, `hal_*`, `.ioc`, plus `.c-guard.json` overrides),
 *   prompts the user in interactive TUI (allow directory / allow file / deny)
 *   or blocks in non-interactive runs BEFORE touching disk.
 * - Before `edit`/`write` on any `.c`/`.h` file, blocks until
 *   `embedded-c-style/SKILL.md` has been loaded in the active context.
 * - After a successful `edit`/`write` on any `.c`/`.h` file, automatically runs
 *   `embedded-c-style/scripts/check_c_guard.py` (preserving pre-edit EOL,
 *   passing `--allow-protected` once explicitly authorized, and loading nearest
 *   `.c-guard.json` rules) and surfaces `[ERROR]` results as tool errors.
 *   For legacy files already tracked in Git `HEAD`, line-scoped issues are
 *   filtered to lines added/modified since `HEAD` (while keeping file-level
 *   checks like EOL intact); new files receive full-file checking.
 * - Files inside system temp directories (`%TEMP%` / `os.tmpdir()`) are skipped
 *   so offline verification harnesses and hardware stubs are never blocked.
 *
 * Resolves the bundled `skills/embedded-c-style` directory relative to this
 * package (or `PI_C_GUARD_SKILL_DIR` when explicitly overridden).
 */

import { execFile } from "node:child_process";
import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

export const EMBEDDED_C_SKILL_NAME = "embedded-c-style";
const EXTENSION_DIR = dirname(fileURLToPath(import.meta.url));
export const BUNDLED_SKILL_DIR = resolve(
  EXTENSION_DIR,
  "..",
  "..",
  "skills",
  EMBEDDED_C_SKILL_NAME,
);
export const GUARD_TIMEOUT_MS = 15_000;
const MAX_EOL_SNIFF_BYTES = 5 * 1024 * 1024;

export const DEFAULT_PROTECTED_DIRS = [
  "hal",
  "bsp",
  "port",
  "drivers",
  "middlewares",
  "cmsis",
  "third_party",
] as const;
export const DEFAULT_PROTECTED_PREFIXES = ["hal_", "bsp_", "port_"] as const;
export const DEFAULT_PROTECTED_SUFFIXES = [".ioc"] as const;

export interface GuardPathRules {
  protectedDirs: Set<string>;
  protectedPrefixes: string[];
  protectedSuffixes: string[];
  allowedProtectedPaths: string[];
}

export interface ProtectedPathCheck {
  isProtected: boolean;
  isProtectedLayer: boolean;
  allowedByConfig: boolean;
  displayPath: string;
  displayDir: string;
}

export interface SkillPaths {
  skillDir: string;
  skillFile: string;
  guardScript: string | null;
}

export interface PythonRunner {
  cmd: string;
  prefixArgs: string[];
}

export interface GuardRunResult {
  status: "ok" | "warn" | "error" | "skipped";
  output: string;
  exitCode: number | null;
}

interface PendingWrite {
  absPath: string;
  expectEol: "lf" | "crlf" | null;
  cwd?: string;
  allowProtected: boolean;
  extraRulesPath: string | null;
}

export function isCSourceFile(filePath: string): boolean {
  return /\.[ch]$/i.test(filePath.trim());
}

export function resolveToolPath(rawPath: string, cwd?: string): string {
  let cleaned = rawPath.trim();
  if (cleaned.startsWith("@")) {
    cleaned = cleaned.slice(1);
  }
  if (cleaned === "~") {
    cleaned = homedir();
  } else if (cleaned.startsWith("~/") || cleaned.startsWith("~\\")) {
    cleaned = join(homedir(), cleaned.slice(2));
  }
  return resolve(cwd || process.cwd(), cleaned);
}

function resolveRealPathOrPrefix(filePath: string): string {
  const abs = resolve(filePath);
  try {
    return realpathSync(abs);
  } catch {
    // Target may not exist yet; resolve nearest existing ancestor to handle
    // symlinks and Windows 8.3 short paths (e.g. VEMMTE~1) consistently.
    const suffixParts: string[] = [];
    let cur = abs;
    while (true) {
      const parent = dirname(cur);
      if (parent === cur) break;
      suffixParts.unshift(cur.slice(parent.length).replace(/^[\\/]+/, ""));
      cur = parent;
      if (existsSync(cur)) {
        try {
          return join(realpathSync(cur), ...suffixParts);
        } catch {
          return abs;
        }
      }
    }
    return abs;
  }
}

export function normalizePathForCompare(filePath: string): string {
  const resolved = resolveRealPathOrPrefix(filePath);
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function stripTrailingSep(p: string): string {
  if (p.length <= 1) return p;
  if (process.platform === "win32" && /^[a-z]:[\\/]$/i.test(p)) return p;
  return p.replace(/[\\/]+$/, "");
}

export function isTempPath(
  absPath: string,
  env: Record<string, string | undefined> = process.env,
  extraRoots: readonly string[] = [],
): boolean {
  const rawRoots = [
    tmpdir(),
    env.TEMP,
    env.TMP,
    env.TMPDIR,
    ...extraRoots,
  ].filter((p): p is string => typeof p === "string" && p.trim().length > 0);

  if (rawRoots.length === 0) return false;

  const targetCandidates = new Set<string>([
    stripTrailingSep(
      process.platform === "win32" ? resolve(absPath).toLowerCase() : resolve(absPath),
    ),
    stripTrailingSep(normalizePathForCompare(absPath)),
  ]);

  for (const root of rawRoots) {
    const rootCandidates = [
      stripTrailingSep(
        process.platform === "win32" ? resolve(root).toLowerCase() : resolve(root),
      ),
      stripTrailingSep(normalizePathForCompare(root)),
    ];
    for (const normRoot of rootCandidates) {
      if (!normRoot) continue;
      const prefix = normRoot.endsWith(sep) ? normRoot : `${normRoot}${sep}`;
      for (const normTarget of targetCandidates) {
        if (normTarget === normRoot || normTarget.startsWith(prefix)) {
          return true;
        }
      }
    }
  }
  return false;
}

export function resolveSkillPaths(
  env: Record<string, string | undefined> = process.env,
  bundledSkillDir = BUNDLED_SKILL_DIR,
): SkillPaths | null {
  const overrideDir = env.PI_C_GUARD_SKILL_DIR?.trim();
  const skillDir = overrideDir ? resolve(overrideDir) : resolve(bundledSkillDir);
  const skillFile = join(skillDir, "SKILL.md");
  if (!existsSync(skillFile)) {
    return null;
  }
  const scriptCandidate = join(skillDir, "scripts", "check_c_guard.py");
  return {
    skillDir,
    skillFile,
    guardScript: existsSync(scriptCandidate) ? scriptCandidate : null,
  };
}

export function isMatchingSkillFile(
  rawPath: string,
  skillFile: string,
  cwd?: string,
): boolean {
  const candidateAbs = resolveToolPath(rawPath, cwd);
  const targetAbs = resolve(skillFile);
  if (process.platform === "win32") {
    if (candidateAbs.toLowerCase() === targetAbs.toLowerCase()) return true;
  } else if (candidateAbs === targetAbs) {
    return true;
  }
  return normalizePathForCompare(candidateAbs) === normalizePathForCompare(targetAbs);
}

export function detectFileEol(absPath: string): "lf" | "crlf" | null {
  try {
    const stat = statSync(absPath);
    if (!stat.isFile() || stat.size === 0 || stat.size > MAX_EOL_SNIFF_BYTES) {
      return null;
    }
    const buf = readFileSync(absPath);
    let crlfCount = 0;
    let lfOnlyCount = 0;
    for (let i = 0; i < buf.length; i++) {
      if (buf[i] === 0x0a) {
        if (i > 0 && buf[i - 1] === 0x0d) {
          crlfCount++;
        } else {
          lfOnlyCount++;
        }
      }
    }
    if (crlfCount > 0 && lfOnlyCount === 0) return "crlf";
    if (lfOnlyCount > 0 && crlfCount === 0) return "lf";
    return null;
  } catch {
    return null;
  }
}

export function findNearestGuardConfig(absPath: string): string | null {
  let dir = dirname(resolve(absPath));
  for (let depth = 0; depth < 16; depth++) {
    const candidate = join(dir, ".c-guard.json");
    if (existsSync(candidate)) {
      return candidate;
    }
    if (existsSync(join(dir, ".git"))) {
      return null;
    }
    const parent = dirname(dir);
    if (parent === dir) {
      return null;
    }
    dir = parent;
  }
  return null;
}

export function normalizeRelRulePath(raw: string): string {
  let norm = raw.trim().replace(/\\/g, "/");
  while (norm.startsWith("./")) {
    norm = norm.slice(2);
  }
  return norm.replace(/^\/+|\/+$/g, "").toLowerCase();
}

export function loadGuardPathRules(extraRulesPath?: string | null): GuardPathRules {
  const rules: GuardPathRules = {
    protectedDirs: new Set<string>(DEFAULT_PROTECTED_DIRS),
    protectedPrefixes: [...DEFAULT_PROTECTED_PREFIXES],
    protectedSuffixes: [...DEFAULT_PROTECTED_SUFFIXES],
    allowedProtectedPaths: [],
  };

  if (!extraRulesPath || !existsSync(extraRulesPath)) {
    return rules;
  }

  try {
    const raw = readFileSync(extraRulesPath, "utf8").replace(/^\uFEFF/, "");
    const data = JSON.parse(raw) as Record<string, unknown>;
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      return rules;
    }
    if (Array.isArray(data.protected_dirs)) {
      for (const item of data.protected_dirs) {
        const s = String(item).trim().toLowerCase();
        if (s) rules.protectedDirs.add(s);
      }
    }
    if (Array.isArray(data.protected_prefixes)) {
      const merged = new Set(rules.protectedPrefixes);
      for (const item of data.protected_prefixes) {
        const s = String(item).trim().toLowerCase();
        if (s) merged.add(s);
      }
      rules.protectedPrefixes = [...merged];
    }
    if (Array.isArray(data.protected_suffixes)) {
      const merged = new Set(rules.protectedSuffixes);
      for (const item of data.protected_suffixes) {
        const s = String(item).trim().toLowerCase();
        if (s) merged.add(s);
      }
      rules.protectedSuffixes = [...merged];
    }
    if (Array.isArray(data.allowed_protected_paths)) {
      const seen = new Set<string>();
      for (const item of data.allowed_protected_paths) {
        const norm = normalizeRelRulePath(String(item));
        if (norm && !seen.has(norm)) {
          seen.add(norm);
          rules.allowedProtectedPaths.push(norm);
        }
      }
    }
  } catch {
    // Keep built-in defaults if project .c-guard.json is temporarily malformed.
  }

  return rules;
}

export function findProjectRoot(absPath: string, fallbackCwd?: string): string | null {
  const abs = resolve(absPath);
  let dir = dirname(abs);
  for (let depth = 0; depth < 16; depth++) {
    if (existsSync(join(dir, ".git")) || existsSync(join(dir, ".c-guard.json"))) {
      return dir;
    }
    const parent = dirname(dir);
    if (parent === dir) {
      break;
    }
    dir = parent;
  }

  if (fallbackCwd) {
    const normRoot = stripTrailingSep(normalizePathForCompare(fallbackCwd));
    const normTarget = stripTrailingSep(normalizePathForCompare(abs));
    const prefix = normRoot.endsWith(sep) ? normRoot : `${normRoot}${sep}`;
    if (normTarget === normRoot || normTarget.startsWith(prefix)) {
      return resolve(fallbackCwd);
    }
  }

  return null;
}

export function checkProtectedPath(
  absPath: string,
  rules: GuardPathRules,
  fallbackCwd?: string,
): ProtectedPathCheck {
  const abs = resolve(absPath);
  const projectRoot = findProjectRoot(abs, fallbackCwd);

  let relDisplay = abs.replace(/\\/g, "/");
  if (projectRoot) {
    const realTarget = resolveRealPathOrPrefix(abs);
    const realRoot = resolveRealPathOrPrefix(projectRoot);
    const rel = relative(realRoot, realTarget).replace(/\\/g, "/");
    if (rel && !rel.startsWith("..") && !rel.includes(":")) {
      relDisplay = rel;
    }
  }

  const normalizedRel = normalizeRelRulePath(relDisplay);
  const parts = normalizedRel.split("/").filter(Boolean);
  const dirParts = parts.slice(0, -1);
  const fileName = basename(abs).toLowerCase();
  const suffix = extname(abs).toLowerCase();

  const isProtectedLayer =
    dirParts.some((part) => rules.protectedDirs.has(part)) ||
    rules.protectedPrefixes.some((prefix) => fileName.startsWith(prefix)) ||
    rules.protectedSuffixes.includes(suffix);

  const allowedByConfig =
    normalizedRel.length > 0 &&
    rules.allowedProtectedPaths.some(
      (allowed) => normalizedRel === allowed || normalizedRel.startsWith(`${allowed}/`),
    );

  const displayDirRaw = relDisplay.includes("/")
    ? relDisplay.slice(0, relDisplay.lastIndexOf("/") + 1)
    : ".";
  const displayDir = displayDirRaw === "/" ? "." : displayDirRaw;

  return {
    isProtected: isProtectedLayer && !allowedByConfig,
    isProtectedLayer,
    allowedByConfig,
    displayPath: relDisplay,
    displayDir,
  };
}

export function hasSkillBlockInText(text: string): boolean {
  return text.includes(`<skill name="${EMBEDDED_C_SKILL_NAME}"`);
}

function extractMessageText(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .map((part) => {
      if (part && typeof part === "object" && (part as { type?: unknown }).type === "text") {
        const text = (part as { text?: unknown }).text;
        return typeof text === "string" ? text : "";
      }
      return "";
    })
    .join("\n");
}

/**
 * Scan the active branch after the most recent compaction entry to determine
 * whether `embedded-c-style` is already present in the live conversation context.
 */
export function hasSkillLoadedInBranch(
  entries: readonly Record<string, unknown>[],
  skillFile: string,
  cwd?: string,
): boolean {
  let startIndex = 0;
  for (let i = entries.length - 1; i >= 0; i--) {
    if (entries[i]?.type === "compaction") {
      startIndex = i + 1;
      break;
    }
  }

  const erroredToolCallIds = new Set<string>();
  const readPathsByCallId = new Map<string, string>();

  for (let i = startIndex; i < entries.length; i++) {
    const entry = entries[i];
    if (entry?.type !== "message") continue;
    const msg = entry.message as Record<string, unknown> | undefined;
    if (!msg) continue;

    if (msg.role === "user") {
      if (hasSkillBlockInText(extractMessageText(msg.content))) {
        return true;
      }
    } else if (msg.role === "assistant" && Array.isArray(msg.content)) {
      for (const block of msg.content) {
        if (!block || typeof block !== "object") continue;
        const b = block as Record<string, unknown>;
        if (b.type === "toolCall" && b.name === "read" && typeof b.id === "string") {
          const args = b.arguments as Record<string, unknown> | undefined;
          if (typeof args?.path === "string") {
            readPathsByCallId.set(b.id, args.path);
          }
        }
      }
    } else if (msg.role === "toolResult" && typeof msg.toolCallId === "string") {
      if (msg.isError === true) {
        erroredToolCallIds.add(msg.toolCallId);
      }
    }
  }

  for (const [callId, readPath] of readPathsByCallId) {
    if (erroredToolCallIds.has(callId)) continue;
    if (isMatchingSkillFile(readPath, skillFile, cwd)) {
      return true;
    }
  }

  return false;
}

function execAsync(
  cmd: string,
  args: string[],
  options: { timeout: number; cwd?: string },
): Promise<{ stdout: string; stderr: string; exitCode: number | null; spawnError?: NodeJS.ErrnoException }> {
  return new Promise((resolvePromise) => {
    execFile(
      cmd,
      args,
      {
        timeout: options.timeout,
        cwd: options.cwd,
        windowsHide: true,
        maxBuffer: 1024 * 1024,
        env: { ...process.env, PYTHONUTF8: "1" },
      },
      (error, stdout, stderr) => {
        if (!error) {
          resolvePromise({ stdout: String(stdout ?? ""), stderr: String(stderr ?? ""), exitCode: 0 });
          return;
        }
        const err = error as NodeJS.ErrnoException & { code?: string | number };
        if (typeof err.code === "number") {
          resolvePromise({ stdout: String(stdout ?? ""), stderr: String(stderr ?? ""), exitCode: err.code });
          return;
        }
        resolvePromise({
          stdout: String(stdout ?? ""),
          stderr: String(stderr ?? ""),
          exitCode: null,
          spawnError: err,
        });
      },
    );
  });
}

let cachedPythonRunner: PythonRunner | null | undefined;

export function resetPythonRunnerCache(): void {
  cachedPythonRunner = undefined;
}

export async function resolvePythonRunner(): Promise<PythonRunner | null> {
  if (cachedPythonRunner !== undefined) {
    return cachedPythonRunner;
  }
  const candidates: PythonRunner[] =
    process.platform === "win32"
      ? [
          { cmd: "python", prefixArgs: [] },
          { cmd: "py", prefixArgs: ["-3"] },
          { cmd: "python3", prefixArgs: [] },
        ]
      : [
          { cmd: "python3", prefixArgs: [] },
          { cmd: "python", prefixArgs: [] },
        ];

  for (const candidate of candidates) {
    const res = await execAsync(candidate.cmd, [...candidate.prefixArgs, "--version"], {
      timeout: 5_000,
    });
    const combined = `${res.stdout}\n${res.stderr}`;
    if (res.exitCode === 0 && /Python\s+3\./i.test(combined)) {
      cachedPythonRunner = candidate;
      return candidate;
    }
  }

  cachedPythonRunner = null;
  return null;
}

const GUARD_ISSUE_RE = /^\[(ERROR|WARN)\]\s+([A-Z0-9_]+)\s+\|\s+(.+?)\s+\|\s+(.*)$/;
const GUARD_SUMMARY_RE = /^巡检完成：/;

export function parseUnifiedDiffChangedLines(diffText: string): Set<number> {
  const changed = new Set<number>();
  const hunkRe = /^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@/gm;
  let match: RegExpExecArray | null;
  while ((match = hunkRe.exec(diffText)) !== null) {
    const start = Number.parseInt(match[1], 10);
    const count = match[2] === undefined ? 1 : Number.parseInt(match[2], 10);
    if (!Number.isFinite(start) || !Number.isFinite(count) || count <= 0) {
      continue;
    }
    for (let line = start; line < start + count; line++) {
      changed.add(line);
    }
  }
  return changed;
}

/**
 * For a file already tracked in HEAD, return the set of 1-based line numbers
 * added or modified relative to HEAD. Returns `null` for untracked / newly
 * created files or files outside a git repository (meaning full-file check).
 */
export async function getGitChangedLinesSinceHead(
  targetAbsPath: string,
): Promise<Set<number> | null> {
  const abs = resolve(targetAbsPath);
  const dir = dirname(abs);
  if (!existsSync(dir)) return null;

  const topRes = await execAsync("git", ["-C", dir, "rev-parse", "--show-toplevel"], {
    timeout: 5_000,
  });
  if (topRes.exitCode !== 0 || !topRes.stdout.trim()) {
    return null;
  }

  const repoRoot = topRes.stdout.trim();
  const normRoot = normalizePathForCompare(repoRoot);
  const normTarget = normalizePathForCompare(abs);
  const rootPrefix = stripTrailingSep(normRoot).endsWith(sep)
    ? stripTrailingSep(normRoot)
    : `${stripTrailingSep(normRoot)}${sep}`;
  if (!normTarget.startsWith(rootPrefix)) {
    return null;
  }

  let realTarget = abs;
  let realRoot = resolve(repoRoot);
  try {
    realTarget = realpathSync(abs);
    realRoot = realpathSync(repoRoot);
  } catch {
    // Keep logical paths if realpath is unavailable.
  }
  const relPath = relative(realRoot, realTarget).replace(/\\/g, "/");
  if (!relPath || relPath.startsWith("..")) {
    return null;
  }

  // Only treat files that already exist in HEAD as legacy files; newly created
  // files (even if staged) keep full-file checking.
  const headCheck = await execAsync(
    "git",
    ["-C", realRoot, "ls-tree", "--name-only", "HEAD", "--", relPath],
    { timeout: 5_000 },
  );
  if (headCheck.exitCode !== 0 || !headCheck.stdout.trim()) {
    return null;
  }

  const diffRes = await execAsync(
    "git",
    ["-C", realRoot, "diff", "-U0", "HEAD", "--", relPath],
    { timeout: 5_000 },
  );
  if (diffRes.exitCode !== 0) {
    return null;
  }

  return parseUnifiedDiffChangedLines(diffRes.stdout);
}

/**
 * Filter line-scoped guard issues to lines touched since HEAD on legacy files,
 * while always preserving file-level issues (line === 0, e.g. PROTECTED_PATH /
 * EOL_MISMATCH). When `changedLines` is `null` (new file or non-git), keeps
 * the full-file result unchanged.
 */
export function filterGuardResultByChangedLines(
  result: GuardRunResult,
  changedLines: ReadonlySet<number> | null,
): GuardRunResult {
  if (changedLines === null) return result;
  if (result.status !== "error" && result.status !== "warn") return result;

  const rawLines = result.output.split(/\r?\n/);
  const keptLines: string[] = [];
  let parsedIssueCount = 0;
  let keptErrors = 0;
  let keptWarns = 0;
  let ignoredLegacyCount = 0;

  for (const rawLine of rawLines) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    if (GUARD_SUMMARY_RE.test(trimmed)) continue;

    const match = GUARD_ISSUE_RE.exec(trimmed);
    if (!match) {
      keptLines.push(rawLine);
      continue;
    }

    parsedIssueCount++;
    const severity = match[1];
    const loc = match[3];
    const lineMatch = /:(\d+)$/.exec(loc);
    const lineNo = lineMatch ? Number.parseInt(lineMatch[1], 10) : 0;

    if (lineNo > 0 && !changedLines.has(lineNo)) {
      ignoredLegacyCount++;
      continue;
    }

    keptLines.push(trimmed);
    if (severity === "ERROR") keptErrors++;
    else if (severity === "WARN") keptWarns++;
  }

  // If output wasn't structured guard lines (e.g. unexpected traceback), keep verbatim.
  if (parsedIssueCount === 0) {
    return result;
  }

  if (keptErrors === 0 && keptWarns === 0) {
    return { status: "ok", output: "", exitCode: 0 };
  }

  const ignoredSuffix =
    ignoredLegacyCount > 0 ? `（已忽略 ${ignoredLegacyCount} 条老文件未改动行历史问题）` : "";
  const summary = `巡检完成（老文件仅检改动行 + 文件级约束）：ERROR: ${keptErrors} | WARN: ${keptWarns}${ignoredSuffix}`;
  const output = `${keptLines.join("\n")}\n\n${summary}`;

  if (keptErrors > 0) {
    return { status: "error", output, exitCode: 1 };
  }
  return { status: "warn", output, exitCode: 0 };
}

export async function runCGuard(
  scriptPath: string,
  targetAbsPath: string,
  options: {
    expectEol?: "lf" | "crlf" | null;
    extraRulesPath?: string | null;
    allowProtected?: boolean;
    cwd?: string;
    changedLines?: ReadonlySet<number> | null;
  } = {},
): Promise<GuardRunResult> {
  const runner = await resolvePythonRunner();
  if (!runner) {
    return { status: "skipped", output: "", exitCode: null };
  }

  const args = [...runner.prefixArgs, scriptPath];
  if (options.expectEol) {
    args.push("--expect-eol", options.expectEol);
  }
  if (options.allowProtected) {
    args.push("--allow-protected");
  }
  if (options.extraRulesPath) {
    args.push("--extra-rules", options.extraRulesPath);
  }
  args.push(targetAbsPath);

  const res = await execAsync(runner.cmd, args, {
    timeout: GUARD_TIMEOUT_MS,
    cwd: options.cwd,
  });

  if (res.spawnError) {
    return { status: "skipped", output: res.spawnError.message, exitCode: null };
  }

  const output = [res.stdout.trim(), res.stderr.trim()].filter(Boolean).join("\n").trim();

  let rawResult: GuardRunResult;
  if (res.exitCode === 0) {
    if (output.includes("[WARN]")) {
      rawResult = { status: "warn", output, exitCode: 0 };
    } else {
      rawResult = { status: "ok", output, exitCode: 0 };
    }
  } else if (res.exitCode === 1) {
    rawResult = { status: "error", output, exitCode: 1 };
  } else {
    rawResult = { status: "skipped", output, exitCode: res.exitCode };
  }

  if (options.changedLines !== undefined) {
    return filterGuardResultByChangedLines(rawResult, options.changedLines);
  }
  return rawResult;
}

export function formatReadReminder(skillFile: string): string {
  return `[c-guard] 提示：如需编写、重构或审查嵌入式 C 代码，请先用 read 加载规范：${skillFile}`;
}

export function formatBlockReason(skillFile: string): string {
  return `[c-guard] 修改 .c/.h 文件前必须先加载嵌入式 C 规范。请先调用 read 读取：${skillFile}，遵循其中规范后再重试本次修改。`;
}

export function formatProtectedBlockReason(
  displayPath: string,
  rejectedByUser: boolean,
): string {
  if (rejectedByUser) {
    return `[c-guard] 用户拒绝修改受保护底层路径：${displayPath}（分层隔离红线）。请勿直接改写该文件，改为说明方案或在业务层适配。`;
  }
  return `[c-guard] 命中受保护底层路径：${displayPath}（hal/bsp/port/drivers/.ioc），当前非交互模式无法弹窗授权，已阻断写入。如项目长期允许修改该子目录，可在项目根目录 .c-guard.json 的 "allowed_protected_paths" 中显式放行。`;
}

export interface CGuardExtensionOptions {
  resolveSkill?: () => SkillPaths | null;
  runGuard?: typeof runCGuard;
  isTempFile?: (absPath: string) => boolean;
  getChangedLines?: (absPath: string) => Promise<Set<number> | null>;
}

export default function piToolCGuardExtension(
  pi: ExtensionAPI,
  options: CGuardExtensionOptions = {},
) {
  const getSkill = options.resolveSkill ?? (() => resolveSkillPaths());
  const executeGuard = options.runGuard ?? runCGuard;
  const checkTempPath = options.isTempFile ?? ((absPath: string) => isTempPath(absPath));
  const resolveChangedLines = options.getChangedLines ?? getGitChangedLinesSinceHead;

  let skillLoaded = false;
  let readReminderSent = false;
  const pendingWrites = new Map<string, PendingWrite>();
  const approvedProtectedFiles = new Set<string>();
  const approvedProtectedDirs = new Set<string>();
  const approvedProtectedLabels = new Map<string, string>();

  const clearProtectedApprovals = () => {
    approvedProtectedFiles.clear();
    approvedProtectedDirs.clear();
    approvedProtectedLabels.clear();
  };

  const isApprovedProtected = (absPath: string): boolean => {
    const normFile = stripTrailingSep(normalizePathForCompare(absPath));
    if (approvedProtectedFiles.has(normFile)) {
      return true;
    }
    for (const normDir of approvedProtectedDirs) {
      const prefix = normDir.endsWith(sep) ? normDir : `${normDir}${sep}`;
      if (normFile.startsWith(prefix)) {
        return true;
      }
    }
    return false;
  };

  const syncFromBranch = (ctx?: ExtensionContext) => {
    skillLoaded = false;
    readReminderSent = false;
    pendingWrites.clear();

    const skill = getSkill();
    if (!skill) return;

    try {
      const entries = ctx?.sessionManager?.getBranch?.();
      if (Array.isArray(entries)) {
        skillLoaded = hasSkillLoadedInBranch(
          entries as unknown as Record<string, unknown>[],
          skill.skillFile,
          ctx?.cwd,
        );
      }
    } catch {
      // Ignore branch inspection failures; stay safe with default false.
    }
  };

  pi.registerCommand?.("c-guard", {
    description: "查看或重置本次会话的受保护底层路径放行记录（/c-guard [reset]）",
    handler: async (args, ctx) => {
      const sub = (args ?? "").trim().toLowerCase();
      if (sub === "reset" || sub === "clear") {
        clearProtectedApprovals();
        if (ctx.hasUI) {
          ctx.ui.notify("[c-guard] 已清空本次会话的受保护路径临时授权", "info");
        }
        return;
      }
      const labels = [...approvedProtectedLabels.values()];
      const listText = labels.length > 0 ? labels.join(", ") : "无";
      const statusText = `[c-guard] 规范已加载=${skillLoaded ? "是" : "否"} | 本次会话临时放行：${listText}`;
      if (ctx.hasUI) {
        ctx.ui.notify(statusText, "info");
      }
    },
  });

  pi.on("session_start", (_event, ctx) => {
    clearProtectedApprovals();
    syncFromBranch(ctx);
  });

  pi.on("session_tree", (_event, ctx) => {
    syncFromBranch(ctx);
  });

  pi.on("session_compact", () => {
    skillLoaded = false;
    readReminderSent = false;
    pendingWrites.clear();
  });

  pi.on("session_shutdown", () => {
    skillLoaded = false;
    readReminderSent = false;
    pendingWrites.clear();
    clearProtectedApprovals();
  });

  pi.on("before_agent_start", (event) => {
    if (event.messageType === "user" && hasSkillBlockInText(event.prompt)) {
      skillLoaded = true;
    }
  });

  pi.on("tool_call", async (event, ctx) => {
    if (event.toolName !== "edit" && event.toolName !== "write") return;
    const rawPath = typeof event.input?.path === "string" ? event.input.path : "";
    if (!rawPath) return;

    const absPath = resolveToolPath(rawPath, ctx?.cwd);
    if (checkTempPath(absPath)) return;

    const skill = getSkill();
    if (!skill) return;

    const isC = isCSourceFile(rawPath);
    const extraRulesPath = findNearestGuardConfig(absPath);
    const pathRules = loadGuardPathRules(extraRulesPath);
    const prot = checkProtectedPath(absPath, pathRules, ctx?.cwd);

    if (!isC && !prot.isProtected) return;

    if (prot.isProtected && !isApprovedProtected(absPath)) {
      if (!ctx?.hasUI || typeof ctx.ui?.select !== "function") {
        return {
          block: true,
          reason: formatProtectedBlockReason(prot.displayPath, false),
        };
      }

      const allowDirOption =
        prot.displayDir && prot.displayDir !== "."
          ? `允许本次会话修改该目录 (${prot.displayDir})`
          : null;
      const allowFileOption = `仅允许本次会话修改该文件 (${prot.displayPath})`;
      const denyOption = "拒绝修改（保持底层隔离）";
      const choices = allowDirOption
        ? [allowDirOption, allowFileOption, denyOption]
        : [allowFileOption, denyOption];

      const selected = await ctx.ui.select(
        `[c-guard] 即将修改受保护底层路径：${prot.displayPath}`,
        choices,
      );

      if (allowDirOption && selected === allowDirOption) {
        const normDir = stripTrailingSep(normalizePathForCompare(dirname(absPath)));
        approvedProtectedDirs.add(normDir);
        approvedProtectedLabels.set(`dir:${normDir}`, prot.displayDir);
      } else if (selected === allowFileOption) {
        const normFile = stripTrailingSep(normalizePathForCompare(absPath));
        approvedProtectedFiles.add(normFile);
        approvedProtectedLabels.set(`file:${normFile}`, prot.displayPath);
      } else {
        return {
          block: true,
          reason: formatProtectedBlockReason(prot.displayPath, true),
        };
      }
    }

    if (!isC) return;

    if (!skillLoaded) {
      return {
        block: true,
        reason: formatBlockReason(skill.skillFile),
      };
    }

    pendingWrites.set(event.toolCallId, {
      absPath,
      expectEol: detectFileEol(absPath),
      cwd: ctx?.cwd,
      allowProtected: prot.isProtected || prot.allowedByConfig,
      extraRulesPath,
    });
  });

  pi.on("tool_result", async (event, ctx) => {
    if (event.toolName === "read") {
      if (event.isError) return;
      const rawPath = typeof event.input?.path === "string" ? event.input.path : "";
      if (!rawPath) return;

      const skill = getSkill();
      if (!skill) return;

      if (isMatchingSkillFile(rawPath, skill.skillFile, ctx?.cwd)) {
        skillLoaded = true;
        return;
      }

      // Skip appending prose reminders inside nested programmatic tool calls (e.g. codemode).
      if (event.parentToolCallId) return;

      if (!skillLoaded && !readReminderSent && isCSourceFile(rawPath)) {
        const absPath = resolveToolPath(rawPath, ctx?.cwd);
        if (checkTempPath(absPath)) return;
        readReminderSent = true;
        return {
          content: [
            ...event.content,
            {
              type: "text" as const,
              text: `\n${formatReadReminder(skill.skillFile)}`,
            },
          ],
          ...(event.structuredContent !== undefined
            ? { structuredContent: event.structuredContent }
            : {}),
        };
      }
      return;
    }

    if (event.toolName !== "edit" && event.toolName !== "write") return;

    const pending = pendingWrites.get(event.toolCallId);
    if (!pending) return;
    pendingWrites.delete(event.toolCallId);

    if (event.isError) return;

    const skill = getSkill();
    if (!skill?.guardScript) return;

    const extraRulesPath = pending.extraRulesPath ?? findNearestGuardConfig(pending.absPath);
    const changedLines = await resolveChangedLines(pending.absPath);
    const rawGuardResult = await executeGuard(skill.guardScript, pending.absPath, {
      expectEol: pending.expectEol,
      extraRulesPath,
      allowProtected: pending.allowProtected,
      cwd: pending.cwd,
    });
    const guardResult = filterGuardResultByChangedLines(rawGuardResult, changedLines);

    if (guardResult.status === "error") {
      return {
        content: [
          ...event.content,
          {
            type: "text" as const,
            text: `\n[c-guard] 门禁未通过，请修复以下 [ERROR] 后再继续：\n${guardResult.output}`,
          },
        ],
        isError: true,
      };
    }

    if (guardResult.status === "warn" && guardResult.output) {
      return {
        content: [
          ...event.content,
          {
            type: "text" as const,
            text: `\n[c-guard] 巡检警告（不阻断，建议核对）：\n${guardResult.output}`,
          },
        ],
        ...(event.structuredContent !== undefined
          ? { structuredContent: event.structuredContent }
          : {}),
      };
    }
  });
}
