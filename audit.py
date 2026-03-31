from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import RuntimeConfig
from .utils import atomic_write_json

_LINE_RE = re.compile(r"Línea\s+(\d+):")


def _classify_raw_line(raw: str) -> str:
    line = raw.strip()
    if not line:
        return "blank"
    if line.startswith("#"):
        return "directive_or_comment"
    if re.match(r"^\[PAUSA=\d+\]$", line, re.IGNORECASE):
        return "pause"
    if line.startswith("[") and line.endswith("]"):
        return "marker"
    if ":" in line:
        return "candidate_dialog"
    return "free_text"


def _extract_line_no(msg: str) -> int | None:
    m = _LINE_RE.search(msg or "")
    return int(m.group(1)) if m else None


def build_line_manifest(raw_lines: list[str], events: list[dict[str, Any]], diagnostics) -> dict[str, Any]:
    entries = []
    for idx, raw in enumerate(raw_lines, start=1):
        entries.append({
            "line_no": idx,
            "raw": raw.rstrip("\n"),
            "raw_kind": _classify_raw_line(raw),
            "status": {"parsed": "pending", "rendered": "n/a", "qc": "n/a", "exported": "n/a"},
            "parse": {
                "kind": None,
                "scene_index": None,
                "speaker": None,
                "speaker_source": None,
                "fallback": False,
                "signature": None,
                "merged_line_nos": [],
                "profiles": [],
            },
            "render": {
                "expected": None,
                "actual_meta": None,
                "cache_source": None,
                "wav_out": None,
                "render_context": None,
                "render_context_key": None,
            },
            "qc": {"flags": [], "ratio": None, "duration_sec": None, "expected_sec": None},
            "issues": [],
        })

    index = {e["line_no"]: e for e in entries}

    for item in getattr(diagnostics, "production_directives", []):
        ln = item.get("line")
        if ln in index:
            index[ln]["status"]["parsed"] = "ok"
            index[ln]["parse"]["kind"] = item.get("type", "directive")

    for msg in getattr(diagnostics, "warnings", []):
        ln = _extract_line_no(msg)
        if ln in index:
            index[ln]["issues"].append({"level": "warning", "message": msg})
            if index[ln]["status"]["parsed"] == "pending":
                index[ln]["status"]["parsed"] = "warning"

    for msg in getattr(diagnostics, "errors", []):
        ln = _extract_line_no(msg)
        if ln in index:
            index[ln]["issues"].append({"level": "error", "message": msg})
            index[ln]["status"]["parsed"] = "error"

    for event in events:
        line_nos = list(dict.fromkeys(event.get("source_line_nos", [event.get("line_no")])))
        if event.get("type") == "dialog":
            for ln in line_nos:
                if ln not in index:
                    continue
                entry = index[ln]
                entry["status"]["parsed"] = "ok"
                entry["status"]["rendered"] = "pending"
                entry["status"]["qc"] = "pending"
                entry["status"]["exported"] = "pending"
                entry["parse"].update({
                    "kind": "dialog",
                    "scene_index": event.get("scene_index"),
                    "speaker": event.get("speaker"),
                    "speaker_source": event.get("speaker_source"),
                    "fallback": bool(event.get("fallback", False)),
                    "signature": event.get("signature"),
                    "merged_line_nos": line_nos,
                    "profiles": event.get("active_profiles", []),
                })
                entry["render"].update({
                    "expected": dict(event.get("render") or {}),
                    "render_context": dict(event.get("render_context") or {}),
                    "render_context_key": event.get("render_context_key"),
                })
        elif event.get("type") == "pause":
            ln = event.get("line_no")
            if ln in index and index[ln]["status"]["parsed"] == "pending":
                entry = index[ln]
                entry["status"]["parsed"] = "ok"
                entry["parse"].update({
                    "kind": "marker" if event.get("marker") else "pause",
                    "scene_index": event.get("scene_index"),
                })

    for entry in entries:
        if entry["status"]["parsed"] == "pending":
            if entry["raw_kind"] in {"blank", "directive_or_comment", "pause", "marker"}:
                entry["status"]["parsed"] = "ok"
                if entry["parse"]["kind"] is None:
                    entry["parse"]["kind"] = entry["raw_kind"]
            elif entry["issues"]:
                entry["status"]["parsed"] = "error"
            else:
                entry["status"]["parsed"] = "skipped"

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "summary": {
            "total_lines": len(entries),
            "dialog_lines": sum(1 for e in entries if e["parse"]["kind"] == "dialog"),
            "warning_lines": sum(1 for e in entries if any(i["level"] == "warning" for i in e["issues"])),
            "error_lines": sum(1 for e in entries if any(i["level"] == "error" for i in e["issues"])),
        },
        "lines": entries,
    }


