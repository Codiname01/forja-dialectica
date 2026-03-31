from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog

from . import APP_VERSION, STATE_VERSION
from .audit import analyze_speaker_drift, block_on_speaker_drift, export_line_manifest, mark_exported, mark_qc_results, mark_render_status
from .models import RuntimeConfig
from .parser import estimate_scene_duration_seconds, split_events_by_scene
from .qc import block_on_audio_qc, build_audio_qc_report
from .utils import CommandError, atomic_write_json, ffprobe_duration_seconds, is_retryable_tts_error, require_tool, resolve_relative_path, run_cmd


def pick_input_file():
    root = tk.Tk()
    root.withdraw()
    path = filedialog.askopenfilename(
        title="Selecciona el guion dialogado",
        filetypes=[("Archivos de texto", "*.txt"), ("Todos los archivos", "*.*")],
    )
    root.destroy()
    return path


def ask_mode():
    print("=== MODO DIÁLOGO / TEATRO RADIAL V4.3.0 ===")
    print("1. Cargar archivo .txt")
    print("2. Pegar diálogo en consola")
    return input("Elige modo (1 o 2): ").strip()


def read_script(args):
    if args.input_file:
        path = os.path.abspath(args.input_file)
        if not os.path.exists(path):
            raise FileNotFoundError(f"No existe el archivo: {path}")
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        base_name = os.path.splitext(os.path.basename(path))[0]
        out_dir = os.path.dirname(path)
        output_file = args.output_file or os.path.join(out_dir, f"{base_name}_DIALOGO_FINAL.mp3")
        return lines, os.path.abspath(output_file), path

    mode = ask_mode()
    if mode == "1":
        path = pick_input_file()
        if not path:
            raise SystemExit(0)
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        base_name = os.path.splitext(os.path.basename(path))[0]
        out_dir = os.path.dirname(path)
        output_file = args.output_file or os.path.join(out_dir, f"{base_name}_DIALOGO_FINAL.mp3")
        return lines, os.path.abspath(output_file), os.path.abspath(path)
    if mode == "2":
        print("\nPega tu diálogo. Finaliza con Ctrl+Z y Enter (Windows) o Ctrl+D (Linux/macOS):\n")
        text = sys.stdin.read()
        lines = text.splitlines()
        base_name = f"Dialogo_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        out_dir = os.getcwd()
        output_file = args.output_file or os.path.join(out_dir, f"{base_name}_DIALOGO_FINAL.mp3")
        return lines, os.path.abspath(output_file), None
    raise ValueError("Modo inválido.")


def get_run_paths(output_file):
    base_name = os.path.splitext(os.path.basename(output_file))[0]
    out_dir = os.path.dirname(output_file)
    cache_dir = os.path.join(out_dir, f"{base_name}_cache")
    state_path = os.path.join(out_dir, f"{base_name}_state.json")
    manifest_path = os.path.join(out_dir, f"{base_name}_manifest.json")
    qc_path = os.path.join(out_dir, f"{base_name}_audio_qc.json")
    line_manifest_path = os.path.join(out_dir, f"{base_name}_line_manifest.json")
    drift_path = os.path.join(out_dir, f"{base_name}_speaker_drift.json")
    return out_dir, base_name, cache_dir, state_path, manifest_path, qc_path, line_manifest_path, drift_path


def make_state_template(output_file, events, args, cache_dir):
    return {
        "version": STATE_VERSION,
        "app_version": APP_VERSION,
        "output_file": output_file,
        "cache_dir": cache_dir,
        "total_events": len(events),
        "total_dialogs": sum(1 for e in events if e["type"] == "dialog"),
        "completed_dialogs": 0,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "settings": {
            "strict": bool(getattr(args, "strict", False)),
            "legacy_fallback": bool(getattr(args, "legacy_fallback", False)),
            "tts_pause_seconds": args.tts_pause_seconds,
            "tts_retries": args.tts_retries,
            "tts_retry_wait": args.tts_retry_wait,
            "tts_retry_factor": args.tts_retry_factor,
            "tts_max_workers": args.tts_max_workers,
            "music_enabled": not bool(getattr(args, "no_music", False)),
            "music_file": getattr(args, "music_file", None),
            "audio_qc": not bool(getattr(args, "no_audio_qc", False)),
            "speaker_drift": not bool(getattr(args, "no_speaker_drift", False)),
        },
    }


