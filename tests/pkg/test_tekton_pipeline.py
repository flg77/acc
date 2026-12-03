"""Static checks on the RHTAP lane Tekton template (proposal 066 step 7).

The template has not run on a cluster yet (066 §8 Q1); these tests pin what
can be checked without one: the Chains type hint, the declared results and
params, and that the gate runs the production policy with the Rego engine.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

PIPELINE = Path(__file__).resolve().parents[2] / "gitops" / "tekton" / "pipelines" / "accpkg-build.yaml"


def _doc() -> dict:
    return yaml.safe_load(PIPELINE.read_text(encoding="utf-8"))


def _tasks() -> dict[str, dict]:
    return {t["name"]: t for t in _doc()["spec"]["tasks"]}


def test_chains_type_hint_is_a_pipeline_result() -> None:
    results = {r["name"]: r for r in _doc()["spec"]["results"]}
    hint = results["PKG-ARTIFACT_OUTPUTS"]
    assert hint["type"] == "object"
    assert set(hint["properties"]) == {"uri", "digest", "isBuildArtifact"}
    task_results = {r["name"] for r in _tasks()["sign-push"]["taskSpec"]["results"]}
    assert {"PKG-ARTIFACT_OUTPUTS", "pkg-ref"} <= task_results


def test_order_puts_the_gate_before_listing() -> None:
    tasks = _tasks()
    assert tasks["gate"]["runAfter"] == ["sign-push"]
    for t in ("catalog", "agentbom", "conforma"):
        assert tasks[t]["runAfter"] == ["gate"], t


def test_gate_runs_prod_policy_with_rego() -> None:
    script = _tasks()["gate"]["taskSpec"]["steps"][0]["script"]
    assert "--ec-engine rego" in script and "--subject" in script
    params = {p["name"]: p for p in _doc()["spec"]["params"]}
    assert params["policy-path"]["default"] == "policy/enterprise-contract.prod.yaml"


def test_every_param_reference_is_declared() -> None:
    text = PIPELINE.read_text(encoding="utf-8")
    declared = {p["name"] for p in _doc()["spec"]["params"]}
    for t in _tasks().values():
        declared |= {p["name"] for p in (t.get("taskSpec") or {}).get("params", [])}
    used = set(re.findall(r"\$\(params\.([a-z0-9-]+)\)", text))
    assert used <= declared, used - declared


def test_no_task_reads_another_tasks_result_inside_its_script() -> None:
    for name, t in _tasks().items():
        for step in (t.get("taskSpec") or {}).get("steps", []):
            assert "$(tasks." not in step.get("script", ""), name
