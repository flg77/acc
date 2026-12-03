"""Run the ACC attestation policy as Rego (proposal 066 step 8).

``acc/pkg/data/conforma/acc_attestations.rego`` holds the same rules as
:func:`acc.pkg.ec_policy.check_policy`.  The YAML policy stays the one place
that says what a package must carry: it becomes ``data.rule_data`` for the
Rego, so the Tekton pipeline (Conforma) and ``acc-pkg install`` judge a
package with the same rules and the same parameters.

Engines, chosen with ``--ec-engine`` / ``ACC_EC_ENGINE``:

* ``yaml`` (default) — the Python checker; no binary needed.
* ``rego`` — ``ec validate input`` when Conforma's ``ec`` is on PATH, else
  ``opa eval``.  Neither present is an error, never a silent pass.

``tests/pkg/test_conforma.py`` runs a golden set through the Python checker
and ``opa`` and requires the same violations from both (066 G5).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from importlib import resources
from pathlib import Path
from typing import Any, Iterable

import yaml

from acc.pkg.ec_policy import Attestation, EnterpriseContractPolicy, PolicyCheckResult

logger = logging.getLogger("acc.pkg.conforma")

ENGINE_ENV = "ACC_EC_ENGINE"
ENGINES = ("yaml", "rego")


class RegoEngineError(Exception):
    """The Rego engine could not run (no ec / opa, or unreadable output)."""


def policy_dir() -> Path:
    """The shipped Rego policy directory."""
    return Path(str(resources.files("acc.pkg.data") / "conforma"))


def rule_data(policy: EnterpriseContractPolicy) -> dict[str, Any]:
    """The YAML policy as the Rego's ``data.rule_data``."""
    return {
        "allow_empty_attestation_bundle": policy.allow_empty_attestation_bundle,
        "require_signed_attestations": policy.require_signed_attestations,
        "required_attestations": [
            {"kind": r.kind, "predicate_type": r.predicate_type,
             "require_verdict_pass": r.require_verdict_pass}
            for r in policy.required_attestations
        ],
    }


def policy_input(
    attestations: Iterable[Attestation],
    *,
    subject_sha256: str | None = None,
    violations_in: Iterable[str] = (),
) -> dict[str, Any]:
    """The document the Rego judges."""
    return {
        "subject": {"sha256": subject_sha256 or ""},
        "violations_in": list(violations_in),
        "attestations": [a.model_dump(mode="json") for a in attestations],
    }


def _bin(name: str) -> str | None:
    raw = os.environ.get(f"ACC_{name.upper()}_BIN", "").strip()
    return shutil.which(raw or name)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    logger.debug("running %s", " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise RegoEngineError(f"failed to exec {cmd[0]}: {exc}") from exc


def _eval_opa(opa: str, doc: dict, data: dict, rego_dir: Path, tmp: Path) -> list[str]:
    inp, dat = tmp / "input.json", tmp / "data.json"
    inp.write_text(json.dumps(doc), encoding="utf-8")
    dat.write_text(json.dumps({"rule_data": data}), encoding="utf-8")
    rego = sorted(p for p in rego_dir.glob("*.rego") if not p.name.endswith("_test.rego"))
    if not rego:
        raise RegoEngineError(f"no Rego policy in {rego_dir}")
    cmd = [opa, "eval", "--format", "json", "-i", str(inp), "-d", str(dat)]
    for p in rego:
        cmd += ["-d", str(p)]
    result = _run(cmd + ["data.main.deny"])
    if result.returncode != 0:
        raise RegoEngineError(f"opa eval failed (rc={result.returncode}): {result.stderr.strip()}")
    try:
        out = json.loads(result.stdout)
        denies = out["result"][0]["expressions"][0]["value"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RegoEngineError(f"opa eval: unexpected output ({exc})") from exc
    return [str(d.get("msg", d)) for d in denies]


def _eval_ec(ec: str, doc: dict, data: dict, rego_dir: Path, tmp: Path) -> list[str]:
    inp, pol = tmp / "input.yaml", tmp / "policy.yaml"
    inp.write_text(yaml.safe_dump(doc), encoding="utf-8")
    pol.write_text(yaml.safe_dump({"sources": [{
        "policy": [str(rego_dir)],
        "ruleData": data,
    }]}), encoding="utf-8")
    result = _run([ec, "validate", "input", "--file", str(inp), "--policy", str(pol),
                   "--output", "json", "--show-successes"])
    try:
        out = json.loads(result.stdout)
    except ValueError as exc:
        raise RegoEngineError(
            f"ec validate input: unreadable output (rc={result.returncode}): "
            f"{result.stderr.strip()}"
        ) from exc
    msgs: list[str] = []
    evaluated = 0
    for f in out.get("filepaths") or []:
        evaluated += len(f.get("violations") or []) + len(f.get("successes") or [])
        msgs += [str(v.get("msg", v)) for v in f.get("violations") or []]
    if evaluated == 0:
        # No rule ran: a wrong path or namespace must never read as a pass.
        raise RegoEngineError("ec validate input evaluated no ACC rule")
    return msgs


def check_policy_rego(
    policy: EnterpriseContractPolicy,
    attestations: Iterable[Attestation],
    *,
    subject_sha256: str | None = None,
    violations_in: Iterable[str] = (),
    rego_dir: Path | None = None,
) -> PolicyCheckResult:
    """:func:`acc.pkg.ec_policy.check_policy`, judged by the Rego policy."""
    bundle = list(attestations)
    doc = policy_input(bundle, subject_sha256=subject_sha256, violations_in=violations_in)
    data = rule_data(policy)
    rego_dir = rego_dir or policy_dir()
    ec, opa = _bin("ec"), _bin("opa")
    if not (ec or opa):
        raise RegoEngineError("the rego engine needs Conforma's `ec` or `opa` on PATH")
    with tempfile.TemporaryDirectory(prefix="acc-rego-") as tmp:
        if ec:
            violations = _eval_ec(ec, doc, data, rego_dir, Path(tmp))
        else:
            violations = _eval_opa(str(opa), doc, data, rego_dir, Path(tmp))
    violations = sorted(set(violations))
    failed = {v.split(":", 1)[0] for v in violations}
    matched = tuple(r.kind for r in policy.required_attestations
                    if r.kind not in failed and any(a.kind == r.kind for a in bundle))
    return PolicyCheckResult(ok=not violations, violations=tuple(violations),
                             matched_kinds=matched)


def engine_from_env(flag: str | None = None) -> str:
    engine = (flag or os.environ.get(ENGINE_ENV, "") or "yaml").strip().lower()
    if engine not in ENGINES:
        raise ValueError(f"unknown EC engine {engine!r}; use one of {ENGINES}")
    return engine