def load_state(state_path):
    if not os.path.exists(state_path):
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"ADVERTENCIA: no se pudo leer el estado previo ({exc}). Se iniciará desde cero.")
        return None


def save_state(state_path, state):
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    atomic_write_json(state_path, state)


def should_resume(args, state):
    if args.no_resume:
        return False
    if args.resume:
        return True
    return state is not None


def get_dialog_cache_meta_path(wav_path: str) -> str:
    return wav_path + ".meta.json"


def is_cached_dialog_valid(wav_path: str, signature: str) -> bool:
    meta_path = get_dialog_cache_meta_path(wav_path)
    if not (os.path.exists(wav_path) and os.path.getsize(wav_path) > 0 and os.path.exists(meta_path)):
        return False
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        return meta.get("signature") == signature
    except Exception:
        return False


def write_dialog_cache_meta(wav_path: str, signature: str, extra=None):
    payload = {"signature": signature, "updated_at": datetime.now().isoformat(timespec="seconds")}
    if extra:
        payload.update(extra)
    atomic_write_json(get_dialog_cache_meta_path(wav_path), payload)


def get_shared_cache_root(cfg: RuntimeConfig, args) -> str | None:
    if getattr(args, "no_shared_cache", False):
        return None
    enabled = bool(cfg.shared_cache.get("enabled", True))
    if not enabled:
        return None
    raw_dir = getattr(args, "shared_cache_dir", None) or cfg.shared_cache.get("dir") or os.path.join(os.path.expanduser("~"), ".dialogo_prod_cache")
    shared_dir = os.path.abspath(os.path.expanduser(raw_dir))
    os.makedirs(shared_dir, exist_ok=True)
    return shared_dir


def get_shared_signature_paths(shared_root: str, signature: str):
    bucket = os.path.join(shared_root, signature[:2])
    os.makedirs(bucket, exist_ok=True)
    wav_path = os.path.join(bucket, f"{signature}.wav")
    meta_path = wav_path + ".meta.json"
    return wav_path, meta_path


def is_shared_signature_valid(shared_root: str | None, signature: str) -> bool:
    if not shared_root:
        return False
    wav_path, meta_path = get_shared_signature_paths(shared_root, signature)
    if not (os.path.exists(wav_path) and os.path.getsize(wav_path) > 0 and os.path.exists(meta_path)):
        return False
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        return meta.get("signature") == signature
    except Exception:
        return False


def materialize_signature_to_run_cache(shared_root: str | None, signature: str, run_wav_path: str) -> bool:
    if not is_shared_signature_valid(shared_root, signature):
        return False
    shared_wav, shared_meta = get_shared_signature_paths(shared_root, signature)
    os.makedirs(os.path.dirname(run_wav_path), exist_ok=True)
    shutil.copy2(shared_wav, run_wav_path)
    shutil.copy2(shared_meta, get_dialog_cache_meta_path(run_wav_path))
    return True


def publish_run_cache_to_shared(shared_root: str | None, signature: str, run_wav_path: str, extra=None):
    if not shared_root or not os.path.exists(run_wav_path) or os.path.getsize(run_wav_path) <= 0:
        return
    shared_wav, shared_meta = get_shared_signature_paths(shared_root, signature)
    shutil.copy2(run_wav_path, shared_wav)
    payload = {"signature": signature, "updated_at": datetime.now().isoformat(timespec="seconds")}
    if extra:
        payload.update(extra)
    atomic_write_json(shared_meta, payload)


