#!/usr/bin/env python3
"""Full schematic + PCB deterministic auditor for JLCEDA Pro / EasyEDA Pro projects.

Supports:
  - Local .epro2 / .zip archives containing .epru
  - Local .epru / .epcb2 / .esch2 files
  - Local .eprj3 project files or directories
  - Cloud projects via local `lceda-pro` CLI (read-only snapshot via an already
    logged-in ONLINE session; never calls openProject on user windows)

Zero third-party dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import base64
import collections
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

MIL_TO_MM = 0.0254
JSON_DEC = json.JSONDecoder()

GENERIC_VALUE_DEVICE_RE = re.compile(
    r"^(?:res|cap|ind|r|c|l)[-_]?\d{4}$", re.IGNORECASE
)
HEX_UUID32_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
AUTO_REPORT_THRESHOLD_CHARS = 9000


def configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def find_lceda_cli() -> str | None:
    env_bin = os.environ.get("LCEDA_PRO_CLI") or os.environ.get("EASYEDA_PRO_CLI")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    for name in ("lceda-pro", "easyeda-pro", "lceda-pro.exe", "easyeda-pro.exe"):
        found = shutil.which(name)
        if found:
            return found
    win_candidates = [
        r"C:\SW\lceda-pro\lceda-pro.exe",
        r"C:\Program Files\lceda-pro\lceda-pro.exe",
        r"C:\Program Files (x86)\lceda-pro\lceda-pro.exe",
    ]
    for cand in win_candidates:
        if os.path.isfile(cand):
            return cand
    return None


def run_lceda_cli(args: list[str], timeout: int = 90) -> dict[str, Any]:
    cli = find_lceda_cli()
    if not cli:
        raise RuntimeError(
            "未找到 lceda-pro / easyeda-pro CLI。请确保已安装嘉立创 EDA 专业版客户端并加入 PATH，或设置环境变量 LCEDA_PRO_CLI。"
        )
    proc = subprocess.run(
        [cli, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    raw = (proc.stdout or "").strip()
    idx = raw.find("{")
    if idx < 0:
        err_msg = (proc.stderr or raw or f"exit code {proc.returncode}").strip()
        raise RuntimeError(f"lceda-pro CLI 无有效 JSON 返回: {err_msg[:400]}")
    try:
        obj, _ = JSON_DEC.raw_decode(raw, idx)
    except Exception as exc:
        raise RuntimeError(f"解析 lceda-pro CLI 输出失败: {exc}") from exc
    if not obj.get("ok"):
        err = obj.get("error") or {}
        raise RuntimeError(
            f"lceda-pro CLI 失败 ({err.get('code', 'ERROR')}): {err.get('message', obj)}"
        )
    return obj


def get_online_session_id() -> tuple[str, list[dict[str, Any]]]:
    res = run_lceda_cli(["session", "list"], timeout=20)
    sessions = res.get("value") or []
    alive = [s for s in sessions if s.get("status") == "alive"]
    online = [s for s in alive if str(s.get("mode", "")).upper() == "ONLINE"]
    picked = online[0] if online else (alive[0] if alive else None)
    if not picked:
        raise RuntimeError(
            "当前没有运行中的嘉立创 EDA 专业版会话窗口。请先打开嘉立创 EDA 客户端（登录状态），或直接传入本地 .epro2/.eprj3 文件路径。"
        )
    return str(picked["sessionId"]), sessions


def list_cloud_projects(session_id: str) -> list[dict[str, Any]]:
    js = (
        "const teams = await eda.dmt_Team.getAllTeamsInfo();"
        "const tasks = [];"
        "for (const t of (teams || [])) {"
        "  const pids = await eda.dmt_Project.getAllProjectsUuid(t.uuid);"
        "  for (const pid of (pids || [])) {"
        "    tasks.push({ team: t.name || t.uuid, pid });"
        "  }"
        "}"
        "const out = [];"
        "const batchSize = 6;"
        "for (let i = 0; i < tasks.length; i += batchSize) {"
        "  const batch = tasks.slice(i, i + batchSize);"
        "  const res = await Promise.all(batch.map(async ({ team, pid }) => {"
        "    try {"
        "      const pi = await eda.dmt_Project.getProjectInfo(pid);"
        "      return { team, uuid: pid, name: pi?.friendlyName || pi?.name || pi?.title || '' };"
        "    } catch (e) {"
        "      return { team, uuid: pid, name: '', error: String(e) };"
        "    }"
        "  }));"
        "  out.push(...res);"
        "}"
        "return out;"
    )
    res = run_lceda_cli(["invoke", "--session", session_id, "--timeout", "60000", "--code", js], timeout=75)
    return res.get("value") or []


def get_session_current_project(session_id: str) -> dict[str, str] | None:
    js = (
        "const p = await eda.dmt_Project.getCurrentProjectInfo();"
        "if (!p || !p.uuid) return null;"
        "return { uuid: String(p.uuid), name: String(p.friendlyName || p.name || p.title || '') };"
    )
    try:
        res = run_lceda_cli(["invoke", "--session", session_id, "--timeout", "15000", "--code", js], timeout=20)
        val = res.get("value")
        if isinstance(val, dict) and val.get("uuid"):
            return {"uuid": str(val["uuid"]), "name": str(val.get("name") or "")}
    except Exception:
        pass
    return None


def download_cloud_epro2(session_id: str, project_uuid: str, out_path: Path) -> dict[str, Any]:
    js = (
        f"const f = await eda.sys_FileManager.getProjectFileByProjectUuid({json.dumps(project_uuid)}, 'audit_snapshot', undefined, 'epro2');"
        "if (!f) throw new Error('getProjectFileByProjectUuid returned empty');"
        "const buf = new Uint8Array(await f.arrayBuffer());"
        "let bin = '';"
        "const chunk = 0x8000;"
        "for (let i = 0; i < buf.length; i += chunk) {"
        "  bin += String.fromCharCode.apply(null, buf.subarray(i, i + chunk));"
        "}"
        "return { name: f.name, size: f.size, b64: btoa(bin) };"
    )
    res = run_lceda_cli(["invoke", "--session", session_id, "--timeout", "90000", "--code", js], timeout=105)
    val = res.get("value") or {}
    out_path.write_bytes(base64.b64decode(val["b64"]))
    return {"name": val.get("name"), "size": val.get("size")}


def resolve_cloud_project(query: str) -> tuple[str, str, str]:
    session_id, sessions = get_online_session_id()
    q = query.strip()
    ql = q.lower()

    # Fast path 1: direct 32-hex project UUID -> skip listing all cloud projects
    if HEX_UUID32_RE.match(q):
        return session_id, q, q

    # Fast path 2: match an already-open alive editor window title -> 1 local RPC
    alive = [s for s in sessions if s.get("status") == "alive" and s.get("title")]
    def _win_name(sess: dict[str, Any]) -> str:
        return str(sess.get("title") or "").split("|", 1)[0].strip()

    win_exact = [s for s in alive if _win_name(s).lower() == ql]
    win_candidates = win_exact if len(win_exact) == 1 else [s for s in alive if ql in _win_name(s).lower()]
    if len(win_candidates) == 1:
        picked_sid = str(win_candidates[0]["sessionId"])
        cur_proj = get_session_current_project(picked_sid)
        if cur_proj and cur_proj.get("uuid"):
            return picked_sid, cur_proj["uuid"], cur_proj.get("name") or _win_name(win_candidates[0])

    # Fallback: concurrent cloud project catalog lookup
    projects = list_cloud_projects(session_id)
    exact = [p for p in projects if p.get("uuid", "").lower() == ql or p.get("name", "").lower() == ql]
    if len(exact) == 1:
        return session_id, exact[0]["uuid"], exact[0].get("name") or exact[0]["uuid"]
    partial = [p for p in projects if ql in p.get("name", "").lower() or ql in p.get("uuid", "").lower()]
    if len(partial) == 1:
        return session_id, partial[0]["uuid"], partial[0].get("name") or partial[0]["uuid"]
    if len(partial) > 1:
        choices = ", ".join(f"{p.get('name')} ({p.get('uuid')})" for p in partial[:8])
        raise RuntimeError(f"云端工程名 '{query}' 匹配到多个工程，请指定完整名称或 UUID: {choices}")
    avail = ", ".join(f"{p.get('name')} ({p.get('uuid')})" for p in projects[:10])
    raise RuntimeError(f"未找到名为 '{query}' 的云端工程。当前可用工程: {avail}")


# ---------- EasyEDA Pro V2/V3 Line-Stream Parser (Replay-Safe) ----------


class Section:
    __slots__ = ("doc_type", "uuid", "header", "records", "source_file")

    def __init__(self, doc_type: str, uuid: str, header: dict[str, Any], source_file: str) -> None:
        self.doc_type = doc_type
        self.uuid = uuid
        self.header = header
        self.source_file = source_file
        # Live state map: (record_type, record_id) -> parsed body dict
        self.records: dict[tuple[str, str], dict[str, Any]] = {}

    def apply_record(self, rtype: str, rid: str, body: dict[str, Any] | None) -> None:
        key = (rtype, rid)
        if body is None:
            self.records.pop(key, None)
        else:
            self.records[key] = body

    def by_type(self, rtype: str) -> list[tuple[str, dict[str, Any]]]:
        return [(rid, body) for (t, rid), body in self.records.items() if t == rtype]

    def meta(self) -> dict[str, Any]:
        for (t, _), body in self.records.items():
            if t == "META":
                return body
        return {}


def parse_epru_text(text: str, source_file: str, sections: list[Section]) -> None:
    cur: Section | None = None
    for line in text.splitlines():
        if "||" not in line:
            continue
        h_s, b_s = line.split("||", 1)
        try:
            hm = json.loads(h_s)
        except Exception:
            continue
        rtype = str(hm.get("type") or "")
        rid = str(hm.get("id") or "")
        b_clean = b_s.strip().rstrip("|").strip()

        if rtype == "DOCHEAD":
            if not b_clean:
                cur = None
                continue
            try:
                body, _ = JSON_DEC.raw_decode(b_clean, 0)
            except Exception:
                cur = None
                continue
            dt = str(body.get("docType") or "")
            uid = str(body.get("uuid") or "")
            cur = Section(dt, uid, body, source_file)
            sections.append(cur)
            continue

        if cur is None:
            continue

        if not b_clean or b_clean == "null":
            cur.apply_record(rtype, rid, None)
            continue

        try:
            body, _ = JSON_DEC.raw_decode(b_clean, 0)
        except Exception:
            continue
        if isinstance(body, dict):
            cur.apply_record(rtype, rid, body)


def load_project_sections(source_path: Path) -> tuple[dict[str, Any], list[Section]]:
    project_meta: dict[str, Any] = {"source": str(source_path), "title": source_path.stem}
    sections: list[Section] = []

    if source_path.is_dir():
        eprj_files = list(source_path.glob("*.eprj3"))
        if eprj_files:
            try:
                pj = json.loads(eprj_files[0].read_text(encoding="utf-8", errors="replace"))
                project_meta["title"] = pj.get("name") or pj.get("title") or source_path.name
            except Exception:
                pass
        for ext in ("*.epcb2", "*.esch2", "*.epru"):
            for fp in sorted(source_path.rglob(ext)):
                parse_epru_text(fp.read_text(encoding="utf-8", errors="replace"), str(fp), sections)
        return project_meta, sections

    suffix = source_path.suffix.lower()
    if suffix == ".eprj3":
        return load_project_sections(source_path.parent)

    if suffix in (".epro2", ".epro", ".zip"):
        with zipfile.ZipFile(source_path) as zf:
            for meta_name in ("project2.json", "project.json"):
                if meta_name in zf.namelist():
                    try:
                        pj = json.loads(zf.read(meta_name).decode("utf-8", errors="replace"))
                        project_meta["title"] = pj.get("title") or pj.get("name") or project_meta["title"]
                        project_meta["uuid"] = pj.get("uuid")
                        project_meta["editorVersion"] = pj.get("editorVersion")
                    except Exception:
                        pass
                    break
            epru_names = [n for n in zf.namelist() if n.lower().endswith((".epru", ".epcb2", ".esch2"))]
            if not epru_names:
                raise RuntimeError(f"压缩包中未找到 .epru/.epcb2/.esch2 文件: {source_path}")
            for name in epru_names:
                raw = zf.read(name).decode("utf-8", errors="replace")
                parse_epru_text(raw, name, sections)
        return project_meta, sections

    if suffix in (".epru", ".epcb2", ".esch2"):
        parse_epru_text(source_path.read_text(encoding="utf-8", errors="replace"), str(source_path), sections)
        return project_meta, sections

    raise RuntimeError(f"不支持的文件类型: {source_path}")


# ---------- Geometry Helpers ----------


def transform_pt_mm(
    px: float, py: float, cx: float, cy: float, ang_deg: float, mirrored: bool
) -> tuple[float, float]:
    if mirrored:
        px = -px
    rad = math.radians(ang_deg or 0.0)
    rx = px * math.cos(rad) - py * math.sin(rad)
    ry = px * math.sin(rad) + py * math.cos(rad)
    return (cx + rx) * MIL_TO_MM, (cy + ry) * MIL_TO_MM


def transform_pad_bbox_mm(
    px: float,
    py: float,
    pw: float,
    ph: float,
    pad_ang: float,
    cx: float,
    cy: float,
    comp_ang: float,
    mirrored: bool,
) -> tuple[float, float, float, float]:
    gx, gy = transform_pt_mm(px, py, cx, cy, comp_ang, mirrored)
    tot_ang = math.radians((comp_ang or 0.0) + (pad_ang or 0.0))
    c = abs(math.cos(tot_ang))
    s = abs(math.sin(tot_ang))
    bw = (pw * c + ph * s) * MIL_TO_MM
    bh = (pw * s + ph * c) * MIL_TO_MM
    return gx, gy, bw, bh


def parse_outline_points_mm(path_arr: list[Any]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    i = 0
    n = len(path_arr)
    while i < n:
        cur = path_arr[i]
        if isinstance(cur, (int, float)) and i + 1 < n and isinstance(path_arr[i + 1], (int, float)):
            pts.append((float(cur) * MIL_TO_MM, float(path_arr[i + 1]) * MIL_TO_MM))
            i += 2
        elif cur == "ARC":
            i += 2  # skip 'ARC' and sweep angle
        else:
            i += 1
    return pts


def designator_sort_key(des: str) -> tuple[str, int, str]:
    prefix = "".join(ch for ch in des if ch.isalpha())
    digits = "".join(ch for ch in des if ch.isdigit())
    return (prefix, int(digits) if digits else 0, des)


def pin_sort_key(pin: str) -> tuple[int, int, str]:
    return (0, int(pin), "") if pin.isdigit() else (1, 0, pin)


# ---------- Core Auditor ----------


def build_symbol_pin_map(sections: list[Section]) -> dict[str, dict[str, str]]:
    sym_pins: dict[str, dict[str, str]] = {}
    for sec in sections:
        if sec.doc_type != "SYMBOL":
            continue
        pin_attrs: dict[str, dict[str, Any]] = collections.defaultdict(dict)
        for _, body in sec.by_type("ATTR"):
            pid = body.get("parentId")
            if pid:
                pin_attrs[str(pid)][str(body.get("key") or "")] = body.get("value")
        pmap: dict[str, str] = {}
        for attrs in pin_attrs.values():
            if "Pin Number" in attrs:
                pmap[str(attrs["Pin Number"])] = str(attrs.get("Pin Name") or "")
        sym_pins[sec.uuid] = pmap
    return sym_pins


def build_device_map(sections: list[Section]) -> dict[str, dict[str, Any]]:
    devs: dict[str, dict[str, Any]] = {}
    for sec in sections:
        if sec.doc_type != "DEVICE":
            continue
        meta = sec.meta()
        if meta:
            devs[sec.uuid] = meta
    return devs


def build_footprint_map(sections: list[Section]) -> dict[str, Section]:
    fps: dict[str, Section] = {}
    for sec in sections:
        if sec.doc_type == "FOOTPRINT":
            fps[sec.uuid] = sec
    return fps


def collect_boards(sections: list[Section]) -> list[dict[str, Any]]:
    boards_by_uuid: dict[str, dict[str, Any]] = {}
    for sec in sections:
        if sec.doc_type == "BOARD":
            meta = sec.meta()
            boards_by_uuid[sec.uuid] = {
                "board_uuid": sec.uuid,
                "board_title": str(meta.get("title") or sec.uuid),
                "pcb": None,
                "sch": None,
                "sch_pages": [],
                "update_time": int(sec.header.get("updateTime") or 0),
            }

    sch_to_board: dict[str, str] = {}
    orphan_pcbs: list[Section] = []
    orphan_sch_pages: list[Section] = []

    for sec in sections:
        if sec.doc_type == "SCH":
            meta = sec.meta()
            b_uid = str(meta.get("board") or "")
            if b_uid and b_uid in boards_by_uuid:
                boards_by_uuid[b_uid]["sch"] = sec
                sch_to_board[sec.uuid] = b_uid
        elif sec.doc_type == "PCB":
            meta = sec.meta()
            b_uid = str(meta.get("board") or "")
            if b_uid and b_uid in boards_by_uuid:
                boards_by_uuid[b_uid]["pcb"] = sec
                boards_by_uuid[b_uid]["update_time"] = max(
                    boards_by_uuid[b_uid]["update_time"], int(sec.header.get("updateTime") or 0)
                )
            else:
                orphan_pcbs.append(sec)

    for sec in sections:
        if sec.doc_type == "SCH_PAGE":
            meta = sec.meta()
            parent_sch = str(meta.get("parent") or meta.get("schematic") or "")
            b_uid = sch_to_board.get(parent_sch)
            if not b_uid:
                # Fallback: inspect META string for any known SCH UUID
                meta_str = json.dumps(meta, ensure_ascii=False)
                for suid, bu in sch_to_board.items():
                    if suid in meta_str:
                        b_uid = bu
                        break
            if b_uid and b_uid in boards_by_uuid:
                boards_by_uuid[b_uid]["sch_pages"].append(sec)
                boards_by_uuid[b_uid]["update_time"] = max(
                    boards_by_uuid[b_uid]["update_time"], int(sec.header.get("updateTime") or 0)
                )
            else:
                orphan_sch_pages.append(sec)

    # Handle .eprj3 directories or standalone .epcb2/.esch2 where BOARD sections may not exist
    if not boards_by_uuid and (orphan_pcbs or orphan_sch_pages):
        grouped: dict[str, dict[str, Any]] = {}
        for psec in orphan_pcbs:
            title = str(psec.meta().get("title") or Path(psec.source_file).stem)
            grouped[title] = {
                "board_uuid": psec.uuid,
                "board_title": title,
                "pcb": psec,
                "sch": None,
                "sch_pages": [],
                "update_time": int(psec.header.get("updateTime") or 0),
            }
        for ssec in orphan_sch_pages:
            parent_name = Path(ssec.source_file).parent.name
            if parent_name in grouped:
                grouped[parent_name]["sch_pages"].append(ssec)
            else:
                key = str(ssec.meta().get("title") or parent_name or ssec.uuid)
                entry = grouped.setdefault(
                    key,
                    {
                        "board_uuid": ssec.uuid,
                        "board_title": key,
                        "pcb": None,
                        "sch": None,
                        "sch_pages": [],
                        "update_time": int(ssec.header.get("updateTime") or 0),
                    },
                )
                entry["sch_pages"].append(ssec)
        return list(grouped.values())

    # Attach orphan PCBs (if any PCB lacked META.board)
    for psec in orphan_pcbs:
        title = str(psec.meta().get("title") or psec.uuid)
        boards_by_uuid[psec.uuid] = {
            "board_uuid": psec.uuid,
            "board_title": title,
            "pcb": psec,
            "sch": None,
            "sch_pages": [],
            "update_time": int(psec.header.get("updateTime") or 0),
        }

    return list(boards_by_uuid.values())


def audit_board(
    board: dict[str, Any],
    sym_pins: dict[str, dict[str, str]],
    dev_map: dict[str, dict[str, Any]],
    fp_map: dict[str, Section],
    clearance_mm: float = 0.25,
    edge_mm: float = 1.0,
) -> dict[str, Any]:
    pcb_sec: Section | None = board.get("pcb")
    sch_pages: list[Section] = board.get("sch_pages") or []

    # 1. Collect schematic attributes per designator across all SCH_PAGEs
    sch_by_des: dict[str, dict[str, Any]] = {}
    sch_comp_count = 0
    for page in sch_pages:
        page_comps = dict(page.by_type("COMPONENT"))
        page_attrs: dict[str, dict[str, Any]] = collections.defaultdict(dict)
        for _, ab in page.by_type("ATTR"):
            pid = ab.get("parentId")
            if pid:
                page_attrs[str(pid)][str(ab.get("key") or "")] = ab.get("value")
        for cid, cb in page_comps.items():
            attrs = page_attrs.get(cid, {})
            des = str(attrs.get("Designator") or "").strip()
            if not des or des.startswith("GND") or des.startswith("VCC"):
                continue
            sch_comp_count += 1
            merged = dict(attrs)
            merged["_sch_page"] = str(page.meta().get("title") or page.uuid)
            merged["_comp_type"] = cb.get("componentType")
            sch_by_des[des] = merged

    result: dict[str, Any] = {
        "board_title": board["board_title"],
        "board_uuid": board["board_uuid"],
        "pcb_title": str(pcb_sec.meta().get("title") or pcb_sec.uuid) if pcb_sec else None,
        "pcb_uuid": pcb_sec.uuid if pcb_sec else None,
        "sch_page_count": len(sch_pages),
        "sch_comp_count": sch_comp_count,
        "copper_layers": [],
        "board_outline_mm": None,
        "routing": {"tracks": 0, "tracks_by_layer": {}, "vias": 0, "vias_by_net": {}, "pours": []},
        "nets": {"total": 0, "named": [], "dangling_named": []},
        "components": [],
        "warnings": {
            "out_of_outline_pads": [],
            "near_edge_pads": [],
            "copper_clearances": [],
            "via_in_pad": [],
            "opposite_side_overlaps": [],
            "inherited_default_values": [],
            "unbound_devices": [],
            "sch_pcb_des_mismatch": {"only_in_sch": [], "only_in_pcb": []},
        },
    }

    if not pcb_sec:
        # Schematic-only summary
        for des in sorted(sch_by_des, key=designator_sort_key):
            sd = sch_by_des[des]
            dev_id = str(sd.get("Device") or "")
            dmeta = dev_map.get(dev_id, {})
            dattrs = dmeta.get("attributes") or {}
            dtitle = str(dmeta.get("title") or "")
            eff_val = str(
                sd.get("Value")
                or dattrs.get("Value")
                or dattrs.get("Resistance")
                or dattrs.get("Capacitance")
                or ""
            )
            result["components"].append(
                {
                    "des": des,
                    "layer": "SCH",
                    "x_mm": None,
                    "y_mm": None,
                    "angle": None,
                    "value": eff_val,
                    "mpn": str(sd.get("Manufacturer Part") or dattrs.get("Manufacturer Part") or dtitle),
                    "spn": str(sd.get("Supplier Part") or dattrs.get("Supplier Part") or ""),
                    "pins": {},
                    "flags": [],
                }
            )
        return result

    # 2. Copper layers
    for rid, lb in pcb_sec.by_type("LAYER"):
        if not lb.get("use"):
            continue
        lt = str(lb.get("layerType") or "")
        lname = str(lb.get("layerName") or "")
        if lt in ("TOP", "BOTTOM", "INNER", "SIGNAL", "PLANE", "INNER_1", "INNER_2") or any(
            k in lname for k in ("Top Layer", "Bottom Layer", "Inner")
        ):
            if not any(skip in lname for skip in ("Silk", "Solder", "Paste", "Assembly", "3D")):
                result["copper_layers"].append({"id": lb.get("layerId") or rid, "name": lname, "type": lt})

    # 3. Board outline
    outline_pts: list[tuple[float, float]] = []
    for _, pb in pcb_sec.by_type("POLY"):
        if pb.get("layerId") == 11 or pb.get("polyType") == "BOARD_OUTLINE":
            pts = parse_outline_points_mm(pb.get("path") or [])
            outline_pts.extend(pts)
    if outline_pts:
        xs = [p[0] for p in outline_pts]
        ys = [p[1] for p in outline_pts]
        bxmin, bxmax = min(xs), max(xs)
        bymin, bymax = min(ys), max(ys)
        result["board_outline_mm"] = {
            "x": [round(bxmin, 2), round(bxmax, 2)],
            "y": [round(bymin, 2), round(bymax, 2)],
            "width_mm": round(bxmax - bxmin, 2),
            "height_mm": round(bymax - bymin, 2),
            "vertex_count": len(outline_pts),
        }
    else:
        bxmin = bxmax = bymin = bymax = None

    # 4. Routing, vias, pours, nets
    tracks = pcb_sec.by_type("LINE")
    vias = pcb_sec.by_type("VIA")
    pours = pcb_sec.by_type("POUR")
    raw_nets = []
    for rid, _ in pcb_sec.by_type("NET"):
        try:
            arr = json.loads(rid)
            if isinstance(arr, list) and len(arr) >= 2:
                raw_nets.append(str(arr[1]))
        except Exception:
            raw_nets.append(rid)
    named_nets = sorted({n for n in raw_nets if n and not n.startswith("$")})
    result["nets"]["total"] = len({n for n in raw_nets if n})
    result["nets"]["named"] = named_nets

    tracks_by_layer = collections.Counter(str(tb.get("layerId")) for _, tb in tracks)
    vias_by_net = collections.Counter(str(vb.get("netName") or "(unassigned)") for _, vb in vias)
    result["routing"]["tracks"] = len(tracks)
    result["routing"]["tracks_by_layer"] = dict(tracks_by_layer)
    result["routing"]["vias"] = len(vias)
    result["routing"]["vias_by_net"] = dict(vias_by_net.most_common(15))
    for _, pb in pours:
        result["routing"]["pours"].append(
            {
                "name": pb.get("name"),
                "layer": pb.get("layerId"),
                "net": pb.get("netName"),
            }
        )

    # 5. Components, attributes, pin-by-pin netlist, and copper objects
    pcb_comps = dict(pcb_sec.by_type("COMPONENT"))
    pcb_attrs: dict[str, dict[str, Any]] = collections.defaultdict(dict)
    for _, ab in pcb_sec.by_type("ATTR"):
        pid = ab.get("parentId")
        if pid:
            pcb_attrs[str(pid)][str(ab.get("key") or "")] = ab.get("value")

    pcb_pad_nets: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for rid, pnb in pcb_sec.by_type("PAD_NET"):
        try:
            arr = json.loads(rid)
            if isinstance(arr, list) and len(arr) >= 3:
                pcb_pad_nets[str(arr[1])][str(arr[2])] = str(pnb.get("padNet") or "")
        except Exception:
            pass

    net_pin_refs: dict[str, list[str]] = collections.defaultdict(list)
    # Copper objects for geometry check: (des, kind, pin, layers_set, net, x0, x1, y0, y1)
    copper_objs: list[tuple[str, str, str, set[int], str, float, float, float, float]] = []
    comp_bboxes: list[tuple[str, str, float, float, float, float]] = []
    pcb_designators: set[str] = set()

    sorted_cids = sorted(pcb_comps.keys(), key=lambda c: designator_sort_key(str(pcb_attrs[c].get("Designator") or "")))
    for cid in sorted_cids:
        cb = pcb_comps[cid]
        pattrs = pcb_attrs[cid]
        des = str(pattrs.get("Designator") or cid)
        pcb_designators.add(des)
        sd = sch_by_des.get(des, {})

        dev_id = str(pattrs.get("Device") or sd.get("Device") or "")
        dmeta = dev_map.get(dev_id, {})
        dattrs = dmeta.get("attributes") or {}
        dtitle = str(dmeta.get("title") or "")

        sym_id = str(sd.get("Symbol") or dattrs.get("Symbol") or "")
        pmap = sym_pins.get(sym_id, {})
        fp_id = str(pattrs.get("Footprint") or dattrs.get("Footprint") or "")

        sch_val = sd.get("Value")
        pcb_val = pattrs.get("Value")
        dev_val = dattrs.get("Value") or dattrs.get("Resistance") or dattrs.get("Capacitance")
        eff_val = str(sch_val or pcb_val or dev_val or "")
        mpn = str(sd.get("Manufacturer Part") or dattrs.get("Manufacturer Part") or dtitle)
        spn = str(sd.get("Supplier Part") or dattrs.get("Supplier Part") or "")

        flags: list[str] = []
        if not dev_id and not mpn:
            flags.append("UNBOUND_DEVICE")
            result["warnings"]["unbound_devices"].append(des)
        if not sch_val and dev_val and GENERIC_VALUE_DEVICE_RE.match(dtitle):
            flags.append("INHERITED_DEFAULT")
            result["warnings"]["inherited_default_values"].append(
                {"des": des, "value": eff_val, "device": dtitle}
            )

        cx = float(cb.get("x") or 0.0)
        cy = float(cb.get("y") or 0.0)
        ang = float(cb.get("angle") or 0.0)
        lay_id = int(cb.get("layerId") or 1)
        mir = lay_id == 2
        lay_str = "TOP" if lay_id == 1 else ("BOT" if lay_id == 2 else f"L{lay_id}")

        # Build clean pin-by-pin netlist (skip 16-char internal hex via IDs in footprints)
        raw_pns = pcb_pad_nets.get(cid, {})
        real_pins: dict[str, str] = {}
        for pnum in sorted(raw_pns.keys(), key=pin_sort_key):
            if len(pnum) >= 12 and all(ch in "0123456789abcdefABCDEF" for ch in pnum):
                continue
            net = raw_pns[pnum]
            pname = pmap.get(pnum, "")
            label = f"{pnum}({pname})" if pname and pname != pnum else pnum
            real_pins[label] = net or "NC"
            if net:
                net_pin_refs[net].append(f"{des}.{label}")

        # Footprint geometry
        fp_sec = fp_map.get(fp_id)
        pad_xs: list[float] = []
        pad_ys: list[float] = []
        if fp_sec:
            fp_pads = fp_sec.by_type("PAD")
            fp_vias = fp_sec.by_type("VIA")
            if len(fp_vias) >= 6:
                result["warnings"]["via_in_pad"].append(
                    {
                        "des": des,
                        "via_count": len(fp_vias),
                        "note": "封装焊盘内含密集过孔，回流焊易吸锡虚焊，建议下单选塞孔/盖油",
                    }
                )
            for _, p in fp_pads:
                dp = p.get("defaultPad") or {}
                pw = float(dp.get("width") or 0.0)
                ph = float(dp.get("height") or 0.0)
                if pw <= 0 or ph <= 0:
                    continue
                gx, gy, bw, bh = transform_pad_bbox_mm(
                    float(p.get("centerX") or 0.0),
                    float(p.get("centerY") or 0.0),
                    pw,
                    ph,
                    float(p.get("padAngle") or 0.0),
                    cx,
                    cy,
                    ang,
                    mir,
                )
                pl = int(p.get("layerId") or 1)
                if pl == 12:
                    lset = {1, 2}
                else:
                    if mir and pl == 1:
                        pl = 2
                    elif mir and pl == 2:
                        pl = 1
                    lset = {pl}
                pnum = str(p.get("num") or "")
                x0, x1, y0, y1 = gx - bw / 2.0, gx + bw / 2.0, gy - bh / 2.0, gy + bh / 2.0
                pad_xs.extend([x0, x1])
                pad_ys.extend([y0, y1])
                copper_objs.append((des, "PAD", pnum, lset, raw_pns.get(pnum, ""), x0, x1, y0, y1))

                if bxmin is not None and bxmax is not None and bymin is not None and bymax is not None:
                    d_left = x0 - bxmin
                    d_right = bxmax - x1
                    d_top = bymax - y1
                    d_bot = y0 - bymin
                    dmin = min(d_left, d_right, d_top, d_bot)
                    edge_name = ["LEFT", "RIGHT", "TOP", "BOT"][[d_left, d_right, d_top, d_bot].index(dmin)]
                    if dmin < 0.0:
                        result["warnings"]["out_of_outline_pads"].append(
                            {"des": des, "pin": pnum, "edge": edge_name, "dist_mm": round(dmin, 2)}
                        )
                    elif dmin < edge_mm:
                        result["warnings"]["near_edge_pads"].append(
                            {"des": des, "pin": pnum, "edge": edge_name, "dist_mm": round(dmin, 2)}
                        )

            for _, v in fp_vias:
                gx, gy = transform_pt_mm(
                    float(v.get("centerX") or 0.0),
                    float(v.get("centerY") or 0.0),
                    cx,
                    cy,
                    ang,
                    mir,
                )
                r = float(v.get("viaDiameter") or 0.0) * MIL_TO_MM / 2.0
                if r > 0:
                    copper_objs.append((des, "FP_VIA", "via", {1, 2}, "", gx - r, gx + r, gy - r, gy + r))

        if pad_xs and pad_ys:
            comp_bboxes.append((des, lay_str, min(pad_xs), max(pad_xs), min(pad_ys), max(pad_ys)))

        result["components"].append(
            {
                "des": des,
                "layer": lay_str,
                "x_mm": round(cx * MIL_TO_MM, 2),
                "y_mm": round(cy * MIL_TO_MM, 2),
                "angle": round(ang, 1),
                "value": eff_val,
                "mpn": mpn,
                "spn": spn,
                "pins": real_pins,
                "flags": flags,
            }
        )

    # 6. Dangling named nets (connected to only 1 pin)
    for net in named_nets:
        refs = net_pin_refs.get(net, [])
        if len(refs) == 1:
            result["nets"]["dangling_named"].append({"net": net, "pin": refs[0]})

    # 7. SCH vs PCB designator diff (only when SCH pages exist)
    if sch_by_des:
        sch_des = set(sch_by_des.keys())
        result["warnings"]["sch_pcb_des_mismatch"]["only_in_sch"] = sorted(
            sch_des - pcb_designators, key=designator_sort_key
        )
        result["warnings"]["sch_pcb_des_mismatch"]["only_in_pcb"] = sorted(
            pcb_designators - sch_des, key=designator_sort_key
        )

    # 8. Exhaustive copper-to-copper clearance check across different components
    n_objs = len(copper_objs)
    hits = []
    for i in range(n_objs):
        a = copper_objs[i]
        for j in range(i + 1, n_objs):
            b = copper_objs[j]
            if a[0] == b[0]:
                continue
            common_layers = a[3] & b[3]
            if not common_layers:
                continue
            dx = max(b[5] - a[6], a[5] - b[6], 0.0)
            dy = max(b[7] - a[8], a[7] - b[8], 0.0)
            dist = math.hypot(dx, dy)
            if dist < clearance_mm:
                hits.append(
                    {
                        "dist_mm": round(dist, 3),
                        "a": f"{a[0]}.{a[2]}({a[1]},{a[4] or 'NC'})",
                        "b": f"{b[0]}.{b[2]}({b[1]},{b[4] or 'NC'})",
                        "layers": sorted(common_layers),
                    }
                )
    hits.sort(key=lambda h: h["dist_mm"])
    result["warnings"]["copper_clearances"] = hits[:40]

    # 9. Opposite-side spatial bbox overlap summary (TOP vs BOT)
    top_boxes = [b for b in comp_bboxes if b[1] == "TOP"]
    bot_boxes = [b for b in comp_bboxes if b[1] == "BOT"]
    for tdes, _, tx0, tx1, ty0, ty1 in top_boxes:
        for bdes, _, bx0, bx1, by0, by1 in bot_boxes:
            if tx0 < bx1 and bx0 < tx1 and ty0 < by1 and by0 < ty1:
                result["warnings"]["opposite_side_overlaps"].append({"top": tdes, "bottom": bdes})

    return result


def filter_components(components: list[dict[str, Any]], filter_expr: str | None) -> list[dict[str, Any]]:
    if not filter_expr or not filter_expr.strip():
        return components
    terms = [t.strip().lower() for t in re.split(r"[,;\s]+", filter_expr.strip()) if t.strip()]
    if not terms:
        return components
    matched: list[dict[str, Any]] = []
    for c in components:
        hay_parts = [
            str(c.get("des") or ""),
            str(c.get("value") or ""),
            str(c.get("mpn") or ""),
            str(c.get("spn") or ""),
            " ".join(c.get("flags") or []),
            " ".join(f"{k}={v}" for k, v in (c.get("pins") or {}).items()),
        ]
        hay = " ".join(hay_parts).lower()
        if any(term in hay for term in terms):
            matched.append(c)
    return matched


def build_report_cache_path(project_meta: dict[str, Any], audited: list[dict[str, Any]]) -> Path:
    raw_proj = str(project_meta.get("title") or "lceda_project")
    raw_board = "_".join(str(r.get("board_title") or "board") for r in audited[:3]) or "all"
    slug = re.sub(r'[<>:"/\\|?*\s]+', "_", f"{raw_proj}__{raw_board}").strip("_")[:96] or "report"
    out_dir = Path(tempfile.gettempdir()) / "pi_lceda_audit_reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{slug}.md"


def format_markdown(
    project_meta: dict[str, Any],
    all_boards: list[dict[str, Any]],
    audited: list[dict[str, Any]],
    filter_expr: str | None = None,
    report_note: str | None = None,
) -> str:
    out: list[str] = []
    out.append(f"# LCEDA 完整工程审计报告：{project_meta.get('title') or '未命名工程'}")
    out.append(f"- 来源：`{project_meta.get('source')}`")
    if report_note:
        out.append(f"- 完整报告落盘：{report_note}")
    if project_meta.get("editorVersion"):
        out.append(f"- 编辑器版本：`{project_meta['editorVersion']}`")
    out.append(f"- 工程内板子总数：{len(all_boards)}（本次完整审计：{len(audited)} 块）")
    if len(audited) < len(all_boards):
        out.append("  - 提示：如需审计其他板子，可传 `board=\"板子名\"` 或 `board=\"ALL\"`。")
    for b in all_boards:
        pcb = b.get("pcb")
        pcb_name = str(pcb.meta().get("title") or pcb.uuid) if pcb else "(无PCB)"
        out.append(
            f"  - `{b['board_title']}` (BOARD `{b['board_uuid']}`) | PCB: `{pcb_name}` | 原理图页数: {len(b.get('sch_pages') or [])}"
        )

    for rep in audited:
        out.append("")
        out.append(f"---")
        out.append(f"## 板子：`{rep['board_title']}` (PCB: `{rep['pcb_title'] or '无'}`)")

        layers_str = ", ".join(f"{l['name']}({l['type']})" for l in rep["copper_layers"]) or "无"
        out.append(f"- **叠层（铜箔层）**：{len(rep['copper_layers'])} 层 — {layers_str}")
        bo = rep["board_outline_mm"]
        if bo:
            out.append(
                f"- **精确板框**：`{bo['width_mm']} mm × {bo['height_mm']} mm`（X={bo['x']} mm, Y={bo['y']} mm, 顶点数={bo['vertex_count']}）"
            )
        rt = rep["routing"]
        out.append(
            f"- **布线与铺铜现状**：走线 `{rt['tracks']}` 段（按层: `{rt['tracks_by_layer']}`）| 独立过孔 `{rt['vias']}` 个 | 铺铜 `{len(rt['pours'])}` 块"
        )
        if rt["pours"]:
            by_layer: dict[str, list[str]] = collections.defaultdict(list)
            for p in rt["pours"]:
                by_layer[f"L{p['layer']}"].append(str(p["net"] or "(no-net)"))
            pour_desc = " | ".join(
                f"{lay}({len(nets)}): {', '.join(nets[:8])}{'...' if len(nets) > 8 else ''}"
                for lay, nets in sorted(by_layer.items())
            )
            out.append(f"  - 铺铜分布：{pour_desc}")
        out.append(
            f"- **网络统计**：共 `{rep['nets']['total']}` 个网络，具名网络 `{len(rep['nets']['named'])}` 个：`{', '.join(rep['nets']['named'])}`"
        )
        if rep["nets"]["dangling_named"]:
            d_str = ", ".join(f"{d['net']}({d['pin']})" for d in rep["nets"]["dangling_named"])
            out.append(f"- **⚠️ 单端悬空具名网络**：{d_str}")

        # Automated geometry & BOM warnings
        w = rep["warnings"]
        out.append("")
        out.append("### 自动核查结果（精确坐标与 BOM 属性）")
        out.append(f"- 焊盘超出板框：`{len(w['out_of_outline_pads'])}` 处" + (f" → `{w['out_of_outline_pads'][:10]}`" if w["out_of_outline_pads"] else "（无）"))
        out.append(f"- 焊盘距板边过近：`{len(w['near_edge_pads'])}` 处" + (f" → `{w['near_edge_pads'][:10]}`" if w["near_edge_pads"] else "（无）"))
        out.append(f"- 异器件铜皮间距告警：`{len(w['copper_clearances'])}` 处" + (f" → `{w['copper_clearances'][:10]}`" if w["copper_clearances"] else "（无）"))
        if w["via_in_pad"]:
            out.append(f"- 焊盘内密集过孔（Via-in-Pad）：`{w['via_in_pad']}`")
        if w["opposite_side_overlaps"]:
            pairs = ", ".join(f"{p['top']}(TOP)↔{p['bottom']}(BOT)" for p in w["opposite_side_overlaps"][:15])
            out.append(f"- 正反面投影重叠器件：{pairs}")
        if w["unbound_devices"]:
            out.append(f"- 未绑定器件库/型号：`{', '.join(w['unbound_devices'])}`")
        if w["inherited_default_values"]:
            inh = ", ".join(f"{x['des']}={x['value']}({x['device']})" for x in w["inherited_default_values"])
            out.append(f"- 继承通用库默认阻容值（原理图未覆写 Value）：{inh}")
        mis = w["sch_pcb_des_mismatch"]
        if mis["only_in_sch"] or mis["only_in_pcb"]:
            out.append(f"- ⚠️ 原理图与 PCB 位号不一致：仅原理图={mis['only_in_sch']}，仅PCB={mis['only_in_pcb']}")

        # Complete component + pin-by-pin netlist (or filtered view when --filter is set)
        out.append("")
        all_comps = rep["components"]
        shown_comps = filter_components(all_comps, filter_expr)
        if filter_expr and filter_expr.strip():
            out.append(
                f"### 过滤后的器件属性与逐脚网表（命中 {len(shown_comps)} / {len(all_comps)} 个器件，条件=`{filter_expr.strip()}`）"
            )
        else:
            out.append(f"### 全部器件真实属性与逐脚网表（共 {len(all_comps)} 个器件，100% 完整）")
        for c in shown_comps:
            pos = f"({c['x_mm']},{c['y_mm']})mm @{c['angle']}°" if c["x_mm"] is not None else "SCH-ONLY"
            flag_txt = f" [{' '.join(c['flags'])}]" if c["flags"] else ""
            pins_txt = ", ".join(f"{k}={v}" for k, v in c["pins"].items()) if c["pins"] else "(无焊盘网表)"
            out.append(
                f"- **{c['des']}** [{c['layer']} {pos}] val=`{c['value']}` mpn=`{c['mpn']}` spn=`{c['spn']}`{flag_txt} | {pins_txt}"
            )

    return "\n".join(out)


def select_boards(all_boards: list[dict[str, Any]], board_query: str | None) -> list[dict[str, Any]]:
    if not all_boards:
        return []
    if not board_query:
        if len(all_boards) <= 2:
            return all_boards
        # Default to most recently updated board (and overview lists all others)
        latest = max(all_boards, key=lambda b: b.get("update_time", 0))
        return [latest]
    q = board_query.strip()
    if q.upper() == "ALL":
        return all_boards
    ql = q.lower()
    matched = []
    for b in all_boards:
        pcb = b.get("pcb")
        sch = b.get("sch")
        candidates = [
            b.get("board_title", ""),
            b.get("board_uuid", ""),
            str(pcb.meta().get("title") or "") if pcb else "",
            pcb.uuid if pcb else "",
            str(sch.meta().get("title") or "") if sch else "",
            sch.uuid if sch else "",
        ]
        if any(ql == c.lower() for c in candidates if c):
            matched.append(b)
    if matched:
        return matched
    for b in all_boards:
        pcb = b.get("pcb")
        sch = b.get("sch")
        hay = " ".join(
            [
                b.get("board_title", ""),
                b.get("board_uuid", ""),
                str(pcb.meta().get("title") or "") if pcb else "",
                str(sch.meta().get("title") or "") if sch else "",
            ]
        ).lower()
        if ql in hay:
            matched.append(b)
    if matched:
        return matched
    avail = ", ".join(b["board_title"] for b in all_boards)
    raise RuntimeError(f"未找到匹配的板子 '{board_query}'。该工程包含板子: {avail}")


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Full schematic + PCB auditor for JLCEDA Pro projects")
    parser.add_argument("--source", help="Local .epro2/.eprj3/.epru/.epcb2/.esch2 path OR cloud project name/UUID")
    parser.add_argument("--board", help="Target board title/UUID, or 'ALL' (default: all if <=2 boards, else latest)")
    parser.add_argument("--list", action="store_true", help="List active lceda-pro sessions and cloud projects")
    parser.add_argument("--clearance-mm", type=float, default=0.25, help="Copper clearance threshold in mm")
    parser.add_argument("--edge-mm", type=float, default=1.0, help="Board-edge proximity threshold in mm")
    parser.add_argument("--filter", help="Optional comma-separated keywords to filter printed components (des/val/mpn/net)")
    parser.add_argument("--report-out", help="Optional path to save full untruncated Markdown report")
    parser.add_argument("--json-out", help="Optional path to write full structured JSON report")
    args = parser.parse_args(argv)

    if args.list or not args.source:
        sid, sessions = get_online_session_id()
        projects = list_cloud_projects(sid)
        lines = ["# 嘉立创 EDA 当前会话与云端工程列表", "## 已打开会话"]
        for s in sessions:
            lines.append(f"- `{s.get('sessionId')}` [{s.get('mode')}/{s.get('status')}] {s.get('title')}")
        lines.append("## 云端工程")
        for p in projects:
            lines.append(f"- **{p.get('name')}** (UUID: `{p.get('uuid')}`, Team: {p.get('team')})")
        print("\n".join(lines))
        return 0

    src_str = args.source.strip()
    src_path = Path(os.path.expanduser(src_str))
    temp_dir: Path | None = None
    try:
        cloud_uuid: str | None = None
        cloud_name: str | None = None
        if src_path.exists():
            actual_path = src_path
        else:
            sid, puuid, pname = resolve_cloud_project(src_str)
            temp_dir = Path(tempfile.mkdtemp(prefix="pi_lceda_audit_"))
            actual_path = temp_dir / "snapshot.epro2"
            download_cloud_epro2(sid, puuid, actual_path)
            cloud_uuid = puuid
            cloud_name = pname

        project_meta, sections = load_project_sections(actual_path)
        if cloud_uuid:
            real_name = project_meta.get("title") or cloud_name or cloud_uuid
            project_meta["title"] = real_name
            project_meta["source"] = f"cloud:{real_name} ({cloud_uuid})"
        sym_pins = build_symbol_pin_map(sections)
        dev_map = build_device_map(sections)
        fp_map = build_footprint_map(sections)
        all_boards = collect_boards(sections)
        target_boards = select_boards(all_boards, args.board)
        audited = [
            audit_board(
                b,
                sym_pins,
                dev_map,
                fp_map,
                clearance_mm=args.clearance_mm,
                edge_mm=args.edge_mm,
            )
            for b in target_boards
        ]
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps({"project": project_meta, "audited": audited}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        full_md = format_markdown(project_meta, all_boards, audited)
        report_note: str | None = None
        target_report_path: Path | None = None
        if args.report_out:
            target_report_path = Path(args.report_out)
            target_report_path.parent.mkdir(parents=True, exist_ok=True)
        elif len(full_md) > AUTO_REPORT_THRESHOLD_CHARS:
            target_report_path = build_report_cache_path(project_meta, audited)

        if target_report_path is not None:
            target_report_path.write_text(full_md, encoding="utf-8")
            line_cnt = full_md.count("\n") + 1
            report_note = f"`{target_report_path}`（共 {line_cnt} 行 / {len(full_md)} 字符，若输出被截断可直接 read 分段读取）"

        print(
            format_markdown(
                project_meta,
                all_boards,
                audited,
                filter_expr=args.filter,
                report_note=report_note,
            )
        )
        return 0
    finally:
        if temp_dir and temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[lceda_inspect ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
