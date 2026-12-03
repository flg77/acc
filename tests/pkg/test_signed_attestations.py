"""Proposal 066 phase A — a signed AgentBOM and verified attestations.

G1: a BOM changed after signing fails ``acc-pkg bom verify``.
G2: an attestation counts only if its signature verifies against the signer
for its kind AND its subject is the package; a forged or mismatched
``eval_pass`` fails install.

The policy rules are tested pure.  The end-to-end cases run the real cosign
binary with a throwaway keypair (no network: keypair mode skips the
transparency log) and are skipped where cosign is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from acc.pkg.cli import EXIT_EC_FAILURE, EXIT_OK, EXIT_SIGNATURE, main
from acc.pkg.ec_policy import (
    DEFAULT_PREDICATE_TYPES,
    Attestation,
    EnterpriseContractPolicy,
    check_policy,
    load_attestations,
    load_policy,
)

REPO = Path(__file__).resolve().parents[2]
PROD_POLICY = REPO / "policy" / "enterprise-contract.prod.yaml"
DEV_POLICY = REPO / "policy" / "enterprise-contract.yaml"
_PKG_SHA = "a" * 64

needs_cosign = pytest.mark.skipif(shutil.which("cosign") is None, reason="cosign not installed")


# ---------------------------------------------------------------------------
# Policy rules (pure)
# ---------------------------------------------------------------------------


def _row(kind: str, *, sha: str = _PKG_SHA, verified: bool = False, **data) -> Attestation:
    return Attestation(kind=kind, sha256=sha, data=data, verified=verified)


def _signed_policy() -> EnterpriseContractPolicy:
    return EnterpriseContractPolicy(
        required_attestations=[{"kind": "eval_pass", "require_verdict_pass": True}],
        require_signed_attestations=True,
    )


def test_unsigned_row_does_not_count_when_signatures_are_required():
    result = check_policy(_signed_policy(), [_row("eval_pass", verdicts={"m": "pass"})],
                          subject_sha256=_PKG_SHA)
    assert not result.ok
    assert any("not signed" in v for v in result.violations)


def test_verified_row_about_this_package_passes():
    result = check_policy(_signed_policy(),
                          [_row("eval_pass", verified=True, verdicts={"m": "pass"})],
                          subject_sha256=_PKG_SHA)
    assert result.ok, result.violations


def test_row_about_another_package_never_counts():
    policy = EnterpriseContractPolicy(required_attestations=[{"kind": "eval_pass"}])
    result = check_policy(policy, [_row("eval_pass", sha="c" * 64, verified=True)],
                          subject_sha256=_PKG_SHA)
    assert not result.ok
    assert any("is not this package" in v for v in result.violations)


def test_failures_found_before_the_policy_are_reported():
    result = check_policy(EnterpriseContractPolicy(allow_empty_attestation_bundle=True), [],
                          violations_in=["x.att.bundle: cosign rejected the attestation"])
    assert not result.ok
    assert result.violations == ("x.att.bundle: cosign rejected the attestation",)


def test_a_bundle_file_cannot_claim_to_be_verified(tmp_path):
    f = tmp_path / "att.yaml"
    f.write_text(yaml.safe_dump([{"kind": "eval_pass", "sha256": _PKG_SHA, "verified": True}]),
                 encoding="utf-8")
    with pytest.raises(ValueError, match="set by acc-pkg"):
        load_attestations(f)


def test_predicate_types_map_to_kinds():
    policy = EnterpriseContractPolicy(required_attestations=[
        {"kind": "build_provenance", "predicate_type": "https://slsa.dev/provenance/v0.2"}])
    assert policy.kind_for_predicate_type("https://slsa.dev/provenance/v0.2") == "build_provenance"
    assert policy.kind_for_predicate_type(DEFAULT_PREDICATE_TYPES["eval_pass"]) == "eval_pass"
    assert policy.kind_for_predicate_type("https://example/other") == "https://example/other"


def test_shipped_policies_load():
    prod = load_policy(PROD_POLICY)
    dev = load_policy(DEV_POLICY)
    assert prod.require_signed_attestations and not prod.allow_empty_attestation_bundle
    assert {r.kind for r in prod.required_attestations} == {"eval_pass", "cat_abc_smoke"}
    assert dev.allow_empty_attestation_bundle and not dev.require_signed_attestations


# ---------------------------------------------------------------------------
# End to end with the real cosign binary
# ---------------------------------------------------------------------------


def _keypair(dirpath: Path) -> tuple[Path, Path]:
    dirpath.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cosign", "generate-key-pair"], cwd=dirpath, check=True,
                   capture_output=True, env={**_env(), "COSIGN_PASSWORD": "test"})
    return dirpath / "cosign.key", dirpath / "cosign.pub"


def _env() -> dict:
    import os
    return dict(os.environ)


@pytest.fixture
def signed_pkg(tmp_path, monkeypatch):
    """A fake package signed with a throwaway keypair."""
    monkeypatch.setenv("COSIGN_PASSWORD", "test")
    monkeypatch.delenv("COSIGN_PRIVATE_KEY", raising=False)
    key, pub = _keypair(tmp_path / "keys")
    pkg = tmp_path / "demo-0.1.0.accpkg"
    pkg.write_bytes(b"not really a tarball, but cosign signs bytes")
    from acc.pkg.publish import sign_blob
    sign_blob(pkg, key_path=str(key))
    return pkg, key, pub


def _attest(pkg: Path, key: Path, kind: str, predicate: dict, tmp_path: Path) -> Path:
    pred = tmp_path / f"{kind}.json"
    pred.write_text(json.dumps(predicate), encoding="utf-8")
    out = tmp_path / f"{pkg.name}.{kind}.att.bundle"
    rc = main(["--quiet", "attest", str(pkg), "--predicate", str(pred), "--type", kind,
               "--key", str(key), "-o", str(out)])
    assert rc == EXIT_OK
    return out


def _install_verify(pkg: Path, pub: Path, policy: Path, *bundles: Path, extra=()) -> int:
    argv = ["--quiet", "verify", str(pkg), "--key", str(pub), "--ec-policy", str(policy)]
    for b in bundles:
        argv += ["--attestation-bundle", str(b)]
    return main(argv + list(extra))


@needs_cosign
def test_prod_policy_accepts_signed_evidence(signed_pkg, tmp_path):
    pkg, key, pub = signed_pkg
    ev = _attest(pkg, key, "eval_pass", {"verdicts": {"granite": "pass"}}, tmp_path)
    smoke = _attest(pkg, key, "cat_abc_smoke", {"result": "pass"}, tmp_path)
    assert _install_verify(pkg, pub, PROD_POLICY, ev, smoke) == EXIT_OK


@needs_cosign
def test_prod_policy_refuses_no_evidence_dev_accepts_it(signed_pkg):
    pkg, _, pub = signed_pkg
    assert _install_verify(pkg, pub, PROD_POLICY) == EXIT_EC_FAILURE
    assert _install_verify(pkg, pub, DEV_POLICY) == EXIT_OK


@needs_cosign
def test_handwritten_row_fails_under_prod(signed_pkg, tmp_path, capsys):
    pkg, key, pub = signed_pkg
    smoke = _attest(pkg, key, "cat_abc_smoke", {"result": "pass"}, tmp_path)
    from acc.pkg.verify import sha256_file
    rows = tmp_path / "rows.yaml"
    rows.write_text(yaml.safe_dump([{"kind": "eval_pass", "sha256": sha256_file(pkg),
                                     "data": {"verdicts": {"granite": "pass"}}}]),
                    encoding="utf-8")
    rc = _install_verify(pkg, pub, PROD_POLICY, smoke, extra=["--attestations", str(rows)])
    assert rc == EXIT_EC_FAILURE
    assert "eval_pass: attestation is not signed" in capsys.readouterr().err


@needs_cosign
def test_genuine_attestation_for_another_package_fails(signed_pkg, tmp_path, capsys):
    pkg, key, pub = signed_pkg
    other = tmp_path / "other-0.1.0.accpkg"
    other.write_bytes(b"a different package")
    foreign = _attest(other, key, "eval_pass", {"verdicts": {"granite": "pass"}}, tmp_path)
    smoke = _attest(pkg, key, "cat_abc_smoke", {"result": "pass"}, tmp_path)
    assert _install_verify(pkg, pub, PROD_POLICY, foreign, smoke) == EXIT_EC_FAILURE
    assert "cosign rejected the attestation" in capsys.readouterr().err


@needs_cosign
def test_attestation_signed_by_someone_else_fails(signed_pkg, tmp_path, capsys):
    pkg, _, pub = signed_pkg
    rogue_key, _ = _keypair(tmp_path / "rogue")
    forged = _attest(pkg, rogue_key, "eval_pass", {"verdicts": {"granite": "pass"}}, tmp_path)
    assert _install_verify(pkg, pub, DEV_POLICY, forged) == EXIT_EC_FAILURE
    assert "cosign rejected the attestation" in capsys.readouterr().err


@needs_cosign
def test_per_kind_signer_lets_the_eval_attestor_differ(signed_pkg, tmp_path):
    pkg, key, pub = signed_pkg
    eval_key, eval_pub = _keypair(tmp_path / "evals")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({
        "require_signed_attestations": True,
        "required_attestations": [{
            "kind": "eval_pass", "require_verdict_pass": True,
            "signer": {"issuer": "eval-attestor", "subject_pattern": ".*",
                       "key_path": str(eval_pub)}}],
    }), encoding="utf-8")
    by_attestor = _attest(pkg, eval_key, "eval_pass", {"verdicts": {"m": "pass"}}, tmp_path)
    assert _install_verify(pkg, pub, policy, by_attestor) == EXIT_OK
    by_publisher = _attest(pkg, key, "eval_pass", {"verdicts": {"m": "pass"}}, tmp_path)
    assert _install_verify(pkg, pub, policy, by_publisher) == EXIT_EC_FAILURE


# ---------------------------------------------------------------------------
# G1 — the AgentBOM is signed
# ---------------------------------------------------------------------------


def _write_bom(path: Path, pub: Path) -> None:
    path.write_text(yaml.safe_dump({
        "apiVersion": "acc.ic3networks.com/v1alpha1", "kind": "AgentBOM",
        "metadata": {"name": "signed-bom"},
        "spec": {
            "schema_version": 2,
            "roles": [{"name": "assistant"}],
            "targets": ["edge"], "residency": "on-prem",
            "required_signer": {"issuer": "pilot-keypair", "subject_pattern": ".*",
                                "key_path": str(pub)},
            "capabilities": [{"name": "echo", "kind": "skill", "source": "builtin",
                              "sha256": "b" * 64}],
        },
    }, sort_keys=False), encoding="utf-8")


@needs_cosign
def test_signed_bom_verifies_and_an_edit_breaks_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COSIGN_PASSWORD", "test")
    key, pub = _keypair(tmp_path / "keys")
    bom = tmp_path / "bom.yaml"
    _write_bom(bom, pub)

    assert main(["--quiet", "bom", "sign", str(bom), "--key", str(key)]) == EXIT_OK
    assert (tmp_path / "bom.yaml.sig").is_file()
    assert main(["--quiet", "bom", "verify", str(bom), "--key", str(pub)]) == EXIT_OK

    bom.write_text(bom.read_text(encoding="utf-8").replace("on-prem", "on-prex"),
                   encoding="utf-8")
    capsys.readouterr()
    assert main(["--quiet", "bom", "verify", str(bom), "--key", str(pub)]) == EXIT_SIGNATURE
    assert "BOM signature does not verify" in capsys.readouterr().err


@needs_cosign
def test_bom_signer_from_the_file_itself_is_flagged(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COSIGN_PASSWORD", "test")
    key, pub = _keypair(tmp_path / "keys")
    bom = tmp_path / "bom.yaml"
    _write_bom(bom, pub)
    assert main(["--quiet", "bom", "sign", str(bom), "--key", str(key)]) == EXIT_OK
    capsys.readouterr()
    assert main(["--quiet", "bom", "verify", str(bom)]) == EXIT_OK
    assert "anchor it outside the file" in capsys.readouterr().err


def test_unsigned_bom_fails_unless_allowed(tmp_path, capsys):
    bom = tmp_path / "bom.yaml"
    _write_bom(bom, tmp_path / "missing.pub")
    assert main(["--quiet", "bom", "verify", str(bom)]) == EXIT_SIGNATURE
    assert "the BOM is not signed" in capsys.readouterr().err
    assert main(["--quiet", "bom", "verify", str(bom), "--allow-unsigned"]) == EXIT_OK
