#!/usr/bin/env python3

import argparse
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from functools import partial
from pathlib import Path

try:
    from . import preflight, run_vera_tests
except ImportError:
    import preflight
    import run_vera_tests

PHASES = run_vera_tests.PHASES
DEFAULT_GLT = preflight.DEFAULT_GLT
SOURCE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VENV = "/opt/vera-supplier/venv"
DEFAULT_CONFIG_DIR = "/usr/share/greenlit/confs.d"
READY_FIELDS = {
    "standard": "standard_ready",
    "late-cpu": "late_cpu_ready",
    "nmi-perf": "nmi_perf_ready",
    "nmi-hardlockup": "nmi_hardlockup_ready",
}


def add_json_option(parser):
    parser.add_argument("--json", action="store_true", help="Print the full JSON report")


def add_environment_options(parser):
    parser.add_argument("--glt", default=DEFAULT_GLT)
    parser.add_argument("--glt-python", help="Python from the GLT venv; defaults beside --glt")
    parser.add_argument("--ext-dir", default=preflight.DEFAULT_EXT_DIR)


def build_parser():
    parser = argparse.ArgumentParser(description="Vera supplier validation")
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup", help="Prepare the venv and GreenLiT runtime config")
    setup.add_argument("--wheelhouse", help="Install offline using this wheel directory")
    add_json_option(setup)

    check = commands.add_parser("check", help="Read-only preflight and dry-run")
    check.add_argument("phase", nargs="?", default="standard", choices=PHASES)
    check.add_argument("--output", help="Save check reports in a new directory")
    add_environment_options(check)
    add_json_option(check)

    run = commands.add_parser("run", help="Execute one authorized phase")
    run.add_argument("phase", nargs="?", default="standard", choices=PHASES)
    run.add_argument("--allow-disruptive", action="store_true")
    run.add_argument("--output")
    run.add_argument("--lock", default="/var/lock/vera-supplier-tests.lock")
    run.add_argument("--timeout", type=int, default=3600)
    add_environment_options(run)
    add_json_option(run)

    bundle = commands.add_parser("bundle", help="Package saved results for handoff")
    bundle.add_argument("--results", default="results")
    bundle.add_argument("--output")
    add_json_option(bundle)
    return parser


def run_checked(command, timeout):
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as err:
        raise RuntimeError(f"Command timed out: {command[0]}") from err
    if completed.returncode != 0:
        detail = "\n".join(
            part for part in ((completed.stdout or "").strip(), (completed.stderr or "").strip())
            if part
        )[-2000:]
        raise RuntimeError(
            f"Command failed with exit {completed.returncode}: {command[0]}\n{detail}"
        )
    return completed


def read_regular_snapshot(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        return stream.read(), metadata


def read_regular_file(path):
    return read_regular_snapshot(path)[0]


def copy_exclusive(source, target):
    content = read_regular_file(source)
    mode = source.stat().st_mode & 0o777
    try:
        descriptor = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode
        )
    except FileExistsError:
        if read_regular_file(target) != content:
            raise ValueError(f"Refusing to overwrite modified config: {target}")
        return False
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
    return True


def setup_environment(args):
    previous_umask = os.umask(0o077)
    try:
        return setup_environment_secure(args)
    finally:
        os.umask(previous_umask)


