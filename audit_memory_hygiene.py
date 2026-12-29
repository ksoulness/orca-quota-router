#!/usr/bin/env python3
"""Read-only Bot memory hygiene and optional Orca policy drift audit."""
from __future__ import annotations
import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

SKILL_PATTERN = re.compile(r"SKILL\.md|三层|路由规则|路由策略|架构规范|派单规范|Opus.{0,20}(底座|版本)|(?:底座|版本).{0,20}Opus", re.I)
DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
EVENT_PATTERN = re.compile(r"一次性|已完成|已修复|已推送|passed|commit|流水|已部署", re.I)

def read_stats(path: Path):
    if not path.exists():
        return "", 0, 0
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    return text, len(raw), len(text.splitlines())

def _load_orca_bot_name_map() -> dict[str, str]:
    """Best-effort map of Orca bot id -> official name from `orca bot list --json`."""
    try:
        proc = subprocess.run(
            ["orca", "bot", "list", "--json"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        data = json.loads(proc.stdout)
        rows = data.get("bots") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        mapping: dict[str, str] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            bid = str(row.get("id") or "").strip()
            name = str(row.get("name") or "").strip()
            if bid and name:
                mapping[bid] = name
        return mapping
    except Exception:
        return {}


def _resolve_bot_name(bot_dir: Path, orca_map: dict[str, str] | None = None) -> str:
    """Resolve official Bot name from `<bot_dir>/bot.json` (plus optional `orca bot list` map)."""
    meta_path = bot_dir / "bot.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            if isinstance(meta, dict):
                bid = str(meta.get("id") or "").strip()
                if orca_map and bid and orca_map.get(bid):
                    return orca_map[bid]
                name = str(meta.get("name") or "").strip()
                if name:
                    return name
        except Exception:
            pass
    return bot_dir.name


def scan(bots_dir: Path, max_bytes: int, max_lines: int, warn_soul_bytes: int, *, use_orca_map: bool = False):
    if not bots_dir.is_dir():
        raise FileNotFoundError(f"Bots directory not found: {bots_dir}")
    orca_map = _load_orca_bot_name_map() if use_orca_map else {}
    results = []
    cutoff = dt.date.today() - dt.timedelta(days=30)
    bot_dirs = [
        p for p in bots_dir.iterdir()
        if p.is_dir() and (p / "MEMORY.md").is_file() and (p / "bot.json").is_file()
    ]
    # Fallback for minimal unit-test fixtures without bot.json
    if not bot_dirs:
        bot_dirs = [p for p in bots_dir.iterdir() if p.is_dir() and (p / "MEMORY.md").is_file()]
    for bot in sorted(bot_dirs, key=lambda p: p.name.casefold()):
        official_name = _resolve_bot_name(bot, orca_map)
        memory, size, lines = read_stats(bot / "MEMORY.md")
        _, soul_bytes, soul_lines = read_stats(bot / "SOUL.md")
        entries = []
        for n, line in enumerate(memory.splitlines(), 1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            reasons = []
            if SKILL_PATTERN.search(text): reasons.append("skill_overlap")
            if len(text) > 200: reasons.append("long_line")
            match = DATE_PATTERN.search(text)
            if match:
                try:
                    if dt.date(*(int(v) for v in match.groups())) < cutoff: reasons.append("old_date")
                except ValueError:
                    pass
            if EVENT_PATTERN.search(text): reasons.append("one_off_event")
            if reasons:
                recommendation = "建议迁入 memory/ 归档" if any(x in reasons for x in ("long_line", "old_date", "one_off_event")) else "建议审查与 Skill 重叠，确认后使用 orca bot memory forget 删除"
                entries.append({"line": n, "excerpt": text[:120], "reasons": reasons, "recommendation": recommendation})
        archive = bot / "memory"
        results.append({"bot": official_name, "bot_name": official_name, "bot_dir": bot.name, "memory_bytes": size, "memory_lines": lines, "soul_bytes": soul_bytes, "soul_lines": soul_lines, "archive_files": sum(1 for p in archive.glob("*.md") if p.is_file()) if archive.is_dir() else 0, "over_limit": size > max_bytes or lines > max_lines, "soul_warning": soul_bytes > warn_soul_bytes, "candidates": entries})
    return {"bots_dir": str(bots_dir), "thresholds": {"max_bytes": max_bytes, "max_lines": max_lines, "warn_soul_bytes": warn_soul_bytes}, "bots": results, "summary": {"bot_count": len(results), "over_limit": sum(b["over_limit"] for b in results), "skill_overlap_bots": sum(any("skill_overlap" in c["reasons"] for c in b["candidates"]) for b in results), "soul_warnings": sum(b["soul_warning"] for b in results)}}

def markdown(report):
    s = report["summary"]
    out = ["# 全服记忆洁净巡检", "", f"Bot：{s['bot_count']}；MEMORY 超标：{s['over_limit']}；疑似 Skill 重叠：{s['skill_overlap_bots']}；SOUL 体积告警：{s['soul_warnings']}。", "", "候选须核实，完成原文归档及 SHA256 校验后才可瘦身。", ""]
    if settings := report.get("orca_settings"):
        out.extend([f"受管设定漂移：{len(settings['managed_changes'])}；AGENTS 引用异常：{len(settings['agents_attention'])}。", ""])
    for b in report["bots"]:
        bot_name = b.get("bot_name") or b["bot"]
        bot_dir = b.get("bot_dir") or b["bot"]
        heading = f"## {bot_name}" if bot_name == bot_dir else f"## {bot_name}（目录：{bot_dir}）"
        out += [heading, "", f"官方 Bot 名：`{bot_name}`；目录：`{bot_dir}`；MEMORY：{b['memory_bytes']} 字节 / {b['memory_lines']} 行；SOUL：{b['soul_bytes']} 字节 / {b['soul_lines']} 行；归档：{b['archive_files']} 个；超标：{'是' if b['over_limit'] else '否'}。", ""]
        out += [f"- 第 {c['line']} 行（{', '.join(c['reasons'])}）：{c['excerpt']} — {c['recommendation']}" for c in b['candidates']]
        out.append("")
    return "\n".join(out)

def write_report(path, text, bots_dir):
    if path is None: return
    target = path.resolve()
    # No report may overwrite any file inside the scanned bot tree.
    if target == bots_dir.resolve() or bots_dir.resolve() in target.parents:
        raise ValueError("Report output must be outside the bots directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")

def check_orca_settings(bots_dir: Path) -> dict:
    installer = Path(__file__).with_name("install_orca_integration.py")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(installer), "--dry-run", "--bot-root", str(bots_dir)],
        capture_output=True, encoding="utf-8", check=True, timeout=30,
    )
    result = json.loads(proc.stdout)
    return {"bot_count": result["count"], "managed_changes": result["changed_files"],
            "agents_attention": result["agents_attention"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only bot memory hygiene audit")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("precheck", "audit"):
        p = sub.add_parser(name)
        p.add_argument("--bots-dir", type=Path, default=Path.home() / ".orca" / "bots")
        p.add_argument("--out", type=Path)
        p.add_argument("--md-out", type=Path)
        p.add_argument("--max-bytes", type=int, default=3072)
        p.add_argument("--max-lines", type=int, default=40)
        p.add_argument("--warn-soul-bytes", type=int, default=16384)
        p.add_argument("--check-orca-settings", action="store_true", help="Also check managed SOUL/skill drift and Orca AGENTS references.")
    args = parser.parse_args(argv)
    try:
        report = scan(args.bots_dir, args.max_bytes, args.max_lines, args.warn_soul_bytes, use_orca_map=True)
        alert = report["summary"]["over_limit"] or report["summary"]["skill_overlap_bots"]
        if args.check_orca_settings:
            settings = check_orca_settings(args.bots_dir)
            report["orca_settings"] = settings
            alert = alert or bool(settings["managed_changes"] or settings["agents_attention"])
        if args.command == "precheck" and not alert: return 1
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        write_report(args.out, encoded, args.bots_dir)
        if args.command == "audit":
            write_report(args.md_out, markdown(report), args.bots_dir)
            if not args.out: print(encoded, end="")
        return 0
    except Exception as exc:
        print(f"Memory audit error: {exc}", file=sys.stderr)
        return 0 if args.command == "precheck" else 2

if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"): sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
