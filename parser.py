from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .models import ParseDiagnostics, ParsePolicy, RuntimeConfig
from .utils import (
    clamp,
    count_words,
    format_pitch_hz,
    format_rate_pct,
    normalize_text,
    parse_pitch_hz,
    parse_rate_pct,
)


def build_name_maps(cfg: RuntimeConfig):
    names = list(cfg.voices.keys()) + list(cfg.aliases.keys())
    sorted_names = sorted(names, key=lambda s: len(s), reverse=True)
    speaker_pattern = "|".join(re.escape(name) for name in sorted_names)
    regex_dialog = re.compile(rf"^({speaker_pattern}):\s*(.+)$", re.IGNORECASE)
    return sorted_names, regex_dialog


def canonical_speaker_name(raw_name: str, cfg: RuntimeConfig):
    raw_name = raw_name.strip()
    alias_target = cfg.aliases.get(raw_name)
    if alias_target:
        return alias_target
    lower_map = {k.lower(): v for k, v in cfg.aliases.items()}
    voice_map = {k.lower(): k for k in cfg.voices.keys()}
    if raw_name.lower() in lower_map:
        return lower_map[raw_name.lower()]
    if raw_name.lower() in voice_map:
        return voice_map[raw_name.lower()]
    raise ValueError(f"Voz/personaje no reconocido: {raw_name}")


def new_direction_state():
    return {"global": {"pitch_hz": 0, "rate_pct": 0}, "speakers": {}, "active_profiles": []}


def add_style_mods(target: dict, mods: dict):
    target["pitch_hz"] += int(mods.get("pitch_hz", 0))
    target["rate_pct"] += int(mods.get("rate_pct", 0))


def apply_named_style(target: dict, style_name: str, cfg: RuntimeConfig):
    style_name = normalize_text(style_name)
    style_name = cfg.style_aliases.get(style_name, style_name)
    mods = cfg.style_rules.get(style_name)
    if mods:
        add_style_mods(target, mods)
        return True
    return False


def parse_style_mods_explain(raw_text: str, cfg: RuntimeConfig) -> dict:
    text_norm = normalize_text(raw_text)
    alias = cfg.style_aliases.get(text_norm)
    if alias:
        text_norm = alias
    working = f" {text_norm} "
    mods = {"pitch_hz": 0, "rate_pct": 0}
    matched = []
    for phrase, delta in sorted(cfg.style_rules.items(), key=lambda kv: len(kv[0]), reverse=True):
        needle = f" {phrase} "
        if needle in working:
            add_style_mods(mods, delta)
            matched.append(phrase)
            working = working.replace(needle, " ")
    remainder = re.sub(r"\s+", " ", working).strip()
    return {"mods": mods, "matched_styles": matched, "remainder": remainder}


def apply_profile(profile_name: str, direction_state: dict, cfg: RuntimeConfig):
    if profile_name not in cfg.profiles:
        raise ValueError(f"Perfil no encontrado: {profile_name}")
    profile = cfg.profiles[profile_name]
    for style_name in profile.get("global", []):
        apply_named_style(direction_state["global"], style_name, cfg)
    for speaker, styles in profile.get("speakers", {}).items():
        bucket = direction_state["speakers"].setdefault(speaker, {"pitch_hz": 0, "rate_pct": 0})
        for style_name in styles:
            apply_named_style(bucket, style_name, cfg)
    direction_state["active_profiles"].append(profile_name)


def resolve_render_config(speaker: str, direction_state: dict, cfg: RuntimeConfig) -> dict:
    base = cfg.voices[speaker]
    pitch_hz = parse_pitch_hz(base["pitch"])
    rate_pct = parse_rate_pct(base["rate"])
    global_mods = direction_state["global"]
    pitch_hz += global_mods.get("pitch_hz", 0)
    rate_pct += global_mods.get("rate_pct", 0)
    speaker_mods = direction_state["speakers"].get(speaker, {})
    pitch_hz += speaker_mods.get("pitch_hz", 0)
    rate_pct += speaker_mods.get("rate_pct", 0)
    pitch_hz = clamp(pitch_hz, cfg.limits["pitch_min_hz"], cfg.limits["pitch_max_hz"])
    rate_pct = clamp(rate_pct, cfg.limits["rate_min_pct"], cfg.limits["rate_max_pct"])
    return {"id": base["id"], "pitch": format_pitch_hz(pitch_hz), "rate": format_rate_pct(rate_pct)}