def setup_environment_secure(args):
    venv = Path(DEFAULT_VENV)
    preflight.validate_root_owned_path(sys.executable)
    if venv.exists():
        if not venv.is_dir() or not (venv / "pyvenv.cfg").is_file():
            raise ValueError(f"Existing path is not a venv: {venv}")
    else:
        if not venv.parent.is_dir():
            preflight.validate_root_owned_path(venv.parent.parent)
            venv.parent.mkdir(mode=0o755)
        preflight.validate_root_owned_path(venv.parent)
        run_checked([sys.executable, "-m", "venv", str(venv)], timeout=120)
    preflight.validate_root_owned_path(venv)

    venv_python = venv / "bin/python"
    if not venv_python.is_file():
        raise ValueError(f"The venv has no Python executable: {venv_python}")
    preflight.validate_root_owned_path(venv_python)
    install = [str(venv_python), "-m", "pip", "install"]
    if args.wheelhouse:
        install.extend(["--no-index", "--find-links", str(Path(args.wheelhouse))])
    install.append(str(SOURCE_ROOT))
    run_checked(install, timeout=600)

    source_config = SOURCE_ROOT / "confs/glt-confs.d"
    config_dir = Path(DEFAULT_CONFIG_DIR)
    config_dir.mkdir(parents=True, exist_ok=True)
    preflight.validate_root_owned_path(config_dir)
    copied = 0
    unchanged = 0
    for source in sorted(source_config.iterdir()):
        if not source.is_file():
            continue
        target = config_dir / source.name
        if copy_exclusive(source, target):
            copied += 1
        else:
            unchanged += 1

    python_environment = preflight.probe_glt_environment(
        glt=str(venv / "bin/glt-test-suite"), glt_python=str(venv / "bin/python")
    )
    if not python_environment["ready"]:
        raise RuntimeError(python_environment["error"])
    commands = tuple(dict.fromkeys(preflight.STANDARD_COMMANDS + preflight.BUILD_TOOLS))
    missing = [name for name in commands if not shutil.which(name)]
    report = {
        "schema_version": 1,
        "setup_status": "PASS",
        "venv": str(venv),
        "config_dir": str(config_dir),
        "config_copied": copied,
        "config_unchanged": unchanged,
        "missing_standard_commands": missing,
        "python_environment": python_environment,
        "hardware_verified": False,
    }
    lines = [
        "Setup: PASS (Python environment and GreenLiT config)",
        f"Venv: {venv}",
        f"Config: {config_dir}",
        "Missing standard commands: " + (", ".join(missing) if missing else "none"),
        "Hardware execution: NOT_RUN",
        "Next: sudo -E python3 supplier/start.py check",
    ]
    return 0, report, "\n".join(lines)


def check_summary(report, phase):
    preflight_report = report["preflight"]
    ready = preflight_report.get(READY_FIELDS[phase]) is True
    lines = [f"Vera environment ({phase}): {'READY' if ready else 'NOT_READY'}"]
    identity_source = preflight_report.get("dut_identity_source")
    if identity_source == "dmi_product_serial":
        lines.append("DUT identity: DMI product_serial")
    elif identity_source == "operator_file":
        lines.append("DUT identity: operator-assigned (/etc/greenlit/vera-dut-id)")
    elif identity_source == "invalid":
        lines.append("DUT identity: invalid; resolve the identity blocker below")
    elif identity_source == "missing":
        lines.append("DUT identity: missing; create the operator ID or provide DMI serial")
    backend = preflight_report.get("nmi_backend", {})
    if backend.get("status") == "NOT_VERA":
        lines.append("Platform: NOT_VERA; hardware tests must not run")
    blockers = preflight_report.get("phase_blockers", {}).get(
        phase, preflight_report.get("blockers", [])
    )
    lines.extend(f"BLOCK: {item}" for item in blockers)
    for warning in preflight_report.get("warnings", []):
        lines.append(f"WARN: {warning}")
    if report.get("output"):
        lines.append(f"Reports: {report['output']}")
    lines.append("Hardware execution: NOT_RUN (check only)")
    if ready:
        command = f"sudo -E python3 supplier/start.py run {phase}"
        if phase != "standard":
            command += " --allow-disruptive"
        lines.append("Next: " + command)
    else:
        lines.append(f"Next: resolve the blockers, then run check {phase} again")
    return "\n".join(lines)


