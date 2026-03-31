from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path


class CommandError(RuntimeError):
    def __init__(self, cmd, returncode, stderr="", stdout=""):
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr or ""
        self.stdout = stdout or ""
        super().__init__(self.__str__())

    def __str__(self):
        joined = " ".join(self.cmd)
        msg = f"ERROR ejecutando: {joined}\nCódigo: {self.returncode}"
        if self.stderr:
            msg += f"\nSTDERR:\n{self.stderr}"
        if self.stdout:
            msg += f"\nSTDOUT:\n{self.stdout}"
        return msg


def deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def strip_accents(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value or "")
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def normalize_text(value: str) -> str:
    value = strip_accents(value).lower()
    value = re.sub(r"\s+", " ", value).strip()
    return value


def count_words(value: str) -> int:
    return len(re.findall(r"\S+", value or ""))


def safe_filename_token(value: str) -> str:
    raw = re.sub(r"[^A-Za-z0-9._-]+", "_", value or "").strip("._")
    return raw or "audio"


def parse_pitch_hz(value: str) -> int:
    m = re.match(r"^([+-]?\d+)hz$", str(value).strip().lower())
    if not m:
        raise ValueError(f"Pitch inválido: {value}")
    return int(m.group(1))


def parse_rate_pct(value: str) -> int:
    m = re.match(r"^([+-]?\d+)%$", str(value).strip().lower())
    if not m:
        raise ValueError(f"Rate inválido: {value}")
    return int(m.group(1))


def format_pitch_hz(value: int) -> str:
    return f"{value:+d}Hz"


def format_rate_pct(value: int) -> str:
    return f"{value:+d}%"


def clamp(value: int, min_value: int, max_value: int) -> int:
    return max(min_value, min(max_value, value))


def atomic_write_text(path: str | Path, content: str, encoding: str = "utf-8"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def atomic_write_json(path: str | Path, payload):
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))


def resolve_relative_path(path_value: str, base_path: str | Path) -> str:
    raw = os.path.expanduser((path_value or "").strip())
    if not raw:
        return ""
    if os.path.isabs(raw):
        return os.path.abspath(raw)
    return os.path.abspath(os.path.join(str(base_path), raw))


def is_retryable_tts_error(stderr: str) -> bool:
    s = (stderr or "").lower()
    needles = [
        "wsserverhandshakeerror", "503", "invalid response status", "service unavailable",
        "temporarily unavailable", "429", "timeout", "timed out", "cannot connect",
        "server disconnected", "connection reset", "try again later",
    ]
    return any(n in s for n in needles)


def run_cmd(cmd, retries=0, retry_wait=5.0, retry_factor=2.0, retry_if=None):
    last_result = None
    for attempt in range(retries + 1):
        result = subprocess.run(cmd, capture_output=True, text=True)
        last_result = result
        if result.returncode == 0:
            return result
        stderr = (result.stderr or "").strip()
        should_retry = attempt < retries and retry_if is not None and retry_if(stderr)
        if should_retry:
            wait = retry_wait * (retry_factor ** attempt)
            print(f"ADVERTENCIA: fallo transitorio. Reintentando en {wait:.1f}s...")
            if stderr:
                print(stderr)
            time.sleep(wait)
            continue
        raise CommandError(cmd, result.returncode, result.stderr, result.stdout)
    raise CommandError(cmd, last_result.returncode, last_result.stderr, last_result.stdout)


def require_tool(name: str):
    if shutil.which(name) is None:
        raise FileNotFoundError(f"No se encontró '{name}' en PATH.")


def ffprobe_duration_seconds(path: str | Path):
    path = str(path)
    if not os.path.exists(path) or os.path.getsize(path) <= 0:
        return None
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return None
    try:
        return float((result.stdout or "").strip())
    except Exception:
        return None
