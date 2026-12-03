#!/usr/bin/env python3

import argparse
import json
import sys
import time
from pathlib import Path

try:
    from . import preflight, run_vera_tests
except ImportError:
    import preflight
    import run_vera_tests

PHASES = run_vera_tests.PHASES
DEFAULT_GLT = "/tmp/vera-glt-venv/bin/glt-test-suite"


def main(argv=None):
    parser = argparse.ArgumentParser(description="One-command Vera supplier validation")
    parser.add_argument("phase", nargs="?", default="standard", choices=PHASES)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-disruptive", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--glt", default=DEFAULT_GLT)
    parser.add_argument("--ext-dir", default="external_tests")
    parser.add_argument("--lock", default="/var/lock/vera-supplier-tests.lock")
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args(argv)

    try:
        if args.execute and args.phase != "standard" and not args.allow_disruptive:
            raise ValueError(f"{args.phase} requires --allow-disruptive")
        preflight_report = preflight.collect_preflight()
        if not args.execute:
            code, report = run_vera_tests.run_phase(
                args.phase, execute=False, glt=args.glt, ext_dir=args.ext_dir,
            )
            report["preflight"] = preflight_report
        else:
            output = args.output
            if output is None:
                output = Path("results") / f"{args.phase}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}"
            code, report = run_vera_tests.run_phase(
                args.phase, execute=True,
                allow_disruptive=args.allow_disruptive,
                output=output, glt=args.glt, ext_dir=args.ext_dir,
                lock_path=args.lock, timeout=args.timeout,
                preflight_report=preflight_report,
                preflight_collector=preflight.collect_preflight,
            )
            report["output"] = str(output)
    except (OSError, ValueError, RuntimeError, ImportError, json.JSONDecodeError) as err:
        print(f"Quick start error: {err}", file=sys.stderr)
        return 2, {"error": str(err)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code, report


if __name__ == "__main__":
    raise SystemExit(main()[0])