def snapshot_render_context(speaker: str, direction_state: dict, scene_index: int) -> dict:
    global_mods = dict(direction_state.get("global", {}) or {})
    speaker_mods = dict(direction_state.get("speakers", {}).get(speaker, {}) or {})
    active_profiles = list(direction_state.get("active_profiles", []) or [])
    context = {
        "scene_index": scene_index,
        "profiles": active_profiles,
        "global_mods": {
            "pitch_hz": int(global_mods.get("pitch_hz", 0)),
            "rate_pct": int(global_mods.get("rate_pct", 0)),
        },
        "speaker_mods": {
            "pitch_hz": int(speaker_mods.get("pitch_hz", 0)),
            "rate_pct": int(speaker_mods.get("rate_pct", 0)),
        },
    }
    raw = json.dumps(context, ensure_ascii=False, sort_keys=True)
    context["key"] = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return context


def make_dialog_signature(event: dict) -> str:
    raw = json.dumps(
        {"speaker": event["speaker"], "text": event["text"], "render": event["render"]},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def note_scene_stat(diag: ParseDiagnostics, scene_index: int, key: str, inc=1):
    scene = diag.scene_stats.setdefault(
        scene_index,
        {"dialogs": 0, "pauses": 0, "pause_ms": 0, "fallbacks": 0, "chars": 0, "scene_markers": 0},
    )
    scene[key] = scene.get(key, 0) + inc
    return scene


def normalize_events(events):
    normalized = []
    for event in events:
        if (
            event["type"] == "pause"
            and normalized
            and normalized[-1]["type"] == "pause"
            and normalized[-1].get("scene_index") == event.get("scene_index")
        ):
            normalized[-1]["ms"] += event["ms"]
        else:
            normalized.append(event)
    return normalized


def is_editorial_marker(line: str, regex_pause) -> bool:
    return line.startswith("[") and line.endswith("]") and not regex_pause.match(line)


def apply_production_directive(raw_line: str, direction_state: dict, cfg: RuntimeConfig, speaker_names_sorted):
    line = raw_line.strip()
    line_norm = normalize_text(line)
    if not (line_norm.startswith("# produccion:") or line_norm.startswith("# producción:")):
        return None
    payload = line.split(":", 1)[1].strip() if ":" in line else ""
    payload_norm = normalize_text(payload)
    matched_speaker = None
    matched_key = None
    for speaker in speaker_names_sorted:
        speaker_norm = normalize_text(speaker)
        if payload_norm.startswith(speaker_norm):
            matched_speaker = speaker
            matched_key = speaker_norm
            break
    if matched_speaker:
        canonical = canonical_speaker_name(matched_speaker, cfg)
        remainder = payload_norm[len(matched_key):].strip(" ,:-")
        explain = parse_style_mods_explain(remainder, cfg)
        bucket = direction_state["speakers"].setdefault(canonical, {"pitch_hz": 0, "rate_pct": 0})
        add_style_mods(bucket, explain["mods"])
        return {"kind": "speaker", "speaker": canonical, **explain, "payload": payload}
    explain = parse_style_mods_explain(payload_norm, cfg)
    add_style_mods(direction_state["global"], explain["mods"])
    return {"kind": "global", **explain, "payload": payload}


def apply_profile_directive(raw_line: str, direction_state: dict, cfg: RuntimeConfig):
    line = raw_line.strip()
    line_norm = normalize_text(line)
    if not line_norm.startswith("# perfil:"):
        return None
    payload = line.split(":", 1)[1].strip() if ":" in line else ""
    profile_name = payload.strip()
    if profile_name not in cfg.profiles:
        raise ValueError(f"Perfil no encontrado en config: {profile_name}")
    apply_profile(profile_name, direction_state, cfg)
    return profile_name


def build_parse_policy(cfg: RuntimeConfig, strict: bool = False, legacy_fallback: bool = False) -> ParsePolicy:
    parser_cfg = cfg.parser or {}
    allow_narrator_fallback = bool(parser_cfg.get("allow_narrator_fallback", False)) or legacy_fallback
    return ParsePolicy(
        allow_narrator_fallback=allow_narrator_fallback,
        allow_unknown_speakers=bool(parser_cfg.get("allow_unknown_speakers", False)) or legacy_fallback,
        allow_unknown_production_tokens=bool(parser_cfg.get("allow_unknown_production_tokens", False)) or legacy_fallback,
        allow_unknown_editorial_markers=bool(parser_cfg.get("allow_unknown_editorial_markers", True)),
        max_pause_ms=int(parser_cfg.get("max_pause_ms", 30000)),
        strict=strict,
    )


def parse_script(lines, cfg: RuntimeConfig, base_profile=None, policy: ParsePolicy | None = None):
    policy = policy or build_parse_policy(cfg)
    speaker_names_sorted, regex_dialog = build_name_maps(cfg)
    regex_pause = re.compile(r"^\[PAUSA=(\d+)\]$", re.IGNORECASE)
    regex_generic_speaker = re.compile(r"^([^:#\[\]]{1,40}):\s*(.+)$")
    events: list[dict[str, Any]] = []
    diagnostics = ParseDiagnostics()
    direction_state = new_direction_state()
    if base_profile:
        apply_profile(base_profile, direction_state, cfg)
    scene_index = 1

    def warn(msg: str):
        diagnostics.warnings.append(msg)
        if policy.strict:
            diagnostics.errors.append(msg)

    def err(msg: str):
        diagnostics.errors.append(msg)

    for line_no, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            pause_ms = int(cfg.pauses["medium_ms"])
            events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no})
            note_scene_stat(diagnostics, scene_index, "pauses")
            note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)
            continue

        if len(line) > int(cfg.processing.get("default_lint_max_line_chars", 260)):
            diagnostics.long_lines.append({"line": line_no, "chars": len(line), "text": line[:120]})

        if line.startswith("#"):
            profile_hit = apply_profile_directive(line, direction_state, cfg)
            if profile_hit:
                diagnostics.production_directives.append({"line": line_no, "type": "profile", "profile": profile_hit})
                continue
            prod = apply_production_directive(line, direction_state, cfg, speaker_names_sorted)
            if prod is not None:
                diagnostics.production_directives.append({"line": line_no, "type": "production", **prod})
                if not prod.get("matched_styles"):
                    msg = f"Línea {line_no}: directiva de producción sin estilos reconocidos -> {prod.get('payload', '')}"
                    if policy.allow_unknown_production_tokens:
                        warn(msg)
                    else:
                        err(msg)
                elif prod.get("remainder"):
                    msg = f"Línea {line_no}: tokens de producción no reconocidos -> {prod['remainder']}"
                    if policy.allow_unknown_production_tokens:
                        warn(msg)
                    else:
                        err(msg)
                continue
            continue

        m_pause = regex_pause.match(line)
        if m_pause:
            pause_ms = int(m_pause.group(1))
            if pause_ms > policy.max_pause_ms:
                err(f"Línea {line_no}: pausa excede parser.max_pause_ms ({pause_ms}ms > {policy.max_pause_ms}ms)")
            events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no})
            note_scene_stat(diagnostics, scene_index, "pauses")
            note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)
            continue

        if is_editorial_marker(line, regex_pause):
            marker_norm = normalize_text(line)
            if marker_norm.startswith("[escena"):
                pause_ms = int(cfg.pauses["scene_ms"])
                events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no, "marker": line})
                note_scene_stat(diagnostics, scene_index, "pauses")
                note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)
                note_scene_stat(diagnostics, scene_index, "scene_markers")
                current_scene = diagnostics.scene_stats.get(scene_index, {})
                has_material = bool(current_scene.get("dialogs") or current_scene.get("scene_markers", 0) > 1)
                if has_material:
                    scene_index += 1
                    old_profiles = list(direction_state["active_profiles"])
                    direction_state = new_direction_state()
                    for profile_name in old_profiles:
                        apply_profile(profile_name, direction_state, cfg)
                continue
            if policy.allow_unknown_editorial_markers:
                pause_ms = int(cfg.pauses["scene_ms"])
                events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no, "marker": line})
                note_scene_stat(diagnostics, scene_index, "pauses")
                note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)
                note_scene_stat(diagnostics, scene_index, "scene_markers")
                continue
            err(f"Línea {line_no}: marcador editorial no reconocido -> {line}")
            continue

        m_dialog = regex_dialog.match(line)
        if m_dialog:
            speaker_raw = m_dialog.group(1)
            speaker = canonical_speaker_name(speaker_raw, cfg)
            text_value = m_dialog.group(2).strip()
            if not text_value:
                warn(f"Línea {line_no}: diálogo vacío para {speaker_raw}")
                continue
            render = resolve_render_config(speaker, direction_state, cfg)
            render_context = snapshot_render_context(speaker, direction_state, scene_index)
            event = {
                "type": "dialog",
                "speaker": speaker,
                "speaker_source": speaker_raw,
                "text": text_value,
                "render": render,
                "render_context": render_context,
                "render_context_key": render_context["key"],
                "active_profiles": list(direction_state["active_profiles"]),
                "scene_index": scene_index,
                "line_no": line_no,
            }
            event["signature"] = make_dialog_signature(event)
            events.append(event)
            pause_ms = int(cfg.pauses["short_ms"])
            events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no})
            note_scene_stat(diagnostics, scene_index, "dialogs")
            note_scene_stat(diagnostics, scene_index, "chars", len(text_value))
            note_scene_stat(diagnostics, scene_index, "pauses")
            note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)
            continue

        generic = regex_generic_speaker.match(line)
        if generic:
            unknown_name = generic.group(1).strip()
            diagnostics.possible_unknown_speakers.append({
                "line": line_no,
                "name": unknown_name,
                "text": generic.group(2).strip()[:120],
            })
            msg = f"Línea {line_no}: posible personaje no reconocido -> {unknown_name}"
            if policy.allow_unknown_speakers:
                warn(msg)
            else:
                err(msg)
            if not policy.allow_narrator_fallback:
                continue

        if not policy.allow_narrator_fallback:
            err(f"Línea {line_no}: línea fuera de gramática y sin fallback habilitado -> {line[:90]}")
            continue

        render = resolve_render_config("Narrador", direction_state, cfg)
        render_context = snapshot_render_context("Narrador", direction_state, scene_index)
        event = {
            "type": "dialog",
            "speaker": "Narrador",
            "speaker_source": "Narrador(auto)",
            "text": line,
            "render": render,
            "render_context": render_context,
            "render_context_key": render_context["key"],
            "active_profiles": list(direction_state["active_profiles"]),
            "fallback": True,
            "scene_index": scene_index,
            "line_no": line_no,
        }
        event["signature"] = make_dialog_signature(event)
        events.append(event)
        pause_ms = int(cfg.pauses["short_ms"])
        events.append({"type": "pause", "ms": pause_ms, "scene_index": scene_index, "line_no": line_no})
        diagnostics.fallback_lines.append({"line": line_no, "text": line[:120]})
        warn(f"Línea {line_no}: cayó en Narrador automático")
        note_scene_stat(diagnostics, scene_index, "dialogs")
        note_scene_stat(diagnostics, scene_index, "fallbacks")
        note_scene_stat(diagnostics, scene_index, "chars", len(line))
        note_scene_stat(diagnostics, scene_index, "pauses")
        note_scene_stat(diagnostics, scene_index, "pause_ms", pause_ms)

    if diagnostics.errors:
        summary = ["Parser V4 bloqueó el guion."]
        for item in diagnostics.errors[:30]:
            summary.append(f"- {item}")
        if len(diagnostics.errors) > 30:
            summary.append(f"- ... y {len(diagnostics.errors) - 30} más")
        raise ValueError("\n".join(summary))

    return normalize_events(events), diagnostics