def create_silence_wav(ms, output_path, cfg: RuntimeConfig):
    seconds = max(ms / 1000.0, 0.05)
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi", "-i", f"anullsrc=r={cfg.audio['sample_rate']}:cl=mono",
        "-t", str(seconds), "-ar", str(cfg.audio["sample_rate"]), "-ac", str(cfg.audio["channels"]), output_path,
    ]
    run_cmd(cmd)


def synthesize_dialog_line(event, mp3_path, args):
    render = event["render"]
    cmd = [
        "edge-tts", "--voice", render["id"], "--pitch", render["pitch"], "--rate", render["rate"],
        "--text", event["text"], "--write-media", mp3_path,
    ]
    run_cmd(cmd, retries=args.tts_retries, retry_wait=args.tts_retry_wait, retry_factor=args.tts_retry_factor, retry_if=is_retryable_tts_error)


def convert_to_wav(input_audio, output_wav, cfg: RuntimeConfig):
    cmd = ["ffmpeg", "-y", "-i", input_audio, "-ar", str(cfg.audio["sample_rate"]), "-ac", str(cfg.audio["channels"]), output_wav]
    run_cmd(cmd)


def build_ffmpeg_voice_output_cmd(cfg: RuntimeConfig, input_concat: str, output_file: str, apply_loudnorm: bool):
    cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", input_concat, "-ar", str(cfg.audio["sample_rate"]), "-ac", str(cfg.audio["channels"])]
    if apply_loudnorm:
        ln = cfg.audio.get("loudnorm", {})
        cmd += ["-af", f"loudnorm=I={ln.get('I', -16)}:LRA={ln.get('LRA', 11)}:TP={ln.get('TP', -1.5)}"]
    cmd += ["-b:a", cfg.audio["final_bitrate"], output_file]
    return cmd


def export_manifest(manifest_path: str, events: list, cfg: RuntimeConfig, extra=None):
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "app_version": APP_VERSION,
        "config_path": cfg.config_path,
        "events": [],
        "extra": extra or {},
    }
    for idx, event in enumerate(events):
        if event["type"] != "dialog":
            continue
        payload["events"].append({
            "index": idx,
            "line_no": event.get("line_no"),
            "scene_index": event.get("scene_index"),
            "speaker": event["speaker"],
            "speaker_source": event.get("speaker_source", event["speaker"]),
            "text": event["text"],
            "voice_id": event["render"]["id"],
            "pitch": event["render"]["pitch"],
            "rate": event["render"]["rate"],
            "profiles": event.get("active_profiles", []),
            "fallback": bool(event.get("fallback", False)),
            "signature": event["signature"],
            "wav_out": event.get("wav_out"),
            "merged_count": event.get("merged_count", 1),
            "merged_line_nos": event.get("source_line_nos", [event.get("line_no")]),
        })
    atomic_write_json(manifest_path, payload)


def get_music_settings(cfg: RuntimeConfig, args) -> dict | None:
    if getattr(args, "no_music", False):
        return None
    music_cfg = dict(cfg.music or {})
    if getattr(args, "music_file", None):
        music_cfg["file"] = args.music_file
        music_cfg["enabled"] = True
    if getattr(args, "music_gain_db", None) is not None:
        music_cfg["gain_db"] = args.music_gain_db
        music_cfg["enabled"] = True
    if not bool(music_cfg.get("enabled", False)):
        return None

    music_file = resolve_relative_path(str(music_cfg.get("file", "")), Path(cfg.config_path).parent)
    if not music_file:
        raise ValueError("music.enabled=true pero falta music.file")
    if not os.path.exists(music_file):
        raise ValueError(f"No existe el archivo musical: {music_file}")

    music_cfg["resolved_file"] = music_file
    music_cfg["mode"] = str(music_cfg.get("mode", "loop")).strip().lower() or "loop"
    return music_cfg


