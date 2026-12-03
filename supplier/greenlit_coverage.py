#!/usr/bin/env python3

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

COVERAGE_STATES = {"complete", "partial", "missing"}
PASSING_RESULTS = {"PASSED"}
FAILED_RESULTS = {"FAILED", "Allowed FAILURE"}
NON_PASSING_RESULTS = {"SKIPPED", "WARNED", "N/A"}
KNOWN_RESULTS = PASSING_RESULTS | FAILED_RESULTS | NON_PASSING_RESULTS
DEFAULT_CONTRACT = Path(__file__).with_name("p01_coverage.json")


class CoverageError(ValueError):
    pass


def _load_json(path):
    try:
        with Path(path).open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError) as err:
        raise CoverageError(f"Cannot load JSON from {path}: {err}") from err


def validate_contract(contract):
    if not isinstance(contract, dict) or contract.get("schema_version") != 1:
        raise CoverageError("Coverage contract must be an object with schema_version=1")
    modules = contract.get("modules")
    if not isinstance(modules, list) or not modules:
        raise CoverageError("Coverage contract must contain a non-empty modules list")

    module_ids = set()
    for module in modules:
        if not isinstance(module, dict):
            raise CoverageError("Every coverage module must be an object")
        for field in ("id", "module", "priority"):
            if not isinstance(module.get(field), str) or not module[field].strip():
                raise CoverageError(f"Coverage module requires a non-empty {field}")
        module_id = module["id"]
        if module_id in module_ids:
            raise CoverageError(f"Duplicate coverage module ID: {module_id}")
        module_ids.add(module_id)
        coverage = module.get("coverage")
        if coverage not in COVERAGE_STATES:
            raise CoverageError(f"Invalid coverage state for {module_id}: {coverage!r}")
        tests = module.get("tests")
        if not isinstance(tests, list):
            raise CoverageError(f"Coverage module {module_id} requires a tests list")
        if coverage == "missing" and tests:
            raise CoverageError(f"Missing coverage module {module_id} cannot list tests")
        if coverage == "complete" and not tests:
            raise CoverageError(f"Complete coverage module {module_id} has no tests")
        for test_id in tests:
            if not isinstance(test_id, str) or len(test_id.split(":", 1)) != 2:
                raise CoverageError(f"Invalid GreenLiT test ID in {module_id}: {test_id!r}")
            category, name = test_id.split(":", 1)
            if not category or not name:
                raise CoverageError(f"Invalid GreenLiT test ID in {module_id}: {test_id!r}")
        if len(set(tests)) != len(tests):
            raise CoverageError(f"Coverage module {module_id} has duplicate tests")
    return contract


def load_contract(path=DEFAULT_CONTRACT):
    return validate_contract(_load_json(path))


def required_test_ids(contract):
    validate_contract(contract)
    return sorted({test_id for module in contract["modules"] for test_id in module["tests"]})


def parse_progress(progress):
    if not isinstance(progress, list):
        raise CoverageError("GreenLiT progress must be a JSON array")

    summary_seen = False
    entries = {}
    for item in progress:
        if not isinstance(item, dict):
            raise CoverageError("Every GreenLiT progress entry must be an object")
        summary = item.get("Summary")
        if isinstance(summary, dict):
            if summary_seen:
                raise CoverageError("GreenLiT progress contains duplicate Summary entries")
            if not isinstance(summary.get("TestTags"), list) or not summary["TestTags"]:
                raise CoverageError("GreenLiT Summary requires a non-empty TestTags list")
            if not isinstance(summary.get("Categories"), list) or not summary["Categories"]:
                raise CoverageError("GreenLiT Summary requires a non-empty Categories list")
            summary_seen = True
        for name, info in item.items():
            if name == "Summary":
                continue
            if (
                not name
                or not isinstance(info, dict)
                or not isinstance(info.get("Category"), str)
                or not info["Category"]
            ):
                raise CoverageError(f"Invalid GreenLiT progress entry: {name}")
            test_id = f"{info['Category']}:{name}"
            if test_id in entries:
                raise CoverageError(f"Duplicate GreenLiT test ID: {test_id}")
            result = info.get("Result")
            if result is not None and result not in KNOWN_RESULTS:
                raise CoverageError(f"Unknown GreenLiT result for {test_id}: {result!r}")
            entries[test_id] = info

    if not summary_seen:
        raise CoverageError("GreenLiT progress has no valid Summary")
    return entries


def _test_report(test_id, entries):
    info = entries.get(test_id)
    if info is None:
        return {"id": test_id, "status": "NOT_RUN", "reason": "Not registered in progress"}

    result = info.get("Result")
    reason = info.get("ResultReason") or ""
    if result in FAILED_RESULTS:
        status = "FAILED"
    elif result in PASSING_RESULTS and info.get("Completed"):
        status = "PASS"
    else:
        status = "NOT_RUN"
        if result is None:
            reason = reason or "No completed result"
        elif result == "PASSED":
            reason = reason or "PASSED result has no Completed marker"
    return {"id": test_id, "status": status, "reason": reason}


def evaluate(contract, progress, runner_exit):
    validate_contract(contract)
    entries = parse_progress(progress)
    failed_tests = sorted(
        test_id
        for test_id, info in entries.items()
        if info.get("Result") in FAILED_RESULTS
    )
    incomplete_tests = sorted(
        test_id
        for test_id, info in entries.items()
        if info.get("Result") not in FAILED_RESULTS
        and not (info.get("Result") == "PASSED" and info.get("Completed"))
    )

    module_reports = []
    for module in contract["modules"]:
        tests = [_test_report(test_id, entries) for test_id in module["tests"]]
        if any(test["status"] == "FAILED" for test in tests):
            status = "FAILED"
        elif module["coverage"] != "complete":
            status = "COVERAGE_GAP"
        elif any(test["status"] != "PASS" for test in tests):
            status = "NOT_RUN"
        else:
            status = "PASS"
        module_reports.append({
            "id": module["id"],
            "module": module["module"],
            "priority": module["priority"],
            "coverage": module["coverage"],
            "status": status,
            "tests": tests,
        })

    status_counts = Counter(module["status"] for module in module_reports)
    passed = (
        runner_exit == 0
        and not failed_tests
        and not incomplete_tests
        and all(module["status"] == "PASS" for module in module_reports)
    )
    return {
        "schema_version": 1,
        "status": "PASS" if passed else "FAIL",
        "runner_exit": runner_exit,
        "summary": dict(sorted(status_counts.items())),
        "failed_tests": failed_tests,
        "incomplete_tests": incomplete_tests,
        "modules": module_reports,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Evaluate Vera P0/P1 GreenLiT coverage")
    parser.add_argument("--contract", default=str(DEFAULT_CONTRACT))
    parser.add_argument("--progress")
    parser.add_argument("--runner-exit", type=int)
    parser.add_argument("--print-test-ids", action="store_true")
    args = parser.parse_args(argv)

    try:
        contract = load_contract(args.contract)
        if args.print_test_ids:
            if args.progress is not None or args.runner_exit is not None:
                raise CoverageError("--print-test-ids cannot be combined with evaluation")
            for test_id in required_test_ids(contract):
                print(test_id)
            return 0
        if args.progress is None or args.runner_exit is None:
            raise CoverageError("Evaluation requires --progress and --runner-exit")
        report = evaluate(contract, _load_json(args.progress), args.runner_exit)
    except CoverageError as err:
        print(f"Coverage evaluation error: {err}", file=sys.stderr)
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
