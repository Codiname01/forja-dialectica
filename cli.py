from __future__ import annotations

import argparse
import os

from . import APP_VERSION, DEFAULT_CONFIG_FILENAME
from .audit import analyze_speaker_drift, block_on_speaker_drift, build_line_manifest
from .config import ensure_config_file, load_runtime_config, validate_runtime_config
from .corpus import run_corpus_regression
from .engine import build_audio, export_scenes, preview_events, lint_script, read_script, validate_required_tools
from .parser import build_parse_policy, filter_events_by_scene, merge_short_dialog_runs, parse_script
from .qc import QcBlockError, run_preflight_qc
from .utils import CommandError


def build_arg_parser():
    parser = argparse.ArgumentParser(description="ForjaDialógica V4.3.0: drift por contexto (escena/perfil/directiva), corpus de regresión y auditoría por línea.")
    parser.add_argument("--input-file", help="Ruta del archivo .txt del guion.")
    parser.add_argument("--output-file", help="Ruta del mp3 final.")
    parser.add_argument("--config", default=DEFAULT_CONFIG_FILENAME, help="Ruta del config_v4_3.json")
    parser.add_argument("--init-config", action="store_true", help="Crea config_v4_3.json por defecto y sale.")
    parser.add_argument("--profile", help="Perfil base a aplicar a todo el guion (ej. expositivo, socratico, intimo).")
    parser.add_argument("--list-profiles", action="store_true", help="Lista perfiles disponibles y sale.")
    parser.add_argument("--preview", action="store_true", help="Analiza el guion y muestra cómo quedaría sin generar audio.")
    parser.add_argument("--preview-json", help="Exporta el preview a JSON.")
    parser.add_argument("--corpus-dir", help="Ejecuta regresión parser/drift sobre un directorio de guiones .txt y sale.")
    parser.add_argument("--corpus-report", help="Ruta opcional para exportar el reporte del corpus a JSON.")
    parser.add_argument("--lint", action="store_true", help="Audita el guion: personajes, directivas, fallbacks, escenas y líneas problemáticas.")
    parser.add_argument("--strict", action="store_true", help="Endurece todavía más las advertencias del parser.")
    parser.add_argument("--legacy-fallback", action="store_true", help="Activa compatibilidad V3: líneas fuera de gramática caen a Narrador(auto).")
    parser.add_argument("--resume", action="store_true", help="Reanuda explícitamente desde el estado guardado.")
    parser.add_argument("--no-resume", action="store_true", help="Ignora estado previo y empieza de cero.")
    parser.add_argument("--tts-retries", type=int, help="Reintentos para edge-tts.")
    parser.add_argument("--tts-retry-wait", type=float, help="Espera inicial entre reintentos TTS.")
    parser.add_argument("--tts-retry-factor", type=float, help="Factor de backoff exponencial.")
    parser.add_argument("--tts-pause-seconds", type=float, help="Pausa entre líneas TTS generadas.")
    parser.add_argument("--tts-max-workers", type=int, help="Máximo de hilos concurrentes para edge-tts (solo líneas no cacheadas).")
    parser.add_argument("--shared-cache-dir", help="Directorio para cache global por firma.")
    parser.add_argument("--no-shared-cache", action="store_true", help="Desactiva la cache global por firma para esta corrida.")
    parser.add_argument("--clean-cache", action="store_true", help="Limpia la cache local al finalizar exitosamente.")
    parser.add_argument("--from-scene", type=int, help="Procesa desde esta escena (1-based).")
    parser.add_argument("--to-scene", type=int, help="Procesa hasta esta escena (1-based).")
    parser.add_argument("--export-scenes", action="store_true", help="Exporta cada escena como archivo separado y sale.")
    parser.add_argument("--scenes-dir", help="Directorio para exportar escenas separadas.")
    parser.add_argument("--no-loudnorm", action="store_true", help="Desactiva la normalización loudnorm final.")
    parser.add_argument("--music-file", help="Pista musical opcional para cama de fondo (override del config).")
    parser.add_argument("--music-gain-db", type=float, help="Ganancia de la música en dB (override del config).")
    parser.add_argument("--no-music", action="store_true", help="Desactiva la música aunque esté habilitada en el config.")
    parser.add_argument("--no-audio-qc", action="store_true", help="No genera el reporte de control de audio.")
    parser.add_argument("--fail-on-speaker-drift", action="store_true", help="Fuerza bloqueo si se detecta deriva dura de speaker/render.")
    parser.add_argument("--no-speaker-drift", action="store_true", help="Desactiva análisis y bloqueo de speaker drift.")
    parser.add_argument("--version", action="store_true", help="Muestra la versión del motor y sale.")
    return parser


