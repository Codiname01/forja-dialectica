from __future__ import annotations

import json
import os

from .defaults import DEFAULT_CONFIG
from .models import RuntimeConfig
from .utils import atomic_write_json, deep_merge, normalize_text, parse_pitch_hz, parse_rate_pct


def ensure_config_file(config_path: str):
    config_path = os.path.abspath(config_path)
    if not os.path.exists(config_path):
        atomic_write_json(config_path, DEFAULT_CONFIG)


def load_runtime_config(config_path: str) -> RuntimeConfig:
    ensure_config_file(config_path)
    with open(config_path, "r", encoding="utf-8") as f:
        user_cfg = json.load(f)
    merged = deep_merge(DEFAULT_CONFIG, user_cfg)
    return RuntimeConfig(
        voices=merged["voices"],
        aliases=merged.get("aliases", {}),
        pauses=merged["pauses"],
        audio=merged["audio"],
        retry=merged["retry"],
        processing=merged.get("processing", {}),
        shared_cache=merged.get("shared_cache", {}),
        music=merged.get("music", {}),
        merge=merged.get("merge", {}),
        qc=merged.get("qc", {}),
        parser=merged.get("parser", {}),
        logging=merged.get("logging", {}),
        speaker_drift=merged.get("speaker_drift", {}),
        corpus=merged.get("corpus", {}),
        limits=merged["limits"],
        style_rules={normalize_text(k): v for k, v in merged.get("style_rules", {}).items()},
        style_aliases={normalize_text(k): normalize_text(v) for k, v in merged.get("style_aliases", {}).items()},
        profiles=merged.get("profiles", {}),
        config_path=os.path.abspath(config_path),
    )


def validate_runtime_config(cfg: RuntimeConfig):
    errors = []

    for name, voice in cfg.voices.items():
        try:
            pitch = parse_pitch_hz(voice.get("pitch", "+0Hz"))
            rate = parse_rate_pct(voice.get("rate", "+0%"))
        except Exception as exc:
            errors.append(f"Voz {name}: {exc}")
            continue
        if not voice.get("id"):
            errors.append(f"Voz {name}: falta id")
        if not (cfg.limits["pitch_min_hz"] <= pitch <= cfg.limits["pitch_max_hz"]):
            errors.append(f"Voz {name}: pitch fuera de límites -> {voice.get('pitch')}")
        if not (cfg.limits["rate_min_pct"] <= rate <= cfg.limits["rate_max_pct"]):
            errors.append(f"Voz {name}: rate fuera de límites -> {voice.get('rate')}")

    for alias, target in cfg.aliases.items():
        if target not in cfg.voices:
            errors.append(f"Alias {alias}: apunta a voz inexistente -> {target}")

    valid_styles = set(cfg.style_rules.keys())
    for alias, target in cfg.style_aliases.items():
        if target not in valid_styles:
            errors.append(f"Alias de estilo {alias}: apunta a estilo inexistente -> {target}")

    for profile_name, profile in cfg.profiles.items():
        for style_name in profile.get("global", []):
            resolved = cfg.style_aliases.get(normalize_text(style_name), normalize_text(style_name))
            if resolved not in valid_styles:
                errors.append(f"Perfil {profile_name}: estilo global no existe -> {style_name}")
        for speaker, styles in profile.get("speakers", {}).items():
            if speaker not in cfg.voices:
                errors.append(f"Perfil {profile_name}: speaker no existe -> {speaker}")
            for style_name in styles:
                resolved = cfg.style_aliases.get(normalize_text(style_name), normalize_text(style_name))
                if resolved not in valid_styles:
                    errors.append(f"Perfil {profile_name}: estilo no existe para {speaker} -> {style_name}")

    parser_cfg = cfg.parser or {}
    try:
        max_pause = int(parser_cfg.get("max_pause_ms", 30000))
        if max_pause <= 0:
            errors.append("parser.max_pause_ms debe ser > 0")
    except Exception:
        errors.append("parser.max_pause_ms inválido")

    qc_cfg = cfg.qc or {}
    try:
        int(qc_cfg.get("max_warnings", 0))
        int(qc_cfg.get("max_fallbacks", 0))
    except Exception:
        errors.append("qc.max_warnings / qc.max_fallbacks inválidos")

    drift_cfg = cfg.speaker_drift or {}
    for key in [
        "enabled",
        "block_on_multiple_voice_ids",
        "block_on_render_meta_mismatch",
        "block_on_same_context_render_conflict",
        "warn_on_multiple_render_variants",
        "allow_style_change_between_scenes",
        "allow_style_change_between_profiles",
        "allow_style_change_on_directives",
        "warn_on_cross_context_render_shift",
    ]:
        if key in drift_cfg and not isinstance(drift_cfg.get(key), bool):
            errors.append(f"speaker_drift.{key} debe ser booleano")

    corpus_cfg = cfg.corpus or {}
    if "glob" in corpus_cfg and not isinstance(corpus_cfg.get("glob"), str):
        errors.append("corpus.glob debe ser texto")
    if "include_hidden" in corpus_cfg and not isinstance(corpus_cfg.get("include_hidden"), bool):
        errors.append("corpus.include_hidden debe ser booleano")

    if errors:
        raise ValueError("Config inválido\n- " + "\n- ".join(errors))