def _load_meta_for_event(event: dict[str, Any]) -> dict[str, Any] | None:
    wav = event.get("wav_out")
    if not wav:
        return None
    meta_path = str(wav) + ".meta.json"
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def mark_render_status(bundle: dict[str, Any], event: dict[str, Any], status: str, cache_source: str | None = None):
    meta = _load_meta_for_event(event)
    lines_by_no = {row["line_no"]: row for row in bundle.get("lines", [])}
    for ln in event.get("source_line_nos", [event.get("line_no")]):
        entry = lines_by_no.get(ln)
        if not entry:
            continue
        entry["status"]["rendered"] = status
        entry["render"]["wav_out"] = event.get("wav_out")
        entry["render"]["cache_source"] = cache_source
        entry["render"]["actual_meta"] = meta


def mark_qc_results(bundle: dict[str, Any], qc_payload: dict[str, Any]):
    lines_by_no = {row["line_no"]: row for row in bundle.get("lines", [])}
    qc_rows = qc_payload.get("dialogs", []) or []
    for row in qc_rows:
        targets = row.get("merged_line_nos") or [row.get("line_no")]
        qc_state = "ok" if not row.get("flags") else "warning"
        for ln in targets:
            entry = lines_by_no.get(ln)
            if not entry:
                continue
            entry["status"]["qc"] = qc_state
            entry["qc"] = {
                "flags": list(row.get("flags", [])),
                "ratio": row.get("ratio"),
                "duration_sec": row.get("duration_sec"),
                "expected_sec": row.get("expected_sec"),
            }


def mark_exported(bundle: dict[str, Any], events: list[dict[str, Any]], exported_ok: bool = True):
    lines_by_no = {row["line_no"]: row for row in bundle.get("lines", [])}
    status = "ok" if exported_ok else "fail"
    for event in events:
        if event.get("type") != "dialog":
            continue
        for ln in event.get("source_line_nos", [event.get("line_no")]):
            entry = lines_by_no.get(ln)
            if entry:
                entry["status"]["exported"] = status


