from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .audit import analyze_speaker_drift, build_line_manifest
from .parser import build_parse_policy, merge_short_dialog_runs, parse_script


def discover_corpus_files(corpus_dir: str | Path, glob_pattern: str = "**/*.txt", include_hidden: bool = False) -> list[Path]:
    root = Path(corpus_dir)
    files = sorted(p for p in root.glob(glob_pattern) if p.is_file())
    if not include_hidden:
        files = [p for p in files if not any(part.startswith('.') for part in p.relative_to(root).parts)]
    return files


def run_corpus_regression(corpus_dir: str | Path, cfg, strict: bool = False, legacy_fallback: bool = False, base_profile: str | None = None) -> dict[str, Any]:
    corpus_cfg = cfg.corpus or {}
    files = discover_corpus_files(corpus_dir, corpus_cfg.get("glob", "**/*.txt"), bool(corpus_cfg.get("include_hidden", False)))
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "corpus_dir": str(Path(corpus_dir).resolve()),
        "file_count": len(files),
        "files": [],
        "summary": {
            "parsed_ok": 0,
            "parse_fail": 0,
            "hard_drift_files": 0,
            "warning_files": 0,
            "total_dialogs": 0,
        },
    }

    policy = build_parse_policy(cfg, strict=strict, legacy_fallback=legacy_fallback)

    for file_path in files:
        row = {
            "file": str(file_path),
            "status": "ok",
            "dialogs": 0,
            "warnings": 0,
            "errors": 0,
            "hard_drift": 0,
            "legitimate_style_shifts": 0,
        }
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines(True)
            events, diagnostics = parse_script(lines, cfg, base_profile=base_profile, policy=policy)
            merged, _ = merge_short_dialog_runs(events, cfg)
            bundle = build_line_manifest(lines, merged, diagnostics)
            drift = analyze_speaker_drift(merged, bundle, cfg=cfg, include_meta=False)
            row["dialogs"] = sum(1 for e in merged if e.get("type") == "dialog")
            row["warnings"] = len(getattr(diagnostics, "warnings", []))
            row["errors"] = len(getattr(diagnostics, "errors", []))
            row["hard_drift"] = len(drift.get("hard_problems", []))
            row["legitimate_style_shifts"] = drift.get("summary", {}).get("legitimate_style_shift_count", 0)
            row["preview"] = {
                "speakers": sorted({e.get("speaker") for e in merged if e.get("type") == "dialog"}),
                "hard_problems": drift.get("hard_problems", []),
                "soft_problems": drift.get("soft_problems", []),
            }
            report["summary"]["parsed_ok"] += 1
            report["summary"]["total_dialogs"] += row["dialogs"]
            if row["warnings"]:
                report["summary"]["warning_files"] += 1
            if row["hard_drift"]:
                report["summary"]["hard_drift_files"] += 1
        except Exception as exc:
            row["status"] = "parse_fail"
            row["exception"] = str(exc)
            report["summary"]["parse_fail"] += 1
        report["files"].append(row)
    return report