def estimate_scene_duration_seconds(scene_stat: dict, cfg: RuntimeConfig) -> float:
    wpm = float(cfg.processing.get("default_words_per_minute", 150))
    avg_words = scene_stat.get("chars", 0) / 5.4
    speech_seconds = (avg_words / wpm) * 60.0 if wpm > 0 else 0.0
    pause_seconds = scene_stat.get("pause_ms", 0) / 1000.0
    return speech_seconds + pause_seconds


def trim_leading_trailing_pauses(events):
    trimmed = list(events)
    while trimmed and trimmed[0]["type"] == "pause":
        trimmed.pop(0)
    while trimmed and trimmed[-1]["type"] == "pause":
        trimmed.pop()
    return trimmed


def filter_events_by_scene(events, from_scene=None, to_scene=None):
    if from_scene is None and to_scene is None:
        return list(events)
    filtered = []
    for e in events:
        s = e.get("scene_index", 1)
        if from_scene is not None and s < from_scene:
            continue
        if to_scene is not None and s > to_scene:
            continue
        filtered.append(e.copy())
    return trim_leading_trailing_pauses(normalize_events(filtered))


def split_events_by_scene(events):
    scenes = {}
    for e in events:
        scenes.setdefault(e.get("scene_index", 1), []).append(e.copy())
    return {idx: trim_leading_trailing_pauses(normalize_events(items)) for idx, items in scenes.items()}