def build_ffmpeg_music_mix_cmd(cfg: RuntimeConfig, voice_input: str, music_cfg: dict, output_file: str):
    duration = ffprobe_duration_seconds(voice_input)
    if duration is None or duration <= 0:
        raise ValueError(f"No se pudo medir la duración de la voz maestra: {voice_input}")

    gain_db = float(music_cfg.get("gain_db", -24.0))
    fade_in = max(0.0, float(music_cfg.get("fade_in_ms", 0)) / 1000.0)
    fade_out = max(0.0, float(music_cfg.get("fade_out_ms", 0)) / 1000.0)
    mode = str(music_cfg.get("mode", "loop")).strip().lower()
    if mode not in {"loop", "once"}:
        raise ValueError(f"music.mode inválido: {mode}")

    duck_cfg = music_cfg.get("ducking", {}) or {}
    duck_enabled = bool(duck_cfg.get("enabled", True))
    filter_parts = []

    bg_chain = [f"volume={gain_db}dB"]
    if fade_in > 0:
        bg_chain.append(f"afade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        fade_out_start = max(duration - fade_out, 0.0)
        bg_chain.append(f"afade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}")
    if mode == "loop":
        bg_chain.append(f"atrim=0:{duration:.3f}")
    filter_parts.append(f"[1:a]{','.join(bg_chain)}[bgprep]")

    if duck_enabled:
        threshold = float(duck_cfg.get("threshold", 0.05))
        ratio = float(duck_cfg.get("ratio", 8.0))
        attack = float(duck_cfg.get("attack_ms", 20.0))
        release = float(duck_cfg.get("release_ms", 350.0))
        makeup = float(duck_cfg.get("makeup", 1.0))
        filter_parts.append(f"[bgprep][0:a]sidechaincompress=threshold={threshold}:ratio={ratio}:attack={attack}:release={release}:makeup={makeup}[bgduck]")
        filter_parts.append("[0:a][bgduck]amix=inputs=2:normalize=0:dropout_transition=0[mix]")
    else:
        filter_parts.append("[0:a][bgprep]amix=inputs=2:normalize=0:dropout_transition=0[mix]")

    apply_final_loudnorm = bool(cfg.audio.get("loudnorm", {}).get("enabled", False)) and bool(music_cfg.get("apply_loudnorm_on_final_mix", True))
    if apply_final_loudnorm:
        ln = cfg.audio.get("loudnorm", {})
        filter_parts.append(f"[mix]loudnorm=I={ln.get('I', -16)}:LRA={ln.get('LRA', 11)}:TP={ln.get('TP', -1.5)}[outa]")
        out_label = "[outa]"
    else:
        out_label = "[mix]"

    cmd = ["ffmpeg", "-y", "-i", voice_input]
    if mode == "loop":
        cmd += ["-stream_loop", "-1", "-i", music_cfg["resolved_file"]]
    else:
        cmd += ["-i", music_cfg["resolved_file"]]
    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", out_label,
        "-t", f"{duration:.3f}",
        "-ar", str(cfg.audio["sample_rate"]),
        "-ac", str(cfg.audio["channels"]),
        "-b:a", cfg.audio["final_bitrate"],
        output_file,
    ]
    return cmd, duration, apply_final_loudnorm


def synthesize_event_to_cache(event, wav_out, cache_dir, cfg: RuntimeConfig, args, shared_root=None):
    mp3_raw = os.path.join(cache_dir, f"raw_{event['cache_index']:04d}.mp3")
    synthesize_dialog_line(event, mp3_raw, args)
    convert_to_wav(mp3_raw, wav_out, cfg)
    meta_extra = {"render": event.get("render", {}), "speaker": event.get("speaker"), "app_version": APP_VERSION}
    write_dialog_cache_meta(wav_out, event["signature"], extra=meta_extra)
    publish_run_cache_to_shared(shared_root, event["signature"], wav_out, extra=meta_extra)
    time.sleep(args.tts_pause_seconds)
    return wav_out


