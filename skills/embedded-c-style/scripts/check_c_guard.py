#!/usr/bin/env python3
"""嵌入式 C 代码约束自动巡检脚本（确定性硬门禁）。

将嵌入式 C 编码与分层隔离规范中可机械判定的红线转为自动化检查，
不依赖大模型长上下文记忆。零第三方依赖，仅使用 Python 标准库。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Iterable


@dataclass
class Issue:
    severity: str  # "ERROR" | "WARN"
    rule: str
    path: str
    line: int
    message: str

    def format(self) -> str:
        loc = f"{self.path}:{self.line}" if self.line > 0 else self.path
        return f"[{self.severity}] {self.rule} | {loc} | {self.message}"


@dataclass
class GuardConfig:
    protected_dirs: set[str] = field(default_factory=lambda: {
        "hal", "bsp", "port", "drivers", "middlewares", "cmsis", "third_party",
    })
    protected_prefixes: tuple[str, ...] = ("hal_", "bsp_", "port_")
    protected_suffixes: tuple[str, ...] = (".ioc",)
    allowed_protected_paths: list[str] = field(default_factory=list)
    forbidden_abbr: dict[str, str] = field(default_factory=lambda: {
        "sig": "signal",
        "denom": "denominator",
        "ch": "channel",
    })
    fuzzy_names: set[str] = field(default_factory=lambda: {"ctx", "work"})

    def merge_json(self, json_path: pathlib.Path) -> None:
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("扩展规则 JSON 顶层必须是对象")
        if "protected_dirs" in data:
            self.protected_dirs.update(str(x).lower() for x in data["protected_dirs"])
        if "protected_prefixes" in data:
            merged = list(self.protected_prefixes) + [str(x).lower() for x in data["protected_prefixes"]]
            self.protected_prefixes = tuple(dict.fromkeys(merged))
        if "protected_suffixes" in data:
            merged = list(self.protected_suffixes) + [str(x).lower() for x in data["protected_suffixes"]]
            self.protected_suffixes = tuple(dict.fromkeys(merged))
        if "allowed_protected_paths" in data and isinstance(data["allowed_protected_paths"], list):
            for entry in data["allowed_protected_paths"]:
                norm = _normalize_rel_rule_path(str(entry))
                if norm and norm not in self.allowed_protected_paths:
                    self.allowed_protected_paths.append(norm)
        if "forbidden_abbr" in data and isinstance(data["forbidden_abbr"], dict):
            for k, v in data["forbidden_abbr"].items():
                self.forbidden_abbr[str(k).lower()] = str(v)
        if "fuzzy_names" in data:
            self.fuzzy_names.update(str(x).lower() for x in data["fuzzy_names"])


# 装饰性分隔条注释（连续 4 个及以上 = / - / *）
DECORATIVE_DIVIDER_RE = re.compile(r"(//|/\*)\s*([=\-\*])\2{3,}")

# 注释中禁用的晦涩希腊数学变量符号（避开 μ / Ω，避免误报 μs / kΩ 等物理单位）
FORBIDDEN_GREEK_IN_TEXT_RE = re.compile(r"[\u03b1\u03b2\u03b3\u03b4\u03b8\u03bb\u03c3\u03c4\u03c9]")
# 代码区禁用任意希腊字母
GREEK_IN_CODE_RE = re.compile(r"[\u0370-\u03ff]")

# 顶层 static 声明/定义（覆盖常见 C 声明形式）
STATIC_DECL_RE = re.compile(
    r"^\s*static\s+"
    r"(?:(?:const|volatile|inline|unsigned|signed|struct|enum|union)\s+)*"
    r"[A-Za-z_]\w*(?:\s*\*+\s*|\s+)"
    r"(?:const\s+)?\*?\s*"
    r"([A-Za-z_]\w*)\s*"
    r"(?:\(|\[|=|;)"
)

# 结构体/枚举/联合定义同行写 { 的模式（排除函数签名与赋值初始化）
TYPE_OPEN_BRACE_RE = re.compile(
    r"^\s*(?:typedef\s+)?(?:struct|enum|union)\b[^{;=()]*\{"
)

# 嵌入式主循环应避免的动态堆分配调用
HEAP_ALLOC_RE = re.compile(r"\b(malloc|calloc|realloc|free)\s*\(")

# 业务层直接引用常见 MCU/SDK 底层头文件的跨层模式
VENDOR_HEADER_INCLUDE_RE = re.compile(
    r'^\s*#\s*include\s*[<"]((?:stm32|gd32|nrf|esp_|driver/|cmsis|core_cm|hal_conf)[^>"]*)[>"]',
    re.IGNORECASE,
)

# 独立十进制整数后带单独 U/u 后缀（排除 0x.../0b.../UL/ULL/浮点/标识符尾部）
REDUNDANT_DECIMAL_U_RE = re.compile(r"(?<![A-Za-z0-9_.])([0-9]+)[uU](?![A-Za-z0-9_])")
INT32_MAX = 2_147_483_647


def _normalize_rel_rule_path(raw: str) -> str:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    return norm.lower()


def find_project_root(
    path: pathlib.Path,
    fallback_cwd: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """定位最近的仓库根目录（含 .git 或 .c-guard.json），避免外层目录名误伤。"""
    resolved = path.resolve()
    cur = resolved if resolved.is_dir() else resolved.parent
    for _ in range(16):
        if (cur / ".git").exists() or (cur / ".c-guard.json").is_file():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if fallback_cwd is not None:
        try:
            cwd_resolved = fallback_cwd.resolve()
            resolved.relative_to(cwd_resolved)
            return cwd_resolved
        except ValueError:
            pass
    return None


def _relative_for_protection(
    path: pathlib.Path,
    base_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    if base_dir is not None:
        try:
            return path.resolve().relative_to(base_dir.resolve())
        except ValueError:
            pass
    return path


def is_allowed_protected_path(
    path: pathlib.Path,
    cfg: GuardConfig,
    base_dir: pathlib.Path | None = None,
) -> bool:
    if not cfg.allowed_protected_paths:
        return False
    rel = _relative_for_protection(path, base_dir)
    rel_posix = _normalize_rel_rule_path(rel.as_posix())
    if not rel_posix:
        return False
    for allowed in cfg.allowed_protected_paths:
        if rel_posix == allowed or rel_posix.startswith(allowed + "/"):
            return True
    return False


def is_protected_layer_path(
    path: pathlib.Path,
    cfg: GuardConfig,
    base_dir: pathlib.Path | None = None,
) -> bool:
    rel = _relative_for_protection(path, base_dir)
    parts_lower = [p.lower() for p in rel.parts]
    if any(p in cfg.protected_dirs for p in parts_lower[:-1]):
        return True
    name_lower = rel.name.lower()
    if name_lower.startswith(cfg.protected_prefixes):
        return True
    if rel.suffix.lower() in cfg.protected_suffixes:
        return True
    return False


def is_protected_path(
    path: pathlib.Path,
    cfg: GuardConfig,
    base_dir: pathlib.Path | None = None,
) -> bool:
    if not is_protected_layer_path(path, cfg, base_dir):
        return False
    return not is_allowed_protected_path(path, cfg, base_dir)


def strip_comments_and_strings(text: str) -> str:
    """用等长空格替换注释与字符串字面量，保持行号与列位置不变。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        # 行注释
        if c == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # 块注释
        if c == "/" and nxt == "*":
            out.append(" ")
            out.append(" ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.append(" ")
                    out.append(" ")
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        # 字符串或字符字面量
        if c in ('"', "'"):
            quote = c
            out.append(" ")
            i += 1
            while i < n:
                cur = text[i]
                if cur == "\\" and i + 1 < n:
                    out.append(" ")
                    out.append("\n" if text[i + 1] == "\n" else " ")
                    i += 2
                    continue
                out.append("\n" if cur == "\n" else " ")
                i += 1
                if cur == quote:
                    break
            continue
        out.append(c)
        i += 1
    return "".join(out)


def mask_preprocessor_lines(code_only: str) -> str:
    """将预处理指令（含反斜杠续行的宏体）替换为空格，保持行号不变。"""
    masked_lines: list[str] = []
    in_directive = False
    for line in code_only.splitlines():
        stripped = line.lstrip()
        if not in_directive and stripped.startswith("#"):
            in_directive = True
        if in_directive:
            masked_lines.append(" " * len(line))
            in_directive = line.rstrip().endswith("\\")
        else:
            masked_lines.append(line)
    return "\n".join(masked_lines)


def _build_line_starts(text: str) -> list[int]:
    starts = [0]
    for i, c in enumerate(text):
        if c == "\n":
            starts.append(i + 1)
    return starts


def _offset_to_line(line_starts: list[int], pos: int) -> int:
    lo, hi = 0, len(line_starts) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if line_starts[mid] <= pos:
            lo = mid + 1
        else:
            hi = mid - 1
    return hi + 1


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def check_eol(raw: bytes, path_str: str, expect_eol: str | None) -> list[Issue]:
    issues: list[Issue] = []
    crlf_count = raw.count(b"\r\n")
    lf_only_count = raw.count(b"\n") - crlf_count
    if crlf_count > 0 and lf_only_count > 0:
        issues.append(Issue(
            "ERROR", "EOL_MIXED", path_str, 0,
            f"文件混用 CRLF({crlf_count}行) 与 LF({lf_only_count}行)，请统一换行符",
        ))
    elif expect_eol == "crlf" and lf_only_count > 0:
        issues.append(Issue(
            "ERROR", "EOL_MISMATCH", path_str, 0,
            "期望保持 CRLF，但当前文件为 LF（严禁静默改写换行符）",
        ))
    elif expect_eol == "lf" and crlf_count > 0:
        issues.append(Issue(
            "ERROR", "EOL_MISMATCH", path_str, 0,
            "期望保持 LF，但当前文件为 CRLF",
        ))
    return issues


def check_decorative_dividers(lines: list[str], path_str: str) -> list[Issue]:
    issues: list[Issue] = []
    for idx, line in enumerate(lines, 1):
        if DECORATIVE_DIVIDER_RE.search(line):
            issues.append(Issue(
                "ERROR", "DECORATIVE_DIVIDER", path_str, idx,
                "禁用 // ==== 或 // ---- 装饰性分隔条注释，改用空行或简短单行 //",
            ))
    return issues


def check_forbidden_names(
    code_no_pp: str,
    raw_text: str,
    path_str: str,
    cfg: GuardConfig,
) -> list[Issue]:
    issues: list[Issue] = []

    # 源码与注释中拦截晦涩希腊变量符号
    for idx, line in enumerate(raw_text.splitlines(), 1):
        m_greek = FORBIDDEN_GREEK_IN_TEXT_RE.search(line)
        if m_greek:
            issues.append(Issue(
                "ERROR", "FORBIDDEN_SYMBOL", path_str, idx,
                f"禁用晦涩数学符号 '{m_greek.group(0)}'，请改用直观英文全称",
            ))

    fuzzy_suffixes = tuple(f"_{name}" for name in cfg.fuzzy_names)

    for idx, line in enumerate(code_no_pp.splitlines(), 1):
        m_code_greek = GREEK_IN_CODE_RE.search(line)
        if m_code_greek and not FORBIDDEN_GREEK_IN_TEXT_RE.search(m_code_greek.group(0)):
            issues.append(Issue(
                "ERROR", "FORBIDDEN_SYMBOL", path_str, idx,
                f"代码中禁用非 ASCII 希腊符号 '{m_code_greek.group(0)}'",
            ))

        for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", line):
            ident = match.group(1)
            ident_lower = ident.lower()
            # 跳过全大写宏常量（常见于芯片寄存器与配置宏）
            if ident.isupper():
                continue
            if ident_lower in cfg.forbidden_abbr:
                issues.append(Issue(
                    "ERROR", "FORBIDDEN_ABBR", path_str, idx,
                    f"标识符 '{ident}' 为禁用缩写，建议改用 {cfg.forbidden_abbr[ident_lower]}",
                ))
                continue
            segments = [s for s in ident_lower.split("_") if s]
            for seg in segments:
                if seg in cfg.forbidden_abbr:
                    issues.append(Issue(
                        "ERROR", "FORBIDDEN_ABBR", path_str, idx,
                        f"标识符 '{ident}' 含禁用缩写 '{seg}'，建议改用 {cfg.forbidden_abbr[seg]}",
                    ))
                    break
            if ident_lower in cfg.fuzzy_names or ident_lower.endswith(fuzzy_suffixes):
                issues.append(Issue(
                    "WARN", "FUZZY_NAME", path_str, idx,
                    f"标识符 '{ident}' 命名偏模糊（避免 ctx / work 等无语义泛称），建议改为具体业务名",
                ))
    return issues


def check_heap_alloc(code_no_pp: str, path_str: str) -> list[Issue]:
    """提醒嵌入式代码中的动态堆内存分配调用。"""
    issues: list[Issue] = []
    for idx, line in enumerate(code_no_pp.splitlines(), 1):
        for match in HEAP_ALLOC_RE.finditer(line):
            issues.append(Issue(
                "WARN", "HEAP_ALLOC", path_str, idx,
                f"检测到动态堆分配调用 '{match.group(1)}()'，嵌入式主循环应避免堆分配（初始化阶段确需使用请人工确认）",
            ))
    return issues


def check_cross_layer_include(raw_text: str, path_str: str) -> list[Issue]:
    """检查非底层业务文件是否跨过 HAL 直接引用 MCU/SDK 底层头文件。"""
    issues: list[Issue] = []
    in_block_comment = False
    for idx, raw_line in enumerate(raw_text.splitlines(), 1):
        line = raw_line
        if in_block_comment:
            end_pos = line.find("*/")
            if end_pos == -1:
                continue
            line = line[end_pos + 2:]
            in_block_comment = False
        while "/*" in line:
            start_pos = line.find("/*")
            end_pos = line.find("*/", start_pos + 2)
            if end_pos == -1:
                line = line[:start_pos]
                in_block_comment = True
                break
            line = line[:start_pos] + line[end_pos + 2:]
        line = line.split("//", 1)[0]
        m = VENDOR_HEADER_INCLUDE_RE.match(line)
        if m:
            issues.append(Issue(
                "WARN", "CROSS_LAYER_INCLUDE", path_str, idx,
                f"业务层文件直接引用了芯片/SDK 头文件 '{m.group(1)}'，建议通过 HAL 抽象层隔离",
            ))
    return issues


def check_file_static_prefix(code_no_pp: str, path_str: str) -> list[Issue]:
    issues: list[Issue] = []
    brace_depth = 0
    for idx, line in enumerate(code_no_pp.splitlines(), 1):
        if brace_depth == 0:
            m = STATIC_DECL_RE.match(line)
            if m:
                name = m.group(1)
                if not re.match(r"^_[a-z]", name):
                    issues.append(Issue(
                        "ERROR", "STATIC_PREFIX", path_str, idx,
                        f"文件级 static 符号 '{name}' 必须以 '_' + 小写字母开头",
                    ))
        brace_depth += line.count("{") - line.count("}")
        if brace_depth < 0:
            brace_depth = 0
    return issues


def check_missing_braces(code_no_pp: str, path_str: str) -> list[Issue]:
    """检查 if / for 语句体是否遗漏大括号 { }。"""
    issues: list[Issue] = []
    n = len(code_no_pp)
    line_starts = _build_line_starts(code_no_pp)

    for m in re.finditer(r"\b(if|for)\s*\(", code_no_pp):
        line_no = _offset_to_line(line_starts, m.start())
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(code_no_pp, open_paren)
        if close_paren == -1:
            continue
        j = close_paren + 1
        while j < n and code_no_pp[j] in " \t\r\n":
            j += 1
        if j < n and code_no_pp[j] != "{":
            issues.append(Issue(
                "ERROR", "MISSING_BRACE", path_str, line_no,
                f"单句 '{m.group(1)}' 必须保留大括号 {{ }}",
            ))
    return issues


def check_brace_newline(code_no_pp: str, path_str: str) -> list[Issue]:
    """检查左大括号 { 是否单独换行，放行初始化花括号与复合字面量。"""
    issues: list[Issue] = []
    reported_lines: set[int] = set()
    n = len(code_no_pp)
    line_starts = _build_line_starts(code_no_pp)

    def add_issue(line_no: int, message: str) -> None:
        if line_no not in reported_lines:
            reported_lines.add(line_no)
            issues.append(Issue("ERROR", "BRACE_NEWLINE", path_str, line_no, message))

    # 1. if / for / while / switch 后的 { 不能与 ) 同行
    for m in re.finditer(r"\b(if|for|while|switch)\s*\(", code_no_pp):
        open_paren = m.end() - 1
        close_paren = _find_matching_paren(code_no_pp, open_paren)
        if close_paren == -1:
            continue
        j = close_paren + 1
        while j < n and code_no_pp[j] in " \t\r":
            j += 1
        if j < n and code_no_pp[j] == "{":
            line_no = _offset_to_line(line_starts, j)
            add_issue(line_no, f"'{m.group(1)}' 的左大括号 '{{' 必须单独换行")

    # 2. else / do 后的 { 不能同行
    for m in re.finditer(r"\b(else|do)[ \t]+\{", code_no_pp):
        line_no = _offset_to_line(line_starts, m.end() - 1)
        add_issue(line_no, f"'{m.group(1)}' 的左大括号 '{{' 必须单独换行")

    # 3. struct/enum/union 定义与文件级函数定义后的 { 不能同行
    brace_depth = 0
    for idx, line in enumerate(code_no_pp.splitlines(), 1):
        if TYPE_OPEN_BRACE_RE.match(line):
            add_issue(idx, "结构体/枚举/联合定义的左大括号 '{' 必须单独换行")
        elif brace_depth == 0 and re.search(r"\)\s*\{", line) and "=" not in line.split("{", 1)[0]:
            add_issue(idx, "函数定义的左大括号 '{' 必须单独换行")
        brace_depth += line.count("{") - line.count("}")
        if brace_depth < 0:
            brace_depth = 0

    return issues


def check_redundant_u_suffix(code_no_pp: str, path_str: str) -> list[Issue]:
    """检查日常小十进制整数后无意义加 U 后缀（放行 1U << n、~0U 及超 INT32_MAX 常量）。"""
    issues: list[Issue] = []
    for idx, line in enumerate(code_no_pp.splitlines(), 1):
        for m in REDUNDANT_DECIMAL_U_RE.finditer(line):
            digits = m.group(1)
            if int(digits, 10) > INT32_MAX:
                continue
            if re.match(r"\s*<<", line[m.end():]):
                continue
            if re.search(r"~\s*$", line[:m.start()]):
                continue
            issues.append(Issue(
                "ERROR", "REDUNDANT_U_SUFFIX", path_str, idx,
                f"日常小整数 '{m.group(0)}' 无需加防御性 U 后缀，直接写 '{digits}'（仅在左移防 UB 或超 int 范围时使用）",
            ))
    return issues


def check_file(
    path: pathlib.Path,
    *,
    cfg: GuardConfig,
    allow_protected: bool,
    expect_eol: str | None,
    base_dir: pathlib.Path | None = None,
) -> list[Issue]:
    issues: list[Issue] = []
    path_str = str(path)
    resolved_base = base_dir if base_dir is not None else find_project_root(path, pathlib.Path.cwd())

    if not allow_protected and is_protected_path(path, cfg, resolved_base):
        issues.append(Issue(
            "ERROR", "PROTECTED_PATH", path_str, 0,
            "命中分层隔离受保护路径（hal/bsp/port/drivers/.ioc），未经明确授权严禁修改",
        ))

    if path.suffix.lower() not in (".c", ".h"):
        return issues

    raw = path.read_bytes()
    issues.extend(check_eol(raw, path_str, expect_eol))

    text = raw.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    code_only = strip_comments_and_strings(text)
    code_no_pp = mask_preprocessor_lines(code_only)

    issues.extend(check_decorative_dividers(lines, path_str))
    issues.extend(check_forbidden_names(code_no_pp, text, path_str, cfg))
    issues.extend(check_heap_alloc(code_no_pp, path_str))
    if not is_protected_layer_path(path, cfg, resolved_base):
        issues.extend(check_cross_layer_include(text, path_str))
    if path.suffix.lower() == ".c":
        issues.extend(check_file_static_prefix(code_no_pp, path_str))
    issues.extend(check_missing_braces(code_no_pp, path_str))
    issues.extend(check_brace_newline(code_no_pp, path_str))
    issues.extend(check_redundant_u_suffix(code_no_pp, path_str))
    return issues


def get_git_changed_files(repo: pathlib.Path) -> list[tuple[pathlib.Path, str | None]]:
    """返回 Git 工作区/暂存区变更文件及 HEAD 中的原换行符风格。"""
    cmd = ["git", "-C", str(repo), "status", "--porcelain"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git status 执行失败：{proc.stderr.strip()}")

    results: list[tuple[pathlib.Path, str | None]] = []
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        status = raw_line[:2]
        if "D" in status:
            continue
        rel = raw_line[3:].split(" -> ")[-1].strip().strip('"')
        full = repo / rel
        if not full.is_file():
            continue
        # 读取 HEAD 版本的原换行符，防止静默改写 CRLF -> LF
        head_eol: str | None = None
        head_proc = subprocess.run(
            ["git", "-C", str(repo), "show", f"HEAD:{rel}"],
            capture_output=True,
            check=False,
        )
        if head_proc.returncode == 0 and head_proc.stdout:
            has_crlf = b"\r\n" in head_proc.stdout
            has_lf_only = (head_proc.stdout.count(b"\n") - head_proc.stdout.count(b"\r\n")) > 0
            if has_crlf and not has_lf_only:
                head_eol = "crlf"
            elif has_lf_only and not has_crlf:
                head_eol = "lf"
        results.append((full, head_eol))
    return results


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="嵌入式 C 约束自动巡检门禁")
    parser.add_argument("files", nargs="*", help="待检查的 .c/.h 文件路径")
    parser.add_argument("--git-diff", action="store_true", help="扫描 Git 未提交改动文件")
    parser.add_argument("--repo", default=".", help="配合 --git-diff 使用的仓库路径")
    parser.add_argument("--expect-eol", choices=("crlf", "lf"), default=None, help="强制校验换行符")
    parser.add_argument("--allow-protected", action="store_true", help="用户已明确授权修改受保护底层目录时开启")
    parser.add_argument("--extra-rules", default=None, help="可选项目本地扩展规则 JSON 文件路径")
    return parser.parse_args(list(argv))


def main(argv: Iterable[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args(argv)
    cfg = GuardConfig()

    # 若指定 --extra-rules 或 Git 仓库根目录存在 .c-guard.json，则合并扩展规则
    extra_paths: list[pathlib.Path] = []
    if args.git_diff:
        repo_cfg = pathlib.Path(args.repo) / ".c-guard.json"
        if repo_cfg.is_file():
            extra_paths.append(repo_cfg)
    if args.extra_rules:
        extra_paths.append(pathlib.Path(args.extra_rules))

    for cfg_path in extra_paths:
        if not cfg_path.is_file():
            print(f"[ERROR] CONFIG_NOT_FOUND | {cfg_path} | 扩展规则文件不存在", file=sys.stderr)
            return 2
        try:
            cfg.merge_json(cfg_path)
        except Exception as exc:
            print(f"[ERROR] CONFIG_INVALID | {cfg_path} | 扩展规则解析失败：{exc}", file=sys.stderr)
            return 2

    all_issues: list[Issue] = []
    checked_count = 0

    if args.git_diff:
        try:
            targets = get_git_changed_files(pathlib.Path(args.repo))
        except RuntimeError as exc:
            print(f"[ERROR] GIT_FAILED | {exc}", file=sys.stderr)
            return 2
        repo_path = pathlib.Path(args.repo)
        for path, head_eol in targets:
            checked_count += 1
            all_issues.extend(check_file(
                path,
                cfg=cfg,
                allow_protected=args.allow_protected,
                expect_eol=args.expect_eol or head_eol,
                base_dir=repo_path,
            ))

    for file_arg in args.files:
        p = pathlib.Path(file_arg)
        if not p.is_file():
            all_issues.append(Issue("ERROR", "FILE_NOT_FOUND", file_arg, 0, "文件不存在"))
            continue
        checked_count += 1
        all_issues.extend(check_file(
            p,
            cfg=cfg,
            allow_protected=args.allow_protected,
            expect_eol=args.expect_eol,
        ))

    if checked_count == 0:
        print("用法示例：python check_c_guard.py path/to/file.c [--expect-eol crlf] [--extra-rules .c-guard.json]")
        return 2

    errors = [i for i in all_issues if i.severity == "ERROR"]
    warns = [i for i in all_issues if i.severity == "WARN"]

    for item in all_issues:
        print(item.format())

    print(f"\n巡检完成：检查文件 {checked_count} 个 | ERROR: {len(errors)} | WARN: {len(warns)}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
