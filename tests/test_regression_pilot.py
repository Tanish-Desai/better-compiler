import json
from types import SimpleNamespace

import pytest

from ce.regression_feedback import filecheck_failure, render_regression_feedback
from scripts import run_regression_pilot as pilot


def test_archived_seeds_keep_the_full_history_and_only_replace_the_diagnostic():
    protocol = json.loads(pilot.PROTOCOL.read_bytes())
    seeds = pilot.load_seeds(protocol)
    assert [(seed.bug, seed.turn) for seed in seeds] == [("167627", 1), ("116553", 1), ("173784", 2)]
    for seed in seeds:
        raw, structured = (seed.messages[arm] for arm in pilot.ARMS)
        assert raw[:-1] == structured[:-1]
        assert raw[-1]["content"].replace(seed.log, render_regression_feedback(seed.log), 1) == structured[-1]["content"]
        assert seed.original in raw[1]["content"]
        assert len(structured[-1]["content"]) < len(raw[-1]["content"])

    _, checks = filecheck_failure(seeds[1].log)
    assert len(checks) > 1
    assert (checks[0]["expected"], checks[0]["observed"]) == ("ret i1 true", "ret i1 %t")
    _, checks = filecheck_failure(seeds[2].log)
    assert ("TMP19", "%5") in checks[0]["bindings"]
    assert "%op.rdx = select i1 %8, i1 %7, i1 false" == checks[0]["observed"]


def test_unsupported_failure_is_preserved_and_truncated_reply_never_reaches_llvm():
    raw = "FAIL: LLVM :: Foo/basic.ll (1 of 2)\nSegmentation fault\n"
    assert render_regression_feedback(raw) == raw
    assert pilot.validate_reply(None, "llvm/lib/Foo.cpp", "return true;", "unfinished",
                                {"finish_reason": "length"}) == {"patch": "truncated", "fixed": False}


def test_pilot_resumes_native_validation_from_saved_reply(monkeypatch, tmp_path):
    protocol = json.loads(pilot.PROTOCOL.read_bytes())
    seeds = {seed.bug: seed for seed in pilot.load_seeds(protocol)}
    monkeypatch.setenv("LAB_DATASET_DIR", str(pilot.ROOT / "llvm-apr-benchmark/dataset"))
    monkeypatch.setenv("LAB_LLVM_ALIVE_TV", "alive-tv")
    monkeypatch.setattr(pilot.archive_tools, "binary_path", lambda path, name: path)
    monkeypatch.setattr(pilot.archive_tools, "binary_identity", lambda path: {"path": path, "sha256": "fixture"})
    monkeypatch.setattr(pilot, "check_profile", lambda config: {"model": config["model"]})
    monkeypatch.setattr(pilot.repair, "_import_benchmark", lambda: None)
    monkeypatch.setattr(pilot.repair, "Env", lambda bug, cutoff, **kwargs: SimpleNamespace(bug=bug))
    monkeypatch.setattr(pilot.repair, "bug_hunk", lambda env: ("dummy.cpp", seeds[env.bug].original))

    prompts = []

    class Model:
        cutoff = "2023-12-31Z"

        def check_endpoint(self):
            pass

        def chat(self, messages, *, retry):
            assert not retry
            prompts.append(messages)
            return "model output", {"finish_reason": "stop"}

    interrupted = False

    def validate(env, filename, source, reply, stats):
        nonlocal interrupted
        seed = seeds[env.bug]
        if reply == seed.patch:
            assert prompts == []
            return {"patch": "applied", "fixed": False,
                    "validation": {"stage": "regression"}, "diagnostic": seed.log}
        if not interrupted:
            interrupted = True
            return {"patch": "applied", "fixed": False, "validation": {"failure_kind": "timeout"}}
        return {"patch": "applied", "fixed": True, "validation": {"stage": "regression", "passed": True}}

    monkeypatch.setattr(pilot.repair, "Model", Model)
    monkeypatch.setattr(pilot, "validate_reply", validate)
    path = tmp_path / "report.json"
    args = ["--out", str(path)]
    with pytest.raises(SystemExit):
        pilot.main(args)
    partial = json.loads(path.read_bytes())
    assert len(partial["seed_checks"]) == 3 and len(prompts) == 1
    assert len(partial["cells"]) == 1 and not partial["complete"]
    assert pilot.main(args) == 0 and len(prompts) == 12
    report = json.loads(path.read_bytes())
    assert report["complete"] and all(row["outcome"]["fixed"] for row in report["cells"].values())
    assert pilot.main(args + ["--status"]) == 0 and len(prompts) == 12