def build_audio(events, output_file, args, cfg: RuntimeConfig, line_manifest_bundle: dict | None = None):
    out_dir, base_name, cache_dir, state_path, manifest_path, qc_path, line_manifest_path, drift_path = get_run_paths(output_file)
    os.makedirs(cache_dir, exist_ok=True)
    shared_root = get_shared_cache_root(cfg, args)
    music_cfg = get_music_settings(cfg, args)
    line_manifest_bundle = line_manifest_bundle or {"generated_at": datetime.now().isoformat(timespec="seconds"), "summary": {}, "lines": []}

    old_state = load_state(state_path)
    state = old_state if should_resume(args, old_state) and old_state is not None else make_state_template(output_file, events, args, cache_dir)
    state["app_version"] = APP_VERSION
    state["shared_cache_root"] = shared_root
    state["line_manifest_path"] = line_manifest_path
    state["speaker_drift_path"] = drift_path
    state["music"] = {
        "enabled": bool(music_cfg),
        "file": music_cfg.get("resolved_file") if music_cfg else None,
        "mode": music_cfg.get("mode") if music_cfg else None,
        "gain_db": music_cfg.get("gain_db") if music_cfg else None,
    }
    save_state(state_path, state)

    segments = []
    total_dialogs = sum(1 for e in events if e["type"] == "dialog")
    for idx, event in enumerate(events):
        event["cache_index"] = idx
        if event["type"] == "dialog":
            wav_path = os.path.join(cache_dir, f"seg_{idx:04d}.wav")
            event["wav_out"] = wav_path
            segments.append(wav_path)
        else:
            wav_path = os.path.join(cache_dir, f"pause_{idx:04d}.wav")
            event["wav_out"] = wav_path
            segments.append(wav_path)
            if not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
                create_silence_wav(event["ms"], wav_path, cfg)

    reused_local = 0
    reused_shared = 0
    pending_unique = []
    duplicate_waiters = {}
    seen_pending_signatures = {}

    for event in events:
        if event["type"] != "dialog":
            continue
        if is_cached_dialog_valid(event["wav_out"], event["signature"]):
            reused_local += 1
            mark_render_status(line_manifest_bundle, event, "reused_local", cache_source="local")
            continue
        if materialize_signature_to_run_cache(shared_root, event["signature"], event["wav_out"]):
            reused_shared += 1
            mark_render_status(line_manifest_bundle, event, "reused_shared", cache_source="shared")
            continue
        sig = event["signature"]
        if sig in seen_pending_signatures:
            duplicate_waiters.setdefault(sig, []).append(event)
        else:
            seen_pending_signatures[sig] = event
            pending_unique.append(event)

    if reused_local:
        print(f"Reutilizando {reused_local} diálogos desde cache local...")
    if reused_shared:
        print(f"Reutilizando {reused_shared} diálogos desde cache global por firma...")

    if pending_unique:
        print(f"Forjando {len(pending_unique)} firmas nuevas con hasta {args.tts_max_workers} hilos...")
        completed = reused_local + reused_shared
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.tts_max_workers) as executor:
            future_map = {executor.submit(synthesize_event_to_cache, event, event["wav_out"], cache_dir, cfg, args, shared_root): event for event in pending_unique}
            for future in concurrent.futures.as_completed(future_map):
                event = future_map[future]
                future.result()
                mark_render_status(line_manifest_bundle, event, "rendered_new", cache_source="fresh")
                sig = event["signature"]
                meta_extra = {"render": event.get("render", {}), "speaker": event.get("speaker"), "app_version": APP_VERSION}
                for dup in duplicate_waiters.get(sig, []):
                    shutil.copy2(event["wav_out"], dup["wav_out"])
                    write_dialog_cache_meta(dup["wav_out"], dup["signature"], extra=meta_extra)
                    mark_render_status(line_manifest_bundle, dup, "copied_duplicate", cache_source="duplicate")
                produced_now = 1 + len(duplicate_waiters.get(sig, []))
                completed += produced_now
                print(f"[{completed}/{total_dialogs}] Voz lista: {event['speaker']} (línea {event.get('line_no', '?')}) | firma x{produced_now}")
                state["completed_dialogs"] = completed
                save_state(state_path, state)
    else:
        print("No hay diálogos nuevos que forjar: todo salió de cache.")
        state["completed_dialogs"] = total_dialogs
        save_state(state_path, state)

    concat_list = os.path.join(cache_dir, "concat_list.txt")
    with open(concat_list, "w", encoding="utf-8") as f:
        for seg in segments:
            safe_seg = seg.replace(os.sep, "/").replace("'", r"'\''")
            f.write(f"file '{safe_seg}'\n")

    print("\nEnsamblando diálogo final...")
    apply_loudnorm = bool(cfg.audio.get("loudnorm", {}).get("enabled", False)) and not args.no_loudnorm

    voice_master = os.path.join(cache_dir, f"{base_name}_voice_master.mp3") if music_cfg else output_file
    cmd = build_ffmpeg_voice_output_cmd(cfg, concat_list, voice_master, apply_loudnorm and not bool(music_cfg))
    run_cmd(cmd)

    music_applied = False
    mix_duration = None
    final_loudnorm_applied = apply_loudnorm and not bool(music_cfg)
    if music_cfg:
        print("Aplicando cama musical y ducking...")
        mix_cmd, mix_duration, music_loudnorm = build_ffmpeg_music_mix_cmd(cfg, voice_master, music_cfg, output_file)
        run_cmd(mix_cmd)
        music_applied = True
        final_loudnorm_applied = music_loudnorm

    mark_exported(line_manifest_bundle, events, exported_ok=True)

    qc_payload = None
    if not getattr(args, "no_audio_qc", False) and bool(cfg.qc.get("enabled", True)):
        qc_payload = build_audio_qc_report(qc_path, events, output_file, cfg)
        mark_qc_results(line_manifest_bundle, qc_payload)

    drift_report = analyze_speaker_drift(events, line_manifest_bundle, cfg=cfg, include_meta=not getattr(args, "no_speaker_drift", False))
    export_line_manifest(line_manifest_path, line_manifest_bundle)
    atomic_write_json(drift_path, drift_report)

    export_manifest(
        manifest_path,
        events,
        cfg,
        extra={
            "loudnorm_applied": final_loudnorm_applied,
            "tts_max_workers": args.tts_max_workers,
            "shared_cache_root": shared_root,
            "reused_local": reused_local,
            "reused_shared": reused_shared,
            "unique_signatures_rendered": len(pending_unique),
            "qc_path": qc_path if qc_payload else None,
            "line_manifest_path": line_manifest_path,
            "speaker_drift_path": drift_path,
            "music_applied": music_applied,
            "music_file": music_cfg.get("resolved_file") if music_cfg else None,
            "music_mode": music_cfg.get("mode") if music_cfg else None,
            "music_gain_db": music_cfg.get("gain_db") if music_cfg else None,
            "mix_duration_sec": None if mix_duration is None else round(mix_duration, 3),
            "speaker_drift_hard_problems": drift_report.get("summary", {}).get("hard_problem_count", 0),
        },
    )

    if qc_payload:
        block_on_audio_qc(qc_payload, cfg)
    if not getattr(args, "no_speaker_drift", False):
        block_on_speaker_drift(drift_report, cfg, force=getattr(args, "fail_on_speaker_drift", False))

    state["completed_dialogs"] = total_dialogs
    state["qc_path"] = qc_path if qc_payload else None
    state["music_applied"] = music_applied
    save_state(state_path, state)

    print(f"\nProceso finalizado. Audio listo en:\n{output_file}")
    print(f"Cache preservada en:\n{cache_dir}")
    if shared_root:
        print(f"Cache global por firma:\n{shared_root}")
    print(f"Estado guardado en:\n{state_path}")
    print(f"Manifiesto exportado en:\n{manifest_path}")
    print(f"Manifiesto por línea:\n{line_manifest_path}")
    print(f"Reporte de speaker drift:\n{drift_path}")
    if music_cfg:
        print(f"Música aplicada desde:\n{music_cfg['resolved_file']}")
    if qc_payload:
        print(f"Reporte de control de audio:\n{qc_path}")
        if qc_payload.get("warning_count"):
            print(f"ADVERTENCIA: QC detectó {qc_payload['warning_count']} posibles anomalías.")

    if args.clean_cache:
        try:
            shutil.rmtree(cache_dir)
            print("Cache eliminada por --clean-cache")
        except Exception as exc:
            print(f"No se pudo limpiar cache: {exc}")


