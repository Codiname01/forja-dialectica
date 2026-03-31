from __future__ import annotations

import re
from datetime import datetime

from .models import ParseDiagnostics, RuntimeConfig
from .utils import atomic_write_json, ffprobe_duration_seconds


class QcBlockError(RuntimeError):
    pass


def estimate_dialog_expected_duration_seconds(text: str, cfg: RuntimeConfig) -> float:
    words = max(len(re.findall(r"\S+", text or "")), 1)
    wpm = max(80, int(cfg.processing.get("default_words_per_minute", 150)))
    return max((words / wpm) * 60.0, 0.35)


def _text_stats_for_qc(text: str) -> dict:
    raw = (text or "").strip()
    words = re.findall(r"\S+", raw)
    compact = re.sub(r"[\W_]+", "", raw, flags=re.UNICODE)
    return {
        "raw": raw,
        "word_count": len(words),
        "char_count": len(compact),
        "ends_emphatic": raw.endswith((".", "!", "?", "…", "¡", "¿")),
    }


def classify_dialog_qc_bucket(event: dict, cfg: RuntimeConfig) -> str:
    qc_cfg = cfg.qc or {}
    if not bool(qc_cfg.get("brief_emphatic_enabled", True)):
        return "standard"

    stats = _text_stats_for_qc(event.get("text", ""))
    merged_count = int(event.get("merged_count", 1) or 1)

    if merged_count != 1:
        return "standard"

    word_max = int(qc_cfg.get("brief_emphatic_word_max", 2))
    char_max = int(qc_cfg.get("brief_emphatic_char_max", 18))

    if (
        stats["word_count"] <= word_max
        and stats["char_count"] <= char_max
        and stats["ends_emphatic"]
    ):
        return "brief_emphatic"

    return "standard"


def run_preflight_qc(events: list, diagnostics: ParseDiagnostics, cfg: RuntimeConfig):
    qc_cfg = cfg.qc or {}
    fallback_count = sum(1 for e in events if e.get("type") == "dialog" and e.get("fallback"))
    warnings = list(diagnostics.warnings)

    problems = []
    if bool(qc_cfg.get("block_on_fallbacks", True)) and fallback_count > int(qc_cfg.get("max_fallbacks", 0)):
        problems.append(f"Fallbacks a Narrador(auto): {fallback_count} > {qc_cfg.get('max_fallbacks', 0)}")
    if bool(qc_cfg.get("block_on_warnings", True)) and len(warnings) > int(qc_cfg.get("max_warnings", 0)):
        problems.append(f"Advertencias de parser/lint: {len(warnings)} > {qc_cfg.get('max_warnings', 0)}")

    if problems:
        detail = "\n".join(f"- {p}" for p in problems)
        raise QcBlockError(f"QC pre-render bloqueó la producción.\n{detail}")