def merge_text_segments(left_text: str, right_text: str, joiner: str) -> str:
    left = (left_text or "").rstrip()
    right = (right_text or "").lstrip()
    if not left:
        return right
    if not right:
        return left
    if joiner == " " and re.match(r"^[,.;:!?…]", right):
        return left + right
    return left + joiner + right


def can_merge_dialog_pair(left: dict, pause: dict, right: dict, merge_cfg: dict) -> bool:
    if left.get("type") != "dialog" or pause.get("type") != "pause" or right.get("type") != "dialog":
        return False
    if left.get("scene_index") != right.get("scene_index"):
        return False
    if left.get("speaker") != right.get("speaker"):
        return False
    if left.get("render") != right.get("render"):
        return False
    if left.get("render_context_key") != right.get("render_context_key"):
        return False
    if int(pause.get("ms", 0)) > int(merge_cfg.get("max_pause_ms_between", 450)):
        return False

    left_text = left.get("text", "").strip()
    right_text = right.get("text", "").strip()
    if count_words(left_text) > int(merge_cfg.get("max_words_per_line", 10)):
        return False
    if count_words(right_text) > int(merge_cfg.get("max_words_per_line", 10)):
        return False
    if len(left_text) > int(merge_cfg.get("max_chars_per_line", 72)):
        return False
    if len(right_text) > int(merge_cfg.get("max_chars_per_line", 72)):
        return False
    if bool(merge_cfg.get("preserve_sentence_boundary", True)) and re.search(r"[.!?…:;]\s*$", left_text):
        return False

    combined = merge_text_segments(left_text, right_text, str(merge_cfg.get("joiner", " ")))
    if count_words(combined) > int(merge_cfg.get("max_combined_words", 22)):
        return False
    if len(combined) > int(merge_cfg.get("max_combined_chars", 160)):
        return False
    return True