def preview_events(events: list, diagnostics, cfg: RuntimeConfig, output_file: str, preview_json: str | None, line_manifest_bundle: dict | None = None, drift_report: dict | None = None):
    dialogs = [e for e in events if e["type"] == "dialog"]
    pauses = [e for e in events if e["type"] == "pause"]
    fallback_count = sum(1 for e in dialogs if e.get("fallback"))
    speaker_counts = {}
    for e in dialogs:
        speaker_counts[e["speaker"]] = speaker_counts.get(e["speaker"], 0) + 1

    print("\n=== PREVIEW DE PRODUCCIÓN V4.3.0 ===")
    print(f"Config: {cfg.config_path}")
    print(f"Salida estimada: {output_file}")
    print(f"Eventos: {len(events)} | Diálogos: {len(dialogs)} | Pausas: {len(pauses)}")
    print(f"Fallback a Narrador: {fallback_count}")
    merged_groups = sum(1 for e in dialogs if int(e.get("merged_count", 1)) > 1)
    merged_lines = sum(max(int(e.get("merged_count", 1)) - 1, 0) for e in dialogs)
    if merged_groups:
        print(f"Fusión de líneas cortas: grupos={merged_groups} | líneas absorbidas={merged_lines}")
    if drift_report:
        print(f"Speaker drift: hard={drift_report['summary']['hard_problem_count']} | soft={drift_report['summary']['soft_problem_count']} | legit={drift_report['summary'].get('legitimate_style_shift_count', 0)}")
    print("\nPersonajes detectados:")
    for speaker, count in sorted(speaker_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"- {speaker}: {count}")

    print("\nEscenas detectadas:")
    for idx in sorted(diagnostics.scene_stats.keys()):
        stat = diagnostics.scene_stats[idx]
        est = estimate_scene_duration_seconds(stat, cfg)
        print(f"- Escena {idx:02d}: diálogos={stat['dialogs']} | fallbacks={stat['fallbacks']} | duración estimada≈{est/60:.1f} min")

    print("\nMuestra de render (primeros 12 diálogos):")
    for idx, event in enumerate(dialogs[:12], start=1):
        profiles = ", ".join(event.get("active_profiles", [])) or "—"
        text_preview = event["text"][:58] + ("..." if len(event["text"]) > 58 else "")
        merge_tag = ""
        if int(event.get("merged_count", 1)) > 1:
            merge_tag = f" | merge x{event.get('merged_count', 1)}"
        print(f"{idx:02d}. L{event.get('line_no', '?')} E{event.get('scene_index', '?')} {event['speaker']} | voz={event['render']['id']} | pitch={event['render']['pitch']} | rate={event['render']['rate']} | perfiles={profiles}{merge_tag}\n    {text_preview}")

    if preview_json:
        payload = {
            "config": cfg.config_path,
            "output_file": output_file,
            "totals": {"events": len(events), "dialogs": len(dialogs), "pauses": len(pauses), "fallback_to_narrator": fallback_count},
            "speakers": speaker_counts,
            "diagnostics": diagnostics.to_dict(),
            "speaker_drift": drift_report,
            "line_manifest": line_manifest_bundle,
            "dialogs": [
                {
                    "line_no": e.get("line_no"),
                    "scene_index": e.get("scene_index"),
                    "speaker": e["speaker"],
                    "speaker_source": e.get("speaker_source", e["speaker"]),
                    "text": e["text"],
                    "render": e["render"],
                    "profiles": e.get("active_profiles", []),
                    "fallback": bool(e.get("fallback", False)),
                    "signature": e["signature"],
                    "merged_count": e.get("merged_count", 1),
                    "merged_line_nos": e.get("source_line_nos", [e.get("line_no")]),
                }
                for e in dialogs
            ],
        }
        atomic_write_json(preview_json, payload)
        print(f"\nPreview JSON exportado en: {os.path.abspath(preview_json)}")