def override_retry_defaults(args, cfg):
    if args.tts_retries is None:
        args.tts_retries = cfg.retry["tts_retries"]
    if args.tts_retry_wait is None:
        args.tts_retry_wait = cfg.retry["tts_retry_wait"]
    if args.tts_retry_factor is None:
        args.tts_retry_factor = cfg.retry["tts_retry_factor"]
    if args.tts_pause_seconds is None:
        args.tts_pause_seconds = cfg.retry["tts_pause_seconds"]
    if args.tts_max_workers is None:
        args.tts_max_workers = max(1, min(6, int(cfg.processing.get("tts_max_workers", 3))))


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.version:
        print(APP_VERSION)
        return 0

    if args.resume and args.no_resume:
        print("No puedes usar --resume y --no-resume al mismo tiempo.")
        return 1
    if args.from_scene is not None and args.to_scene is not None and args.from_scene > args.to_scene:
        print("--from-scene no puede ser mayor que --to-scene.")
        return 1

    config_path = os.path.abspath(args.config)
    if args.init_config:
        ensure_config_file(config_path)
        print(f"Config creado en: {config_path}")
        return 0

    try:
        cfg = load_runtime_config(config_path)
        validate_runtime_config(cfg)
    except ValueError as exc:
        print(str(exc))
        return 1
    override_retry_defaults(args, cfg)

    if args.list_profiles:
        print("Perfiles disponibles:")
        for name in sorted(cfg.profiles.keys()):
            print(f"- {name}")
        return 0

    if args.corpus_dir:
        report = run_corpus_regression(args.corpus_dir, cfg, strict=args.strict, legacy_fallback=args.legacy_fallback, base_profile=args.profile)
        if args.corpus_report:
            from .utils import atomic_write_json
            atomic_write_json(args.corpus_report, report)
            print(f"Reporte de corpus exportado en: {os.path.abspath(args.corpus_report)}")
        summary = report["summary"]
        print(f"Corpus analizado: {summary['parsed_ok']} ok | {summary['parse_fail']} fallos | {summary['hard_drift_files']} con drift duro")
        return 0 if summary["parse_fail"] == 0 else 1

    lines, output_file, _ = read_script(args)
    if args.profile and args.profile not in cfg.profiles:
        print(f"Perfil no encontrado: {args.profile}")
        print("Usa --list-profiles para ver perfiles disponibles.")
        return 1

    try:
        policy = build_parse_policy(cfg, strict=args.strict, legacy_fallback=args.legacy_fallback)
        events, diagnostics = parse_script(lines, cfg, base_profile=args.profile, policy=policy)
    except ValueError as exc:
        print(str(exc))
        return 1

    if args.from_scene is not None or args.to_scene is not None:
        events = filter_events_by_scene(events, args.from_scene, args.to_scene)

    try:
        events, _ = merge_short_dialog_runs(events, cfg)
    except ValueError as exc:
        print(str(exc))
        return 1

    if not any(e["type"] == "dialog" for e in events):
        print("Error: no se detectaron líneas válidas de diálogo en el rango solicitado.")
        return 1

    line_manifest_bundle = build_line_manifest(lines, events, diagnostics)
    drift_report = analyze_speaker_drift(events, line_manifest_bundle, cfg=cfg, include_meta=False)

    try:
        run_preflight_qc(events, diagnostics, cfg)
        if not args.no_speaker_drift:
            block_on_speaker_drift(drift_report, cfg, force=args.fail_on_speaker_drift)
    except QcBlockError as exc:
        print(str(exc))
        return 1

    if args.lint:
        lint_script(events, diagnostics, cfg, output_file, drift_report=drift_report)
        if not args.preview:
            return 0

    if args.preview:
        preview_events(events, diagnostics, cfg, output_file, args.preview_json, line_manifest_bundle=line_manifest_bundle, drift_report=drift_report)
        return 0

    try:
        validate_required_tools(args, cfg)
        if args.export_scenes:
            export_scenes(events, output_file, args, cfg, line_manifest_bundle=line_manifest_bundle)
            return 0
        build_audio(events, output_file, args, cfg, line_manifest_bundle=line_manifest_bundle)
        return 0
    except (ValueError, QcBlockError) as exc:
        print(str(exc))
        return 1
    except CommandError as exc:
        print(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
