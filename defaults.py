from __future__ import annotations

DEFAULT_CONFIG = {
  "voices": {
    "Alex": {"id": "es-PE-AlexNeural", "pitch": "+0Hz", "rate": "+5%"},
    "Camila": {"id": "es-PE-CamilaNeural", "pitch": "+0Hz", "rate": "+0%"},
    "Marcelo": {"id": "es-BO-MarceloNeural", "pitch": "-15Hz", "rate": "-10%"},
    "Narrador": {"id": "es-PA-RobertoNeural", "pitch": "-12Hz", "rate": "-10%"},
    "Protagonista": {"id": "es-PE-AlexNeural", "pitch": "-8Hz", "rate": "-5%"},
    "Aparato": {"id": "es-NI-FedericoNeural", "pitch": "-34Hz", "rate": "-22%"},
    "Aparato-Iglesia": {"id": "es-NI-FedericoNeural", "pitch": "-38Hz", "rate": "-24%"},
    "Aparato-Empresa": {"id": "es-NI-FedericoNeural", "pitch": "-32Hz", "rate": "-20%"}
  },
  "aliases": {
    "Juez": "Narrador",
    "Sombra": "Marcelo",
    "Anciano": "Aparato-Iglesia",
    "Gerente": "Aparato-Empresa"
  },
  "pauses": {
    "short_ms": 350,
    "medium_ms": 700,
    "scene_ms": 1200
  },
  "audio": {
    "sample_rate": 24000,
    "channels": 1,
    "final_bitrate": "160k",
    "loudnorm": {"enabled": True, "I": -16, "LRA": 11, "TP": -1.5}
  },
  "retry": {
    "tts_retries": 6,
    "tts_retry_wait": 4.0,
    "tts_retry_factor": 1.8,
    "tts_pause_seconds": 1.2
  },
  "processing": {
    "tts_max_workers": 3,
    "default_lint_max_line_chars": 260,
    "default_words_per_minute": 150
  },
  "shared_cache": {"enabled": True, "dir": ""},
  "music": {
    "enabled": False,
    "file": "",
    "mode": "loop",
    "gain_db": -24.0,
    "fade_in_ms": 1200,
    "fade_out_ms": 1800,
    "apply_loudnorm_on_final_mix": True,
    "ducking": {
      "enabled": True,
      "threshold": 0.05,
      "ratio": 8.0,
      "attack_ms": 20.0,
      "release_ms": 350.0,
      "makeup": 1.0
    }
  },
  "merge": {
    "enabled": True,
    "max_words_per_line": 10,
    "max_chars_per_line": 72,
    "max_combined_words": 22,
    "max_combined_chars": 160,
    "max_pause_ms_between": 450,
    "joiner": " ",
    "preserve_sentence_boundary": True
  },
  "qc": {
    "enabled": True,
    "dialog_ratio_min": 0.45,
    "dialog_ratio_max": 2.4,
    "min_dialog_duration_sec": 0.25,
    "block_on_warnings": True,
    "block_on_missing_audio": True,
    "max_warnings": 0,
    "block_on_fallbacks": True,
    "max_fallbacks": 0,

    "brief_emphatic_enabled": True,
    "brief_emphatic_word_max": 2,
    "brief_emphatic_char_max": 18,
    "brief_emphatic_ratio_max": 5.6,
    "brief_emphatic_min_dialog_duration_sec": 0.10,
    "brief_emphatic_block": False,
    "brief_emphatic_max_warnings": 999
  },
  "parser": {
    "allow_narrator_fallback": False,
    "allow_unknown_speakers": False,
    "allow_unknown_production_tokens": False,
    "allow_unknown_editorial_markers": True,
    "max_pause_ms": 30000
  },
  "logging": {"enabled": True, "level": "INFO"},
  "limits": {
    "pitch_min_hz": -80,
    "pitch_max_hz": 80,
    "rate_min_pct": -70,
    "rate_max_pct": 70
  },
  "style_rules": {
    "mas grave": {"pitch_hz": -14, "rate_pct": -4},
    "sin apuro": {"rate_pct": -10},
    "mas tenso": {"rate_pct": 6},
    "bloque intimo": {"pitch_hz": -2, "rate_pct": -5},
    "bloque tenso": {"rate_pct": 5},
    "grave": {"pitch_hz": -8},
    "lento": {"rate_pct": -10},
    "ominoso": {"pitch_hz": -5, "rate_pct": -6},
    "seguro": {"rate_pct": -3},
    "sobrio": {"pitch_hz": -1, "rate_pct": -4},
    "seco": {"pitch_hz": -2, "rate_pct": -5},
    "preciso": {"rate_pct": 3},
    "filudo": {"pitch_hz": 1, "rate_pct": 5},
    "firme": {"pitch_hz": -1, "rate_pct": -2},
    "inquisitiva": {"rate_pct": 4},
    "calida": {"pitch_hz": 2, "rate_pct": 2},
    "serena": {"rate_pct": -3}
  },
  "style_aliases": {
    "bloque íntimo": "bloque intimo",
    "bloque mas intimo": "bloque intimo",
    "bloque más íntimo": "bloque intimo",
    "bloque mas tenso": "bloque tenso",
    "bloque más tenso": "bloque tenso",

    "apertura de la coartada": "mas tenso",
    "empresa e iglesia se defienden": "mas tenso",
    "guerra de mediaciones": "mas tenso",
    "bisagra larga": "preciso",
    "centro negro": "mas tenso",
    "remate final": "mas tenso",

    "camila inquisitiva": "inquisitiva",
    "alex preciso": "preciso",
    "aparato ominoso": "ominoso",
    "protagonista serena": "serena",
    "camila calida": "calida"
  },
  "profiles": {
    "expositivo": {
      "global": ["bloque tenso"],
      "speakers": {
        "Narrador": ["grave", "lento", "serena"],
        "Alex": ["seco", "preciso"],
        "Camila": ["firme", "calida"],
        "Marcelo": ["filudo"]
      }
    },
    "socratico": {
      "global": ["bloque tenso"],
      "speakers": {
        "Narrador": ["grave", "lento"],
        "Camila": ["firme", "inquisitiva"],
        "Aparato": ["mas grave", "lento", "ominoso"],
        "Aparato-Iglesia": ["mas grave", "lento", "ominoso"],
        "Aparato-Empresa": ["mas grave", "lento", "ominoso"],
        "Alex": ["seco", "preciso"],
        "Marcelo": ["filudo"]
      }
    },
    "intimo": {
      "global": ["bloque intimo"],
      "speakers": {
        "Narrador": ["grave", "serena"],
        "Marcelo": ["sobrio"],
        "Camila": ["serena", "calida"],
        "Protagonista": ["serena"]
      }
    }
  },
  "speaker_drift": {
    "enabled": True,
    "block_on_multiple_voice_ids": True,
    "block_on_render_meta_mismatch": True,
    "block_on_same_context_render_conflict": True,
    "warn_on_multiple_render_variants": True,
    "allow_style_change_between_scenes": True,
    "allow_style_change_between_profiles": True,
    "allow_style_change_on_directives": True,
    "warn_on_cross_context_render_shift": False
  },
  "corpus": {"glob": "**/*.txt", "include_hidden": False}
}