def lint_script(events: list, diagnostics, cfg: RuntimeConfig, output_file: str, drift_report: dict | None = None):
    dialogs = [e for e in events if e["type"] == "dialog"]
    print("\n=== LINT DE GUION V4.3.0 ===")
    print(f"Config: {cfg.config_path}")
    print(f"Salida objetivo: {output_file}")
    merged_groups = sum(1 for e in dialogs if int(e.get("merged_count", 1)) > 1)
    merged_lines = sum(max(int(e.get("merged_count", 1)) - 1, 0) for e in dialogs)
    print(f"Diálogos: {len(dialogs)} | Escenas: {len(diagnostics.scene_stats)} | Advertencias: {len(diagnostics.warnings)}")
    if merged_groups:
        print(f"Fusión prevista: grupos={merged_groups} | líneas absorbidas={merged_lines}")
    if drift_report:
        print(f"Speaker drift: hard={drift_report['summary']['hard_problem_count']} | soft={drift_report['summary']['soft_problem_count']} | legit={drift_report['summary'].get('legitimate_style_shift_count', 0)}")

    if diagnostics.warnings:
        print("\nAdvertencias:")
        for warn in diagnostics.warnings[:40]:
            print(f"- {warn}")
        if len(diagnostics.warnings) > 40:
            print(f"... y {len(diagnostics.warnings) - 40} advertencias más")
    else:
        print("\nSin advertencias críticas detectadas.")

    if diagnostics.possible_unknown_speakers:
        print("\nPosibles personajes no reconocidos:")
        for item in diagnostics.possible_unknown_speakers[:20]:
            print(f"- Línea {item['line']}: {item['name']}")

    if diagnostics.long_lines:
        print("\nLíneas muy largas:")
        for item in diagnostics.long_lines[:20]:
            print(f"- Línea {item['line']}: {item['chars']} chars")

    print("\nResumen por escena:")
    for idx in sorted(diagnostics.scene_stats.keys()):
        stat = diagnostics.scene_stats[idx]
        est = estimate_scene_duration_seconds(stat, cfg)
        print(f"- Escena {idx:02d}: diálogos={stat['dialogs']} | fallbacks={stat['fallbacks']} | chars={stat['chars']} | duración≈{est/60:.1f} min")


