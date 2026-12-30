/**
 * Harness-level full-audit tool and enforcement gate for JLCEDA Pro / EasyEDA Pro projects:
 * - Resolves the bundled `skills/lceda-pcb-audit` skill (or `PI_LCEDA_AUDIT_SKILL_DIR`
 *   when explicitly overridden) and its zero-dependency `scripts/inspect_lceda.py` auditor.
 * - Registers the `lceda_inspect` tool, which deterministically extracts the COMPLETE
 *   schematic (real effective component values, unbound/default flags, full pin-by-pin
 *   netlist from SYMBOL definitions) AND complete PCB geometry (stackup, exact outline,
 *   exhaustive pad/via clearance, board-edge distance, via-in-pad, opposite-side overlaps)
 *   from local `.epro2`/`.eprj3`/`.epcb2`/`.esch2` files or cloud projects via `lceda-pro` CLI
 *   without ever calling `openProject` on the user's open editor window.
 * - Watches `bash` / `powershell` tool calls: touching `lceda-pro` (excluding pure help/doc/
 *   doctor/session-list discovery) or JLCEDA project files arms the turn-level audit gate.
 * - Blocks `read` on JLCEDA preview images (`.webp`/`.png` inside LCEDA preview/temp paths)
 *   until `lceda_inspect` has been executed in the session, preventing thumbnail-only guesswork.
 * - Enforces an `agent_before_settle` gate: if a turn touched JLCEDA CLI/projects without
 *   completing `lceda_inspect`, forces continuation (up to MAX_GATE_RETRIES) so the model
 *   must inspect the full schematic + PCB data before replying to the user.
 */

import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

export const LCEDA_AUDIT_SKILL_NAME = "lceda-pcb-audit";
const EXTENSION_DIR = dirname(fileURLToPath(import.meta.url));
export const BUNDLED_SKILL_DIR = resolve(
  EXTENSION_DIR,
  "..",
  "..",
  "skills",
  LCEDA_AUDIT_SKILL_NAME,
);
export const INSPECT_TIMEOUT_MS = 120_000;
export const MAX_GATE_RETRIES = 2;

export interface SkillPaths {
  skillDir: string;
  skillFile: string;
  inspectScript: string | null;
}

export interface PythonRunner {
  cmd: string;
  prefixArgs: string[];
}

export interface InspectRunResult {
  ok: boolean;
  output: string;
  exitCode: number | null;
}

export interface LcedaAuditDeps {
  resolveSkill?: () => SkillPaths | null;
  runInspect?: (
    scriptPath: string,
    args: string[],
    cwd?: string,
    signal?: AbortSignal,
  ) => Promise<InspectRunResult>;
}

const LCEDA_PROJECT_FILE_RE =
  /\.(?:epro2|epro|eprj3|eprj2|eprj|epcb2|esch2|epru)\b|LCEDA-Pro[\\/]+(?:projects|online-projects-backup)/i;

