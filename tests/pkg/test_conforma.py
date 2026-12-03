"""The Rego policy and the Python checker agree (proposal 066 step 8, G5).

A golden set of packages runs through :func:`acc.pkg.ec_policy.check_policy`
and through ``opa eval`` on the shipped Rego; both must report the same
violations.  ``opa`` is required (skipped where absent); Conforma's ``ec``
runs the same Rego in the pipeline and is exercised on the cluster.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from acc.pkg.conforma import (
    RegoEngineError, check_policy_rego, engine_from_env, policy_dir, rule_data,
)
from acc.pkg.ec_policy import Attestation, EnterpriseContractPolicy, check_policy, load_policy

REPO = Path(__file__).resolve().parents[2]
SHA = "a" * 64
OTHER = "c" * 64
needs_opa = pytest.mark.skipif(shutil.which("opa") is None, reason="opa not installed")


def _a(kind="eval_pass", *, sha=SHA, verified=True, pt="", **data) -> Attestation:
    return Attestation(kind=kind, sha256=sha, predicate_type=pt, data=data, verified=verified)


PROD = load_policy(REPO / "policy" / "enterprise-contract.prod.yaml")
DEV = load_policy(REPO / "policy" / "enterprise-contract.yaml")
PINNED = EnterpriseContractPolicy(required_attestations=[
    {"kind": "build_provenance", "predicate_type": "https://slsa.dev/provenance/v1"},
    {"kind": "eval_pass", "require_verdict_pass": True}])
PASS = {"verdicts": {"granite": "pass", "llama": "pass"}}

# (id, policy, attestations, subject, violations_in)
GOLDEN = [
    ("prod-good", PROD, [_a(**PASS), _a("cat_abc_smoke", result="pass")], SHA, []),
    ("prod-empty", PROD, [], SHA, []),
    ("dev-empty", DEV, [], SHA, []),
    ("dev-empty-but-rejected-bundle", DEV, [], SHA, ["x.att.bundle: cosign rejected"]),
    ("prod-unsigned", PROD, [_a(verified=False, **PASS), _a("cat_abc_smoke")], SHA, []),
    ("prod-signed-preferred", PROD,
     [_a(verified=False, verdicts={"m": "fail"}), _a(**PASS), _a("cat_abc_smoke")], SHA, []),
    ("prod-foreign-subject", PROD, [_a(sha=OTHER, **PASS), _a("cat_abc_smoke")], SHA, []),
    ("prod-failed-models", PROD,
     [_a(verdicts={"z": "fail", "a": "error", "m": "pass"}), _a("cat_abc_smoke")], SHA, []),
    ("prod-no-verdicts", PROD, [_a(), _a("cat_abc_smoke")], SHA, []),
    ("prod-verdicts-not-a-map", PROD, [_a(verdicts=["pass"]), _a("cat_abc_smoke")], SHA, []),
    ("dev-partial-bundle", DEV, [_a(verified=False, **PASS)], SHA, []),
    ("pinned-type-mismatch", PINNED,
     [_a("build_provenance", pt="https://slsa.dev/provenance/v0.2"), _a(**PASS)], SHA, []),
    ("pinned-type-ok", PINNED,
     [_a("build_provenance", pt="https://slsa.dev/provenance/v1"), _a(**PASS)], SHA, []),
    ("no-subject-known", PROD, [_a(sha=OTHER, **PASS), _a("cat_abc_smoke", sha=OTHER)], None, []),
    ("empty-policy", EnterpriseContractPolicy(), [], SHA, []),
]


@needs_opa
@pytest.mark.parametrize("case", GOLDEN, ids=[g[0] for g in GOLDEN])
def test_rego_matches_python(case, monkeypatch) -> None:
    monkeypatch.setenv("ACC_EC_BIN", "no-such-ec-binary")   # force the opa path
    _, policy, atts, subject, pre = case
    py = check_policy(policy, atts, subject_sha256=subject, violations_in=pre)
    rego = check_policy_rego(policy, atts, subject_sha256=subject, violations_in=pre)
    assert rego.ok == py.ok
    assert set(rego.violations) == set(py.violations)


def test_golden_set_covers_both_verdicts() -> None:
    verdicts = {check_policy(p, a, subject_sha256=s, violations_in=v).ok
                for _, p, a, s, v in GOLDEN}
    assert verdicts == {True, False} and len(GOLDEN) >= 10


def test_rule_data_mirrors_the_yaml() -> None:
    rd = rule_data(PROD)
    assert rd["require_signed_attestations"] and not rd["allow_empty_attestation_bundle"]
    assert {r["kind"] for r in rd["required_attestations"]} == {"eval_pass", "cat_abc_smoke"}


def test_policy_ships_with_the_package() -> None:
    assert (policy_dir() / "acc_attestations.rego").is_file()


def test_no_engine_is_an_error_not_a_pass(monkeypatch) -> None:
    monkeypatch.setenv("ACC_EC_BIN", "no-such-ec")
    monkeypatch.setenv("ACC_OPA_BIN", "no-such-opa")
    with pytest.raises(RegoEngineError):
        check_policy_rego(PROD, [], subject_sha256=SHA)


def test_engine_selection(monkeypatch) -> None:
    monkeypatch.delenv("ACC_EC_ENGINE", raising=False)
    assert engine_from_env() == "yaml"
    monkeypatch.setenv("ACC_EC_ENGINE", "rego")
    assert engine_from_env() == "rego"
    assert engine_from_env("yaml") == "yaml"
    with pytest.raises(ValueError):
        engine_from_env("cue")


@needs_opa
def test_opa_unit_tests_pass() -> None:
    result = subprocess.run(["opa", "test", str(policy_dir())], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@needs_opa
def test_install_path_uses_rego_engine(monkeypatch, tmp_path) -> None:
    """verify(ec_engine='rego') judges the same as the YAML checker end to end."""
    from tests.pkg.test_signed_attestations import _keypair
    from acc.pkg.catalog import RequiredSigner
    from acc.pkg.publish import sign_blob
    from acc.pkg.verify import EnterpriseContractRejected, verify

    if shutil.which("cosign") is None:
        pytest.skip("cosign not installed")
    monkeypatch.setenv("COSIGN_PASSWORD", "test")
    monkeypatch.delenv("COSIGN_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("ACC_EC_BIN", "no-such-ec")
    key, pub = _keypair(tmp_path / "k")
    pkg = tmp_path / "p-0.1.0.accpkg"
    pkg.write_bytes(b"x")
    sign_blob(pkg, key_path=str(key))
    signer = RequiredSigner(issuer="k", subject_pattern=".*", key_path=str(pub))
    prod = REPO / "policy" / "enterprise-contract.prod.yaml"
    with pytest.raises(EnterpriseContractRejected, match="attestation bundle is empty"):
        verify(pkg, Path(str(pkg) + ".sig"), signer, ec_policy_path=prod, ec_engine="rego")
    verify(pkg, Path(str(pkg) + ".sig"), signer,
           ec_policy_path=REPO / "policy" / "enterprise-contract.yaml", ec_engine="rego")