def export_scenes(events, output_file, args, cfg, line_manifest_bundle: dict | None = None):
    scene_map = split_events_by_scene(events)
    out_dir = os.path.dirname(output_file)
    base = os.path.splitext(os.path.basename(output_file))[0]
    scenes_dir = os.path.abspath(args.scenes_dir or os.path.join(out_dir, f"{base}_scenes"))
    os.makedirs(scenes_dir, exist_ok=True)
    print(f"Exportando escenas a: {scenes_dir}")
    for scene_idx in sorted(scene_map.keys()):
        if args.from_scene is not None and scene_idx < args.from_scene:
            continue
        if args.to_scene is not None and scene_idx > args.to_scene:
            continue
        scene_events = scene_map[scene_idx]
        if not any(e["type"] == "dialog" for e in scene_events):
            continue
        scene_out = os.path.join(scenes_dir, f"{base}_ESCENA_{scene_idx:02d}.mp3")
        print(f"\n=== Escena {scene_idx:02d} ===")
        build_audio(scene_events, scene_out, args, cfg, line_manifest_bundle=line_manifest_bundle)


def validate_required_tools(args, cfg: RuntimeConfig):
    require_tool("edge-tts")
    require_tool("ffmpeg")
    if not args.no_audio_qc or bool(get_music_settings(cfg, args)):
        require_tool("ffprobe")