def merge_dialog_events(left: dict, right: dict, joiner: str, consumed_pause_ms: int) -> dict:
    merged = dict(left)
    merged["text"] = merge_text_segments(left.get("text", ""), right.get("text", ""), joiner)
    merged["fallback"] = bool(left.get("fallback", False) or right.get("fallback", False))
    merged["speaker_source"] = left.get("speaker_source", left.get("speaker"))
    merged["active_profiles"] = list(left.get("active_profiles", []))
    merged["render_context"] = dict(left.get("render_context") or {})
    merged["render_context_key"] = left.get("render_context_key")
    merged["source_line_nos"] = list(left.get("source_line_nos", [left.get("line_no")])) + list(
        right.get("source_line_nos", [right.get("line_no")])
    )
    merged["merged_count"] = int(left.get("merged_count", 1)) + int(right.get("merged_count", 1))
    merged["consumed_pause_ms"] = int(left.get("consumed_pause_ms", 0)) + int(consumed_pause_ms)
    merged["signature"] = make_dialog_signature(merged)
    return merged


def merge_short_dialog_runs(events: list, cfg: RuntimeConfig):
    merge_cfg = cfg.merge or {}
    if not bool(merge_cfg.get("enabled", True)):
        return [e.copy() for e in events], {"enabled": False, "merged_groups": 0, "merged_dialog_lines": 0}

    out = []
    merged_groups = 0
    merged_dialog_lines = 0
    i = 0
    joiner = str(merge_cfg.get("joiner", " "))

    while i < len(events):
        event = events[i]
        if event.get("type") != "dialog":
            out.append(event.copy())
            i += 1
            continue

        current = event.copy()
        current.setdefault("source_line_nos", [current.get("line_no")])
        current.setdefault("merged_count", 1)
        j = i
        merged_here = False

        while j + 2 < len(events) and can_merge_dialog_pair(current, events[j + 1], events[j + 2], merge_cfg):
            current = merge_dialog_events(current, events[j + 2], joiner, int(events[j + 1].get("ms", 0)))
            merged_here = True
            j += 2

        out.append(current)
        if merged_here:
            merged_groups += 1
            merged_dialog_lines += int(current.get("merged_count", 1)) - 1

        if j + 1 < len(events) and events[j + 1].get("type") == "pause":
            out.append(events[j + 1].copy())
            j += 1

        i = j + 1

    return normalize_events(out), {"enabled": True, "merged_groups": merged_groups, "merged_dialog_lines": merged_dialog_lines}
