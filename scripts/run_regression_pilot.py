#!/usr/bin/env python3
"""Replay matched repair turns with raw or structured regression feedback."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import sys
import tarfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ce.api_budget import APIBudgetError, budget_limits  # noqa: E402
from ce.llm_api import endpoint_url, request_options  # noqa: E402
from ce.patching import PatchFormatError, apply_edits  # noqa: E402
from ce.regression_feedback import filecheck_failure, render_regression_feedback  # noqa: E402
from ce.vertex_api import settings as vertex_settings  # noqa: E402
from examples import repair_experiment as repair  # noqa: E402
from scripts import compare_saved_witnesses as archive_tools  # noqa: E402
from scripts.audit_sweep import feedback_after_replies  # noqa: E402
from scripts.inspect_patches import conversation  # noqa: E402
from scripts.preflight_vertex_protocol import normalized_json_hash  # noqa: E402

PROTOCOL = ROOT / "data/repair_regression_pilot_protocol.json"
ARMS = ("raw-regression-log", "structured-regression")


@dataclass(frozen=True)
class Seed:
    bug: str
    turn: int
    record_sha256: str
    original: str
    patch: str
    log: str
    messages: dict[str, list[dict]]


def failure_key(log):
    failure = filecheck_failure(log)
    if failure is None:
        return None
    test, checks = failure
    first = checks[0]
    return {"test": test, "line": first["line"], "expected": first["expected"]}


def load_seeds(protocol):
    raw = (ROOT / protocol["archive"]).read_bytes()
    if archive_tools.digest(raw) != protocol["archive_sha256"]:
        raise ValueError("saved repair archive differs from the pilot protocol")
    seeds = []
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for entry in protocol["seeds"]:
            member = archive.getmember(entry["record"])
            if not member.isfile():
                raise ValueError("pilot seed must be a regular archived repair record")
            saved = archive.extractfile(member).read()
            record = json.loads(saved)
            bug, turn = entry["bug"], entry["turn"]
            if (str(record["bug_id"]) != bug or record["condition"] != "raw-structured"
                    or record.get("trial", 1) != 1):
                raise ValueError(f"{bug}: pilot requires the archived first raw-structured trial")
            source, replies = conversation(record)
            messages = record["certificate"]["log"]["messages"]
            logs = feedback_after_replies(record)
            iterations = record["iterations"]
            if not source or len(logs) != len(replies) or len(replies) != len(iterations):
                raise ValueError(f"{bug}: could not align the saved source, replies and validations")
            eligible = [index for index, (iteration, log) in enumerate(zip(iterations, logs), 1)
                        if iteration["patch"] == "applied" and iteration["validation"]["stage"] == "regression"
                        and not iteration["validation"]["passed"] and failure_key(log)]
            if not eligible or eligible[0] != turn:
                raise ValueError(f"{bug}: planned turn is not the first recorded FileCheck failure")
            reply_index = [i for i, m in enumerate(messages) if m["role"] == "assistant"][turn - 1]
            log, patch = logs[turn - 1], replies[turn - 1]
            apply_edits(source, patch)
            revision = messages[reply_index + 1]
            log_prefix = "Feedback:\n" + log
            if revision["role"] != "user" or not revision["content"].startswith(log_prefix):
                raise ValueError(f"{bug}: saved diagnostic does not match the continuation message")
            revised = "Feedback:\n" + render_regression_feedback(log) + revision["content"][len(log_prefix):]
            history = messages[:reply_index + 1]
            seeds.append(Seed(bug, turn, archive_tools.digest(saved), source, patch, log,
                              {ARMS[0]: history + [revision],
                               ARMS[1]: history + [{"role": "user", "content": revised}]}))
    return seeds


def check_profile(protocol):
    native = vertex_settings()
    actual = {"model": os.environ.get("LAB_LLM_MODEL"), "vertex_location": native["location"],
              "request_options": request_options(), "api_limits": budget_limits(),
              "temperature": float(os.environ.get("LAB_LLM_TEMP", "0.8")),
              "max_completion_tokens": repair.completion_token_limit(),
              "base_model_cutoff": os.environ.get("LAB_LLM_BASEMODEL_CUTOFF", "2023-12-31Z")}
    if (any(protocol[field] != value for field, value in actual.items())
            or endpoint_url() != protocol["endpoint_url_template"].format(project=native["project"])):
        raise ValueError("source the frozen Vertex regression-pilot profile")
    return {**actual, "llm_backend": "vertex", "vertex_project": native["project"],
            "endpoint_url": endpoint_url(), "serving_identity": os.environ["LAB_LLM_SERVING_ID"],
            "ledger": str(Path(os.environ["LAB_LLM_API_LEDGER"]).resolve())}


def validate_reply(env, filename, source, reply, stats):
    if stats["finish_reason"] == "length":
        return {"patch": "truncated", "fixed": False}
    if stats["finish_reason"] != "stop":
        return {"patch": "incomplete_reply", "fixed": False}
    try:
        edited = apply_edits(source, reply)
    except PatchFormatError as error:
        return {"patch": "invalid_format", "fixed": False, "diagnostic": str(error)}
    if repair.normalise_code(source) == repair.normalise_code(edited):
        return {"patch": "unchanged", "fixed": False}
    env.reset()
    if not repair.apply_patch(filename, source, reply):
        raise RuntimeError("original excerpt was not uniquely present in the native checkout")
    fixed, log = env.check_full()
    return {"patch": "applied", "fixed": fixed, "validation": dict(env.last_validation), "diagnostic": log}


def progress(report):
    completed = [row for row in report["cells"].values() if "outcome" in row]
    print(f"{len(completed)}/{report['planned_cells']} continuations validated")
    for arm in ARMS:
        rows = [row for row in completed if row["arm"] == arm]
        passed = sum(row["outcome"]["fixed"] for row in rows)
        edits = sum(row["outcome"]["patch"] == "applied" for row in rows)
        truncated = sum(row["outcome"]["patch"] == "truncated" for row in rows)
        print(f"{arm}: {passed}/{len(rows)} fully passed, {edits} applied, {truncated} truncated")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("results-regression-pilot/vertex-report.json"))
    parser.add_argument("--build-jobs", type=int, default=8)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="validate and list saved prompts offline")
    mode.add_argument("--status", action="store_true", help="report saved progress offline")
    args = parser.parse_args(argv)
    if args.build_jobs < 1:
        parser.error("--build-jobs must be positive")

    try:
        if args.status:
            progress(json.loads(args.out.read_bytes()))
            return 0
        protocol = json.loads(PROTOCOL.read_bytes())
        if tuple(protocol["arms"]) != ARMS or protocol["replies_per_cell"] != 1:
            raise ValueError("unsupported pilot schedule")
        seeds = load_seeds(protocol)
        total = len(seeds) * len(ARMS) * protocol["repeat"]
        if args.plan:
            print(f"{protocol['id']}: {total} one-reply continuations on {len(seeds)} development bugs")
            for seed in seeds:
                print(f"{seed.bug}, turn {seed.turn}, {failure_key(seed.log)['test']}: "
                      f"{len(seed.log)} raw diagnostic characters, "
                      f"{len(render_regression_feedback(seed.log))} structured")
            return 0

        profile = check_profile(protocol)
        dataset = Path(os.environ["LAB_DATASET_DIR"])
        dataset_hashes = {seed.bug: normalized_json_hash(dataset / f"{seed.bug}.json") for seed in seeds}
        reference = ROOT / "llvm-apr-benchmark/dataset"
        if any(value != normalized_json_hash(reference / f"{bug}.json") for bug, value in dataset_hashes.items()):
            raise ValueError("native dataset records differ from the vendored pilot cases")
        verifier = archive_tools.binary_identity(archive_tools.binary_path(os.environ["LAB_LLVM_ALIVE_TV"], "alive-tv"))
        source = archive_tools.source_identity()
        for path in (Path(__file__), ROOT / "examples/repair_experiment.py", ROOT / "scripts/audit_sweep.py",
                     ROOT / "scripts/inspect_patches.py", dataset.parent / "scripts/lab_env.py",
                     dataset.parent / "scripts/llvm_helper.py"):
            source[path.name] = normalized_json_hash(path)
        identity = {"protocol_sha256": normalized_json_hash(PROTOCOL), "source": source,
                    "datasets": dataset_hashes, "alive_tv_sha256": verifier["sha256"], "profile": profile,
                    "build_jobs": args.build_jobs, "link_jobs": os.environ.get("LAB_LLVM_PARALLEL_LINK_JOBS", "4")}
        if args.out.exists():
            report = json.loads(args.out.read_bytes())
            if report["identity"] != identity:
                raise ValueError("checkpoint protocol, profile, dataset, toolchain or source differs")
        else:
            report = {"identity": identity, "protocol": protocol, "alive_tv": verifier,
                      "planned_cells": total, "seed_checks": {}, "cells": {}, "complete": False}
            args.out.parent.mkdir(parents=True, exist_ok=True)
            archive_tools.write_report(args.out, report)
        if report["complete"]:
            progress(report)
            return 0

        repair._import_benchmark()
        model = repair.Model()
        try:
            model.check_endpoint()
        except Exception as error:
            raise RuntimeError(f"Vertex endpoint preflight failed: {error}") from error
        for seed in seeds:
            if seed.bug in report["seed_checks"]:
                continue
            print(f"{seed.bug}: checking the archived patch with native LLVM", flush=True)
            env = repair.Env(seed.bug, model.cutoff, max_build_jobs=args.build_jobs)
            filename, source_excerpt = repair.bug_hunk(env)
            if source_excerpt != seed.original:
                raise RuntimeError(f"{seed.bug}: native source window differs from the archived prompt")
            result = validate_reply(env, filename, seed.original, seed.patch, {"finish_reason": "stop"})
            if (result.get("validation", {}).get("stage") != "regression" or result["fixed"]
                    or failure_key(result["diagnostic"]) != failure_key(seed.log)):
                report["interrupted_seed"] = {"bug": seed.bug, "result": result}
                archive_tools.write_report(args.out, report)
                raise RuntimeError(f"{seed.bug}: archived patch did not reproduce the selected FileCheck failure")
            report["seed_checks"][seed.bug] = {"turn": seed.turn, "record_sha256": seed.record_sha256,
                                              "filename": filename, "failure": failure_key(seed.log)}
            report.pop("interrupted_seed", None)
            archive_tools.write_report(args.out, report)

        for index, seed in enumerate(seeds):
            for trial in range(1, protocol["repeat"] + 1):
                for arm in repair.scheduled_conditions(ARMS, index, trial, "rotate-by-bug-and-trial-v1"):
                    key = f"{seed.bug}/{arm}/{trial}"
                    if key not in report["cells"]:
                        print(f"{key}: requesting one continuation", flush=True)
                        try:
                            reply, stats = model.chat(seed.messages[arm], retry=False)
                        except APIBudgetError:
                            raise
                        except Exception as error:
                            status = getattr(error, "status_code", None)
                            raise RuntimeError(f"{key}: Vertex request interrupted ({type(error).__name__}, "
                                               f"HTTP status {status}). Check the reservation ledger before resuming.") from error
                        report["cells"][key] = {"bug": seed.bug, "arm": arm, "trial": trial,
                                                "reply": reply, "llm": stats}
                        archive_tools.write_report(args.out, report)
                    row = report["cells"][key]
                    if "outcome" not in row:
                        env = repair.Env(seed.bug, model.cutoff, max_build_jobs=args.build_jobs)
                        filename = report["seed_checks"][seed.bug]["filename"]
                        outcome = validate_reply(env, filename, seed.original, row["reply"], row["llm"])
                        if outcome.get("validation", {}).get("failure_kind") in {"infrastructure", "timeout"}:
                            row["interrupted_validation"] = outcome
                            archive_tools.write_report(args.out, report)
                            raise RuntimeError(f"{key}: native validation interrupted; resume with the saved reply")
                        row["outcome"] = outcome
                        row.pop("interrupted_validation", None)
                        archive_tools.write_report(args.out, report)
                        print(f"{key}: {outcome['patch']}, full pass={outcome['fixed']}", flush=True)
        report["complete"] = True
        archive_tools.write_report(args.out, report)
        progress(report)
        return 0
    except (APIBudgetError, ImportError, KeyError, OSError, RuntimeError, ValueError, tarfile.TarError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