def _variant_of(event: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    render = dict(event.get("render") or {})
    return (render.get("id"), render.get("pitch"), render.get("rate"))


def _ctx_of(event: dict[str, Any]) -> dict[str, Any]:
    return dict(event.get("render_context") or {})


def _ctx_key_of(event: dict[str, Any]) -> str:
    return str(event.get("render_context_key") or "")


def _classify_shift_basis(ctx_a: dict[str, Any], ctx_b: dict[str, Any]) -> list[str]:
    bases = []
    if ctx_a.get("scene_index") != ctx_b.get("scene_index"):
        bases.append("scene")
    if tuple(ctx_a.get("profiles", []) or []) != tuple(ctx_b.get("profiles", []) or []):
        bases.append("profile")
    if (ctx_a.get("global_mods") or {}) != (ctx_b.get("global_mods") or {}) or (ctx_a.get("speaker_mods") or {}) != (ctx_b.get("speaker_mods") or {}):
        bases.append("directive")
    return bases or ["unknown"]


def analyze_speaker_drift(events: list[dict[str, Any]], bundle: dict[str, Any], cfg: RuntimeConfig | None = None, include_meta: bool = True) -> dict[str, Any]:
    speakers: dict[str, dict[str, Any]] = {}
    hard_problems: list[dict[str, Any]] = []
    soft_problems: list[dict[str, Any]] = []
    legitimate_style_shifts: list[dict[str, Any]] = []

    for event in events:
        if event.get("type") != "dialog":
            continue
        speaker = event.get("speaker")
        variant = _variant_of(event)
        ctx = _ctx_of(event)
        ctx_key = _ctx_key_of(event)
        bucket = speakers.setdefault(speaker, {
            "voice_ids": set(),
            "render_variants": set(),
            "lines": [],
            "contexts": defaultdict(lambda: {"variant_set": set(), "lines": [], "context": None}),
        })
        bucket["voice_ids"].add(variant[0])
        bucket["render_variants"].add(variant)
        bucket["lines"].append(event.get("line_no"))
        slot = bucket["contexts"][ctx_key]
        slot["variant_set"].add(variant)
        slot["lines"].append(event.get("line_no"))
        slot["context"] = ctx

    for speaker, bucket in speakers.items():
        if len(bucket["voice_ids"]) > 1:
            hard_problems.append({
                "kind": "multiple_voice_ids",
                "speaker": speaker,
                "voice_ids": sorted(v for v in bucket["voice_ids"] if v),
                "lines": sorted(bucket["lines"]),
            })

        context_rows = []
        for ctx_key, ctx_data in bucket["contexts"].items():
            variants = sorted(ctx_data["variant_set"])
            row = {
                "context_key": ctx_key,
                "context": ctx_data["context"] or {},
                "variants": [{"voice_id": v[0], "pitch": v[1], "rate": v[2]} for v in variants],
                "lines": sorted(ctx_data["lines"]),
            }
            context_rows.append(row)
            if len(ctx_data["variant_set"]) > 1:
                hard_problems.append({
                    "kind": "same_context_render_conflict",
                    "speaker": speaker,
                    "context": row["context"],
                    "variants": row["variants"],
                    "lines": row["lines"],
                })

        distinct_contexts = [r for r in context_rows if r["variants"]]
        distinct_variants = {tuple((v["voice_id"], v["pitch"], v["rate"])) for r in distinct_contexts for v in r["variants"]}
        if len(distinct_variants) > 1:
            # Compare unique contexts only after same-context conflicts were already captured.
            bases_seen = set()
            contexts_compared = []
            for i in range(len(distinct_contexts)):
                for j in range(i + 1, len(distinct_contexts)):
                    va = distinct_contexts[i]["variants"][0]
                    vb = distinct_contexts[j]["variants"][0]
                    if va == vb:
                        continue
                    bases = _classify_shift_basis(distinct_contexts[i]["context"], distinct_contexts[j]["context"])
                    bases_seen.update(bases)
                    contexts_compared.append({
                        "from": {"context": distinct_contexts[i]["context"], "variant": va, "lines": distinct_contexts[i]["lines"]},
                        "to": {"context": distinct_contexts[j]["context"], "variant": vb, "lines": distinct_contexts[j]["lines"]},
                        "bases": bases,
                    })
            if contexts_compared:
                drift_cfg = (cfg.speaker_drift if cfg is not None else {}) or {}
                allowed = True
                if "scene" in bases_seen and not bool(drift_cfg.get("allow_style_change_between_scenes", True)):
                    allowed = False
                if "profile" in bases_seen and not bool(drift_cfg.get("allow_style_change_between_profiles", True)):
                    allowed = False
                if "directive" in bases_seen and not bool(drift_cfg.get("allow_style_change_on_directives", True)):
                    allowed = False
                payload = {
                    "speaker": speaker,
                    "bases": sorted(bases_seen),
                    "contexts": contexts_compared,
                }
                if allowed:
                    legitimate_style_shifts.append(payload)
                else:
                    soft_problems.append({
                        "kind": "cross_context_render_shift",
                        **payload,
                    })

        bucket["context_rows"] = context_rows

    if include_meta:
        for entry in bundle.get("lines", []):
            if entry.get("parse", {}).get("kind") != "dialog":
                continue
            expected = entry.get("render", {}).get("expected") or {}
            actual_meta = entry.get("render", {}).get("actual_meta") or {}
            if not actual_meta:
                continue
            actual_speaker = actual_meta.get("speaker")
            actual_render = actual_meta.get("render") or {}
            if actual_speaker and actual_speaker != entry.get("parse", {}).get("speaker"):
                hard_problems.append({
                    "kind": "speaker_meta_mismatch",
                    "line_no": entry.get("line_no"),
                    "expected_speaker": entry.get("parse", {}).get("speaker"),
                    "actual_speaker": actual_speaker,
                })
            comparable = {"id": actual_render.get("id"), "pitch": actual_render.get("pitch"), "rate": actual_render.get("rate")}
            expected_cmp = {"id": expected.get("id"), "pitch": expected.get("pitch"), "rate": expected.get("rate")}
            if actual_render and comparable != expected_cmp:
                hard_problems.append({
                    "kind": "render_meta_mismatch",
                    "line_no": entry.get("line_no"),
                    "expected_render": expected_cmp,
                    "actual_render": comparable,
                })

    normalized_speakers = {}
    for speaker, bucket in speakers.items():
        normalized_speakers[speaker] = {
            "voice_ids": sorted(v for v in bucket["voice_ids"] if v),
            "render_variants": [{"voice_id": v[0], "pitch": v[1], "rate": v[2]} for v in sorted(bucket["render_variants"])],
            "lines": sorted(bucket["lines"]),
            "contexts": bucket.get("context_rows", []),
        }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "summary": {
            "speakers": len(normalized_speakers),
            "hard_problem_count": len(hard_problems),
            "soft_problem_count": len(soft_problems),
            "legitimate_style_shift_count": len(legitimate_style_shifts),
        },
        "speakers": normalized_speakers,
        "hard_problems": hard_problems,
        "soft_problems": soft_problems,
        "legitimate_style_shifts": legitimate_style_shifts,
    }


