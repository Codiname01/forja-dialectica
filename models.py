from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RuntimeConfig:
    voices: dict
    aliases: dict
    pauses: dict
    audio: dict
    retry: dict
    processing: dict
    shared_cache: dict
    music: dict
    merge: dict
    qc: dict
    parser: dict
    logging: dict
    speaker_drift: dict
    corpus: dict
    limits: dict
    style_rules: dict
    style_aliases: dict
    profiles: dict
    config_path: str


@dataclass
class ParseDiagnostics:
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    fallback_lines: list[dict[str, Any]] = field(default_factory=list)
    possible_unknown_speakers: list[dict[str, Any]] = field(default_factory=list)
    long_lines: list[dict[str, Any]] = field(default_factory=list)
    production_directives: list[dict[str, Any]] = field(default_factory=list)
    scene_stats: dict[int, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "warnings": self.warnings,
            "errors": self.errors,
            "fallback_lines": self.fallback_lines,
            "possible_unknown_speakers": self.possible_unknown_speakers,
            "long_lines": self.long_lines,
            "production_directives": self.production_directives,
            "scene_stats": self.scene_stats,
        }


@dataclass
class ParsePolicy:
    allow_narrator_fallback: bool
    allow_unknown_speakers: bool
    allow_unknown_production_tokens: bool
    allow_unknown_editorial_markers: bool
    max_pause_ms: int
    strict: bool = False