const LCEDA_CLI_RE = /(?:^|[\s"'\\/&|;(])(?:lceda-pro|easyeda-pro)(?:\.exe)?(?:\s|$|["'])/i;

const LCEDA_CLI_EXEMPT_SUBCMD_RE =
  /(?:lceda-pro|easyeda-pro)(?:\.exe)?["']?\s+(?:--help|-h|--version|--search\b|doctor\b|functions\b|doc\b|session\s+list\b|mode\s+query\b)/i;

const PREVIEW_IMAGE_EXT_RE = /\.(?:webp|png|jpe?g)$/i;
const LCEDA_PREVIEW_PATH_RE =
  /(?:LCEDA-Pro|online-projects-backup|grad_v4|lceda|epro2|eprj3|[\\/]IMAGE[\\/][0-9a-f]{12,}\.webp$|[\\/][0-9a-f]{16}\.webp$)/i;

export function resolveSkillPaths(
  env: Record<string, string | undefined> = process.env,
  bundledSkillDir = BUNDLED_SKILL_DIR,
): SkillPaths | null {
  const overrideDir = env.PI_LCEDA_AUDIT_SKILL_DIR?.trim();
  const skillDir = overrideDir ? resolve(overrideDir) : resolve(bundledSkillDir);
  const skillFile = join(skillDir, "SKILL.md");
  if (!existsSync(skillFile)) {
    return null;
  }
  const scriptCandidate = join(skillDir, "scripts", "inspect_lceda.py");
  return {
    skillDir,
    skillFile,
    inspectScript: existsSync(scriptCandidate) ? scriptCandidate : null,
  };
}

export function classifyShellCommand(command: string): {
  touchesLceda: boolean;
  isExempt: boolean;
  reason?: string;
} {
  const cmd = command.trim();
  if (!cmd) return { touchesLceda: false, isExempt: false };
  // Running the bundled auditor script directly counts as full audit, not bypass.
  if (cmd.includes("inspect_lceda.py")) {
    return { touchesLceda: false, isExempt: true, reason: "bundled-auditor" };
  }

  const hasProjectFile = LCEDA_PROJECT_FILE_RE.test(cmd);
  const hasCli = LCEDA_CLI_RE.test(cmd);
  if (!hasProjectFile && !hasCli) {
    return { touchesLceda: false, isExempt: false };
  }

  // Exempt pure CLI discovery (--help / doctor / session list / doc api) when no project file is touched.
  if (hasCli && !hasProjectFile) {
    const hasActionableSubcmd =
      /(?:lceda-pro|easyeda-pro)(?:\.exe)?["']?\s+(?:invoke|open|extension|format)\b/i.test(cmd);
    if (!hasActionableSubcmd && LCEDA_CLI_EXEMPT_SUBCMD_RE.test(cmd)) {
      return { touchesLceda: false, isExempt: true, reason: "cli-discovery" };
    }
    return { touchesLceda: true, isExempt: false, reason: "cli-operation" };
  }

  return { touchesLceda: true, isExempt: false, reason: "project-file" };
}

export function isLcedaPreviewImagePath(rawPath: string): boolean {
  const cleaned = rawPath.trim().replace(/^@/, "");
  if (!PREVIEW_IMAGE_EXT_RE.test(cleaned)) return false;
  return LCEDA_PREVIEW_PATH_RE.test(cleaned);
}

let cachedPython: PythonRunner | null | undefined;

function probePython(cmd: string, prefixArgs: string[]): Promise<boolean> {
  return new Promise((res) => {
    execFile(
      cmd,
      [...prefixArgs, "--version"],
      { timeout: 3000, windowsHide: true },
      (err) => res(!err),
    );
  });
}

export async function resolvePythonRunner(): Promise<PythonRunner | null> {
  if (cachedPython !== undefined) return cachedPython;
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
  for (const cand of candidates) {
    if (await probePython(cand.cmd, cand.prefixArgs)) {
      cachedPython = cand;
      return cand;
    }
  }
  cachedPython = null;
  return null;
}

export async function runInspectScript(
  scriptPath: string,
  args: string[],
  cwd?: string,
  signal?: AbortSignal,
): Promise<InspectRunResult> {
  if (!existsSync(scriptPath)) {
    return {
      ok: false,
      output: `未找到审计脚本: ${scriptPath}`,
      exitCode: -1,
    };
  }
  const py = await resolvePythonRunner();
  if (!py) {
    return {
      ok: false,
      output: "未检测到可用的 Python 3 环境，无法运行 inspect_lceda.py。",
      exitCode: -1,
    };
  }
  return new Promise((res) => {
    execFile(
      py.cmd,
      [...py.prefixArgs, scriptPath, ...args],
      {
        cwd: cwd || process.cwd(),
        timeout: INSPECT_TIMEOUT_MS,
        maxBuffer: 16 * 1024 * 1024,
        windowsHide: true,
        signal,
        env: { ...process.env, PYTHONIOENCODING: "utf-8" },
      },
      (err, stdout, stderr) => {
        const out = [stdout, stderr].filter(Boolean).join("\n").trim();
        if (err) {
          const code = typeof (err as { code?: unknown }).code === "number"
            ? ((err as { code: number }).code)
            : 1;
          res({ ok: false, output: out || String(err.message || err), exitCode: code });
        } else {
          res({ ok: true, output: out, exitCode: 0 });
        }
      },
    );
  });
}

const lcedaInspectParams = Type.Object({
  source: Type.Optional(
    Type.String({
      description:
        "本地 .epro2/.eprj3/.epru/.epcb2/.esch2 路径，或云端工程名称/UUID；留空且 list=true 时列出当前会话与云端工程。",
    }),
  ),
  board: Type.Optional(
    Type.String({
      description:
        "指定要完整审计的板子名称或 UUID，传 'ALL' 审计工程内全部板子；留空时若板子数<=2则全扫，否则审计最新板子并列出其余板子。",
    }),
  ),
  list: Type.Optional(
    Type.Boolean({
      description: "设为 true 时仅列出当前打开的嘉立创 EDA 会话与云端工程列表。",
    }),
  ),
  clearance_mm: Type.Optional(
    Type.Number({
      description: "异器件焊盘/过孔最小间距告警阈值（mm，默认 0.25）。",
    }),
  ),
  edge_mm: Type.Optional(
    Type.Number({
      description: "焊盘距板边过近告警阈值（mm，默认 1.0）。",
    }),
  ),
  filter: Type.Optional(
    Type.String({
      description:
        "可选，按逗号分隔关键词过滤显示的器件逐脚网表（匹配位号/型号/阻容值/网络名，如 'U1,U2,VBUS,CAN'）；顶层概览与全部自动告警仍完整保留。注意：仅无 filter 的全量调用才解锁审查门禁。",
    }),
  ),
});

export default function piToolLcedaAuditExtension(
  pi: ExtensionAPI,
  deps: LcedaAuditDeps = {},
) {
  const resolveSkill = deps.resolveSkill ?? (() => resolveSkillPaths());
  const runInspect = deps.runInspect ?? runInspectScript;

  let enabled = true;
  let lcedaTouchedInTurn = false;
  let auditedInTurn = false;
  let auditedInSession = false;
  let gateRetries = 0;
  const auditedTargets = new Set<string>();

  function resetTurnState() {
    lcedaTouchedInTurn = false;
    auditedInTurn = false;
    gateRetries = 0;
  }

  pi.on("session_start", () => {
    resetTurnState();
    auditedInSession = false;
    auditedTargets.clear();
  });

  pi.on("before_agent_start", () => {
    resetTurnState();
  });

  pi.registerTool({
    name: "lceda_inspect",
    label: "LCEDA 全量工程审计",
    description:
      "完整、确定性地解析嘉立创 EDA 专业版工程（本地 .epro2/.eprj3/.epcb2/.esch2 或通过 lceda-pro CLI 只读拉取云端工程），一次输出全部器件真实阻容值/料号（区分原理图覆写与库默认值）、全量逐脚网表（Pin#(PinName)=Net）、板框精确尺寸、叠层、走线/铺铜统计以及全量焊盘/过孔间距碰撞与 Via-in-Pad 告警。审查或操作嘉立创工程前必须先调用此工具。",
    parameters: lcedaInspectParams,
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      const skill = resolveSkill();
      if (!skill?.inspectScript) {
        return {
          content: [
            {
              type: "text",
              text: `未找到 ${LCEDA_AUDIT_SKILL_NAME}/scripts/inspect_lceda.py（检查包目录或 PI_LCEDA_AUDIT_SKILL_DIR）`,
            },
          ],
          isError: true,
          details: { exitCode: -1 },
        };
      }

      const cliArgs: string[] = [];
      if (params.list || !params.source) {
        cliArgs.push("--list");
      } else {
        cliArgs.push("--source", params.source);
        if (params.board) cliArgs.push("--board", params.board);
        if (typeof params.clearance_mm === "number") {
          cliArgs.push("--clearance-mm", String(params.clearance_mm));
        }
        if (typeof params.edge_mm === "number") {
          cliArgs.push("--edge-mm", String(params.edge_mm));
        }
        if (params.filter && params.filter.trim()) {
          cliArgs.push("--filter", params.filter.trim());
        }
      }

      const result = await runInspect(skill.inspectScript, cliArgs, ctx?.cwd, signal);
      if (!result.ok) {
        return {
          content: [{ type: "text", text: result.output || "lceda_inspect 执行失败" }],
          isError: true,
          details: { exitCode: result.exitCode, args: cliArgs },
        };
      }

      // Only full unfiltered project audits (not --list or --filter) satisfy the inspection gate.
      const isFiltered = Boolean(params.filter && params.filter.trim());
      if (!params.list && params.source && !isFiltered) {
        auditedInTurn = true;
        auditedInSession = true;
        auditedTargets.add(`${params.source}${params.board ? `#${params.board}` : ""}`);
      }

      return {
        content: [{ type: "text", text: result.output }],
        details: {
          exitCode: 0,
          source: params.source ?? null,
          board: params.board ?? null,
          filter: params.filter ?? null,
          isList: Boolean(params.list || !params.source),
        },
      };
    },
  });

  pi.on("tool_call", (event) => {
    if (!enabled) return;

    if (event.toolName === "bash" || event.toolName === "powershell") {
      const command = String((event.input as { command?: unknown })?.command ?? "");
      const cls = classifyShellCommand(command);
      if (cls.touchesLceda) {
        lcedaTouchedInTurn = true;
      }
      return;
    }

    if (event.toolName === "read") {
      const targetPath = String((event.input as { path?: unknown })?.path ?? "");
      if (isLcedaPreviewImagePath(targetPath) && !auditedInTurn && !auditedInSession) {
        lcedaTouchedInTurn = true;
        return {
          block: true,
          reason:
            "【LCEDA 全量审查门禁】禁止在未运行 `lceda_inspect` 前仅凭预览图/缩略图审查嘉立创工程。请先调用 `lceda_inspect` 获取完整原理图逐脚网表、真实阻容值与 PCB 精确几何坐标，再按需读取图片对照复核。",
        };
      }
    }
  });

  pi.on("agent_before_settle", (event) => {
    if (!enabled) return;
    if (!lcedaTouchedInTurn || auditedInTurn) return;
    if (gateRetries >= MAX_GATE_RETRIES) return;

    gateRetries += 1;
    const skill = resolveSkill();
    const skillHint = skill ? `（并可对照 \`${skill.skillFile}\` 的审查清单）` : "";
    return {
      entries: [
        ...(event.entries ?? []),
        {
          type: "custom_message",
          customType: "lceda-full-audit-gate",
          content:
            `【LCEDA 全量审查门禁拦截】本轮调用了嘉立创 CLI 或触碰了嘉立创工程文件，但尚未通过 \`lceda_inspect\` 完成整板的原理图完整逐脚网表与 PCB 精确几何审计${skillHint}。请立即调用 \`lceda_inspect\`（传入目标本地路径或云端工程名/UUID 与板子名），基于全量数据核实后再向用户作答；严禁仅凭局部脚本或缩略图下结论。`,
          display: false,
        },
      ],
      continue: true,
    };
  });

  pi.registerCommand("lceda-audit", {
    description: "查看或开关嘉立创 EDA 全量审查门禁（/lceda-audit [on|off|status]）",
    handler: async (args, ctx: ExtensionContext) => {
      const sub = (args || "").trim().toLowerCase();
      if (sub === "off") {
        enabled = false;
        ctx.ui?.notify?.("已临时关闭 LCEDA 全量审查门禁（当前会话有效）", "warning");
        return;
      }
      if (sub === "on") {
        enabled = true;
        ctx.ui?.notify?.("已开启 LCEDA 全量审查门禁", "info");
        return;
      }
      const targets = auditedTargets.size > 0 ? [...auditedTargets].join(", ") : "无";
      ctx.ui?.notify?.(
        `LCEDA 全量审查门禁：${enabled ? "开启" : "关闭"} | 本会话已全量审计：${targets}`,
        "info",
      );
    },
  });
}