def block_on_speaker_drift(report: dict[str, Any], cfg: RuntimeConfig, force: bool = False):
    drift_cfg = cfg.speaker_drift or {}
    enabled = bool(drift_cfg.get("enabled", True)) or force
    if not enabled:
        return
    selected = []
    for problem in report.get("hard_problems", []):
        kind = problem.get("kind")
        if kind == "multiple_voice_ids" and (force or bool(drift_cfg.get("block_on_multiple_voice_ids", True))):
            selected.append(problem)
        elif kind in {"render_meta_mismatch", "speaker_meta_mismatch"} and (force or bool(drift_cfg.get("block_on_render_meta_mismatch", True))):
            selected.append(problem)
        elif kind == "same_context_render_conflict" and (force or bool(drift_cfg.get("block_on_same_context_render_conflict", True))):
            selected.append(problem)
    if selected:
        from .qc import QcBlockError
        lines = []
        for p in selected[:20]:
            if p["kind"] == "multiple_voice_ids":
                lines.append(f"- Speaker {p['speaker']} usa múltiples voice_id: {', '.join(p['voice_ids'])}")
            elif p["kind"] == "speaker_meta_mismatch":
                lines.append(f"- Línea {p['line_no']}: speaker esperado={p['expected_speaker']} | speaker real-meta={p['actual_speaker']}")
            elif p["kind"] == "render_meta_mismatch":
                lines.append(f"- Línea {p['line_no']}: render esperado != render real-meta")
            elif p["kind"] == "same_context_render_conflict":
                ctx = p.get("context") or {}
                lines.append(
                    f"- Speaker {p['speaker']} cambió render dentro del mismo contexto scene={ctx.get('scene_index')} profiles={ctx.get('profiles', [])}"
                )
        raise QcBlockError("Speaker drift bloqueó la entrega.\n" + "\n".join(lines))


def export_line_manifest(path: str | Path, bundle: dict[str, Any]):
    atomic_write_json(path, bundle)