def build_audio_qc_report(qc_path: str, events: list, output_file: str, cfg: RuntimeConfig):
    qc_cfg = cfg.qc or {}

    ratio_min = float(qc_cfg.get("dialog_ratio_min", 0.45))
    ratio_max = float(qc_cfg.get("dialog_ratio_max", 2.4))
    min_dialog_duration = float(qc_cfg.get("min_dialog_duration_sec", 0.25))

    brief_ratio_max = float(qc_cfg.get("brief_emphatic_ratio_max", 5.6))
    brief_min_dialog_duration = float(qc_cfg.get("brief_emphatic_min_dialog_duration_sec", 0.10))

    rows = []
    warnings = []
    total_dialog_duration = 0.0

    for event in events:
        if event["type"] != "dialog":
            continue

        bucket = classify_dialog_qc_bucket(event, cfg)
        bucket_ratio_max = brief_ratio_max if bucket == "brief_emphatic" else ratio_max
        bucket_min_duration = brief_min_dialog_duration if bucket == "brief_emphatic" else min_dialog_duration

        duration = ffprobe_duration_seconds(event.get("wav_out", ""))
        expected = estimate_dialog_expected_duration_seconds(event.get("text", ""), cfg)
        ratio = (duration / expected) if (duration is not None and expected > 0) else None

        flags = []
        if duration is None:
            flags.append("missing_or_invalid")
        else:
            total_dialog_duration += duration

            if duration < bucket_min_duration:
                flags.append("too_short_brief" if bucket == "brief_emphatic" else "too_short")

            if ratio is not None and (ratio < ratio_min or ratio > bucket_ratio_max):
                flags.append("ratio_outlier_brief" if bucket == "brief_emphatic" else "ratio_outlier")

        row = {
            "line_no": event.get("line_no"),
            "scene_index": event.get("scene_index"),
            "speaker": event.get("speaker"),
            "signature": event.get("signature"),
            "duration_sec": None if duration is None else round(duration, 3),
            "expected_sec": round(expected, 3),
            "ratio": None if ratio is None else round(ratio, 3),
            "flags": flags,
            "qc_bucket": bucket,
            "text_preview": (event.get("text", "")[:90] + "...") if len(event.get("text", "")) > 90 else event.get("text", ""),
            "merged_count": event.get("merged_count", 1),
            "merged_line_nos": event.get("source_line_nos", [event.get("line_no")]),
        }
        rows.append(row)
        if flags:
            warnings.append(row)

    final_duration = ffprobe_duration_seconds(output_file)

    hard_warnings = [
        row for row in warnings
        if any(flag in row.get("flags", []) for flag in ("missing_or_invalid", "too_short", "ratio_outlier"))
    ]
    brief_warnings = [
        row for row in warnings
        if any(flag in row.get("flags", []) for flag in ("too_short_brief", "ratio_outlier_brief"))
    ]

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "output_file": output_file,
        "final_duration_sec": None if final_duration is None else round(final_duration, 3),
        "dialog_duration_sec": round(total_dialog_duration, 3),
        "dialog_count": len(rows),
        "warning_count": len(warnings),
        "blocking_warning_count": len(hard_warnings),
        "brief_emphatic_warning_count": len(brief_warnings),
        "warning_summary": {
            "hard": len(hard_warnings),
            "brief_emphatic": len(brief_warnings),
            "missing_or_invalid": sum(1 for row in warnings if "missing_or_invalid" in row.get("flags", [])),
            "too_short": sum(1 for row in warnings if "too_short" in row.get("flags", [])),
            "too_short_brief": sum(1 for row in warnings if "too_short_brief" in row.get("flags", [])),
            "ratio_outlier": sum(1 for row in warnings if "ratio_outlier" in row.get("flags", [])),
            "ratio_outlier_brief": sum(1 for row in warnings if "ratio_outlier_brief" in row.get("flags", [])),
        },
        "warnings": warnings[:200],
        "dialogs": rows,
    }
    atomic_write_json(qc_path, payload)
    return payload


def block_on_audio_qc(qc_payload: dict, cfg: RuntimeConfig):
    qc_cfg = cfg.qc or {}
    hard_warning_count = int(qc_payload.get("blocking_warning_count", qc_payload.get("warning_count", 0)))
    brief_warning_count = int(qc_payload.get("brief_emphatic_warning_count", 0))
    problems = []

    if bool(qc_cfg.get("block_on_warnings", True)) and hard_warning_count > int(qc_cfg.get("max_warnings", 0)):
        problems.append(f"Audio warnings duros: {hard_warning_count} > {qc_cfg.get('max_warnings', 0)}")

    if bool(qc_cfg.get("brief_emphatic_block", False)) and brief_warning_count > int(qc_cfg.get("brief_emphatic_max_warnings", 999)):
        problems.append(
            f"Warnings de microfrases enfáticas: {brief_warning_count} > {qc_cfg.get('brief_emphatic_max_warnings', 999)}"
        )

    if bool(qc_cfg.get("block_on_missing_audio", True)):
        missing = [row for row in qc_payload.get("warnings", []) if "missing_or_invalid" in row.get("flags", [])]
        if missing:
            problems.append(f"Audios faltantes o inválidos: {len(missing)}")

    if problems:
        detail = "\n".join(f"- {p}" for p in problems)
        raise QcBlockError(f"QC post-render bloqueó la entrega.\n{detail}")