from __future__ import annotations

import argparse
import ast
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any


def fail(msg: str):
    raise RuntimeError(msg)


def run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)


def read_text(path: Path) -> str:
    return path.read_text(encoding='utf-8')

def json_safe(value: Any):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    return value


def load_constants(init_file: Path) -> dict[str, Any]:
    tree = ast.parse(read_text(init_file), filename=str(init_file))
    out: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"APP_VERSION", "STATE_VERSION", "DEFAULT_CONFIG_FILENAME"}:
                    out[target.id] = ast.literal_eval(node.value)
    return out


def list_source_files(root: Path, package_dir: Path, tests_dir: Path, config_file: Path, entry_file: Path, notes_file: Path) -> list[Path]:
    files: list[Path] = []
    for p in package_dir.rglob("*.py"):
        files.append(p)
    for p in tests_dir.rglob("*.py"):
        files.append(p)
    for p in [config_file, entry_file, notes_file, root / "REQUISITOS_RUNTIME.txt", root / "release_check.py"]:
        if p.exists():
            files.append(p)
    return sorted(set(files))


def scan_forbidden_refs(files: list[Path], expected_namespace: str, expected_config_name: str) -> list[dict[str, Any]]:
    package_version_suffix = expected_namespace.replace("forjadialogica_", "")
    forbidden_literals = [
        "config_v4.json",
        "config_v4_1.json",
        "config_v4_2.json",
        "config_v4_2_1.json",
        "dialogo_prod_v4.py",
        "dialogo_prod_v4_1.py",
        "dialogo_prod_v4_2.py",
        "dialogo_prod_v4_2_1.py",
        "tests_v4_2",
        "tests_v4_2_1",
    ]
    allowed = {expected_namespace, expected_config_name, f"dialogo_prod_{package_version_suffix}.py", f"tests_{package_version_suffix}"}
    problems: list[dict[str, Any]] = []
    for path in files:
        text = read_text(path)
        for needle in forbidden_literals:
            if needle in allowed:
                continue
            if needle in text:
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if needle in line:
                        problems.append({
                            "file": str(path),
                            "line": lineno,
                            "needle": needle,
                            "snippet": line.strip()[:180],
                        })
        # Generic guard: references to another package namespace pattern.
        for lineno, line in enumerate(text.splitlines(), start=1):
            matches = re.findall(r"forjadialogica_v\d+(?:_\d+)*", line)
            for match in matches:
                if match != expected_namespace:
                    problems.append({
                        "file": str(path),
                        "line": lineno,
                        "needle": match,
                        "snippet": line.strip()[:180],
                    })
            cfg_matches = re.findall(r"config_v\d+(?:_\d+)*\.json", line)
            for match in cfg_matches:
                if match != expected_config_name:
                    problems.append({
                        "file": str(path),
                        "line": lineno,
                        "needle": match,
                        "snippet": line.strip()[:180],
                    })
    # de-dup exact rows
    unique = []
    seen = set()
    for item in problems:
        key = (item["file"], item["line"], item["needle"], item["snippet"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def check_required_files(root: Path, expected_namespace: str, expected_config_name: str) -> dict[str, Any]:
    version_suffix = expected_namespace.replace("forjadialogica_", "")
    entry_file = root / f"dialogo_prod_{version_suffix}.py"
    config_file = root / expected_config_name
    package_dir = root / expected_namespace
    tests_dir = root / f"tests_{version_suffix}"
    notes_file = root / f"V{version_suffix[1:].upper()}_NOTAS.md"  # v4_3 -> V4_3_NOTAS.md
    corpus_dir = tests_dir / "corpus_muestra"

    required = {
        "entry_file": entry_file,
        "config_file": config_file,
        "package_dir": package_dir,
        "tests_dir": tests_dir,
        "corpus_dir": corpus_dir,
        "notes_file": notes_file,
        "requirements_file": root / "REQUISITOS_RUNTIME.txt",
        "release_check": root / "release_check.py",
        "package_init": package_dir / "__init__.py",
        "package_cli": package_dir / "cli.py",
        "package_defaults": package_dir / "defaults.py",
        "test_file": tests_dir / f"test_parser_audit_{version_suffix}.py",
    }
    missing = {name: str(path) for name, path in required.items() if not path.exists()}
    return {
        "required": {name: str(path) for name, path in required.items()},
        "missing": missing,
        "entry_file": entry_file,
        "config_file": config_file,
        "package_dir": package_dir,
        "tests_dir": tests_dir,
        "notes_file": notes_file,
        "corpus_dir": corpus_dir,
    }


def compile_python_files(files: list[Path]) -> list[dict[str, Any]]:
    errors = []
    for path in files:
        if path.suffix != ".py":
            continue
        try:
            py_compile.compile(str(path), doraise=True)
        except Exception as exc:
            errors.append({"file": str(path), "error": str(exc)})
    return errors


def check_entrypoint_import(entry_file: Path, expected_namespace: str) -> dict[str, Any]:
    line1 = read_text(entry_file).splitlines()[0].strip()
    ok = line1 == f"from {expected_namespace}.cli import main"
    return {"ok": ok, "line1": line1, "expected": f"from {expected_namespace}.cli import main"}


def import_smoke(root: Path, expected_namespace: str) -> dict[str, Any]:
    code = (
        "import importlib; "
        f"pkg=importlib.import_module('{expected_namespace}'); "
        "cli=importlib.import_module(pkg.__name__ + '.cli'); "
        "print(getattr(pkg, 'APP_VERSION', 'missing'))"
    )
    result = run([sys.executable, "-c", code], cwd=root)
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def run_tests(root: Path, tests_dir: Path) -> dict[str, Any]:
    result = run([sys.executable, "-m", "unittest", "discover", "-s", tests_dir.name, "-p", "test_*.py", "-t", "."], cwd=root)
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def run_corpus(root: Path, entry_file: Path, config_file: Path, corpus_dir: Path) -> dict[str, Any]:
    report_path = root / "release_check_corpus_report.json"
    cmd = [
        sys.executable,
        entry_file.name,
        "--config",
        config_file.name,
        "--corpus-dir",
        str(corpus_dir),
        "--corpus-report",
        report_path.name,
    ]
    result = run(cmd, cwd=root)
    payload = None
    if report_path.exists():
        try:
            payload = json.loads(read_text(report_path))
        except Exception:
            payload = None
    ok = result.returncode == 0 and payload is not None and payload.get("summary", {}).get("parse_fail", 1) == 0
    return {
        "ok": ok,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "report_path": str(report_path),
        "report": payload,
    }


def make_zip(root: Path, zip_name: str) -> str:
    zip_path = root.parent / zip_name
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_dir():
                continue
            rel = path.relative_to(root.parent)
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            zf.write(path, rel.as_posix())
    return str(zip_path)


def build_parser():
    p = argparse.ArgumentParser(description="Valida un release de ForjaDialógica antes de empacar.")
    p.add_argument("--root", default=".", help="Directorio raíz del release.")
    p.add_argument("--report", default="release_check_report_v4_3.json", help="Ruta del JSON de salida.")
    p.add_argument("--package", action="store_true", help="Genera ZIP del release solo si todo pasó.")
    p.add_argument("--zip-name", default="forjadialogica_v4_3_release.zip", help="Nombre del ZIP de salida.")
    return p


def main() -> int:
    args = build_parser().parse_args()
    root = Path(args.root).resolve()
    if not root.exists():
        print(f"No existe el directorio raíz: {root}")
        return 1

    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "root": str(root),
        "status": "pending",
        "checks": {},
        "failures": [],
    }

    try:
        package_dirs = [p for p in root.iterdir() if p.is_dir() and re.fullmatch(r"forjadialogica_v\d+(?:_\d+)*", p.name)]
        if len(package_dirs) != 1:
            fail(f"Se esperaba exactamente 1 paquete forjadialogica_vX, encontrados: {[p.name for p in package_dirs]}")
        expected_namespace = package_dirs[0].name
        init_file = package_dirs[0] / "__init__.py"
        constants = load_constants(init_file)
        expected_config_name = str(constants.get("DEFAULT_CONFIG_FILENAME", ""))
        if not expected_config_name:
            fail("No se pudo leer DEFAULT_CONFIG_FILENAME desde __init__.py")
        report["package"] = {
            "namespace": expected_namespace,
            "constants": constants,
        }

        req = check_required_files(root, expected_namespace, expected_config_name)
        report["checks"]["required_files"] = req
        if req["missing"]:
            fail("Faltan archivos obligatorios")

        source_files = list_source_files(root, req["package_dir"], req["tests_dir"], req["config_file"], req["entry_file"], req["notes_file"])
        report["checks"]["source_scan_files"] = [str(p) for p in source_files]
        source_files_for_namespace_scan = [p for p in source_files if p.name != "release_check.py"]

        compile_errors = compile_python_files(source_files)
        report["checks"]["compile_python"] = {"ok": not compile_errors, "errors": compile_errors}
        if compile_errors:
            fail("Hay errores de compilación Python")

        entry_check = check_entrypoint_import(req["entry_file"], expected_namespace)
        report["checks"]["entrypoint_import"] = entry_check
        if not entry_check["ok"]:
            fail("El entrypoint no importa el namespace esperado")

        forbidden = scan_forbidden_refs(source_files_for_namespace_scan, expected_namespace, expected_config_name)
        report["checks"]["forbidden_refs"] = {"ok": not forbidden, "items": forbidden}
        if forbidden:
            fail("Se detectaron referencias a otro namespace o a otro config de versión")

        corpus_txt = sorted(req["corpus_dir"].glob("**/*.txt"))
        report["checks"]["corpus_inventory"] = {"ok": len(corpus_txt) >= 5, "count": len(corpus_txt), "files": [str(p) for p in corpus_txt]}
        if len(corpus_txt) < 5:
            fail("El corpus de muestra es insuficiente (<5 .txt)")

        smoke = import_smoke(root, expected_namespace)
        report["checks"]["import_smoke"] = smoke
        if not smoke["ok"]:
            fail("El smoke import del paquete falló")

        tests = run_tests(root, req["tests_dir"])
        report["checks"]["tests"] = tests
        if not tests["ok"]:
            fail("Los tests del release fallaron")

        corpus = run_corpus(root, req["entry_file"], req["config_file"], req["corpus_dir"])
        report["checks"]["corpus_regression"] = corpus
        if not corpus["ok"]:
            fail("La regresión de corpus falló")

        if args.package:
            zip_path = make_zip(root, args.zip_name)
            report["checks"]["package_zip"] = {"ok": True, "zip_path": zip_path}

        report["status"] = "ok"
        print("RELEASE CHECK OK")
        print(f"Namespace: {expected_namespace}")
        print(f"Config: {expected_config_name}")
        print("Checks: archivos, imports, tests, corpus")
        if args.package:
            print(f"ZIP: {report['checks']['package_zip']['zip_path']}")
        return_code = 0
    except Exception as exc:
        report["status"] = "fail"
        report["failures"].append(str(exc))
        print("RELEASE CHECK FAIL")
        print(str(exc))
        return_code = 1
    finally:
        report_path = (root / args.report).resolve() if not Path(args.report).is_absolute() else Path(args.report)
        report_path.write_text(json.dumps(json_safe(report), indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Reporte: {report_path}")

    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