def check_environment(args):
    collector = partial(
        preflight.collect_preflight, glt=args.glt,
        glt_python=args.glt_python, ext_dir=args.ext_dir,
    )
    preflight_report = collector()
    _, report = run_vera_tests.run_phase(
        args.phase, execute=False, glt=args.glt, ext_dir=args.ext_dir
    )
    report["preflight"] = preflight_report
    if args.output:
        output = Path(args.output)
        output.mkdir(parents=True, exist_ok=False)
        report["output"] = str(output)
        (output / "preflight.json").write_text(
            json.dumps(preflight_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (output / "check-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    code = 0 if preflight_report.get(READY_FIELDS[args.phase]) is True else 2
    return code, report, check_summary(report, args.phase)


def run_phase_command(args):
    if args.phase != "standard" and not args.allow_disruptive:
        raise ValueError(f"{args.phase} requires --allow-disruptive")
    collector = partial(
        preflight.collect_preflight, glt=args.glt,
        glt_python=args.glt_python, ext_dir=args.ext_dir,
    )
    preflight_report = collector()
    output = args.output
    if output is None:
        output = Path("results") / (
            f"{args.phase}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}"
        )
    code, report = run_vera_tests.run_phase(
        args.phase, execute=True, allow_disruptive=args.allow_disruptive,
        output=output, glt=args.glt, ext_dir=args.ext_dir,
        lock_path=args.lock, timeout=args.timeout,
        preflight_report=preflight_report, preflight_collector=collector,
    )
    report["output"] = str(output)
    lines = [
        f"Execution ({args.phase}): {report['execution_status']}",
        f"Coverage: {report.get('coverage_status', 'UNKNOWN')}",
        f"Output: {output}",
        f"Hardware execution attempted: {report.get('hardware_execution_attempted', False)}",
        "Next: review run-report.json, then use python3 supplier/start.py bundle",
    ]
    return code, report, "\n".join(lines)


def bundle_results(args):
    root = Path(args.results)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Results directory is invalid or a symlink: {root}")
    paths = list(root.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise ValueError("Results directory must not contain symlinks")
    files = sorted(path for path in paths if path.is_file())
    if not files:
        raise ValueError(f"No result files found under {root}")

    snapshots = []
    manifest = []
    for path in files:
        content, metadata = read_regular_snapshot(path)
        archive_name = str(Path("results") / path.relative_to(root))
        snapshots.append((archive_name, content, metadata))
        manifest.append({
            "path": archive_name,
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        })
    manifest_bytes = (json.dumps({
        "schema_version": 1,
        "files": manifest,
        "hardware_verified": False,
    }, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    output = Path(args.output) if args.output else Path.cwd() / (
        f"vera-supplier-results-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}.tar.gz"
    )
    created = False
    try:
        descriptor = os.open(
            output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        created = True
        with os.fdopen(descriptor, "wb") as output_stream:
            with tarfile.open(fileobj=output_stream, mode="w:gz") as archive:
                for archive_name, content, metadata in snapshots:
                    info = tarfile.TarInfo(archive_name)
                    info.size = len(content)
                    info.mode = metadata.st_mode & 0o7777
                    info.mtime = int(metadata.st_mtime)
                    archive.addfile(info, io.BytesIO(content))
                info = tarfile.TarInfo("bundle-manifest.json")
                info.size = len(manifest_bytes)
                info.mode = 0o600
                info.mtime = int(time.time())
                archive.addfile(info, io.BytesIO(manifest_bytes))
    except Exception:
        if created:
            output.unlink()
        raise
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    report = {
        "schema_version": 1,
        "bundle_status": "PASS",
        "output": str(output),
        "file_count": len(files),
        "sha256": digest,
        "hardware_verified": False,
    }
    text = "\n".join((
        f"Bundle: {output}",
        f"Files: {len(files)}",
        f"SHA-256: {digest}",
        "Review and redact sensitive data before sharing the bundle.",
    ))
    return 0, report, text


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        argv = ["check"]
    args = build_parser().parse_args(argv)
    try:
        if args.command == "setup":
            code, report, text = setup_environment(args)
        elif args.command == "check":
            code, report, text = check_environment(args)
        elif args.command == "run":
            code, report, text = run_phase_command(args)
        else:
            code, report, text = bundle_results(args)
    except (OSError, ValueError, RuntimeError, ImportError, json.JSONDecodeError) as err:
        report = {
            "schema_version": 1,
            "status": "ERROR",
            "error": str(err),
            "hardware_verified": False,
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"Quick start error: {err}", file=sys.stderr)
        return 2, report
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(text)
    return code, report


if __name__ == "__main__":
    raise SystemExit(main()[0])
