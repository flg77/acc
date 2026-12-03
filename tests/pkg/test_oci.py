"""Packages as OCI artifacts (proposal 066 step 5, G3).

The hermetic cases run the real ``oras`` against an OCI image layout on disk
(no registry, no network) and the real ``cosign`` with a throwaway keypair;
they are skipped where either binary is missing.  The live check against Quay
is an ACC TEST doc (066 §7).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from acc.catalog.store import RejectedUpload, _check_oci_ref
from acc.pkg.catalog import Catalog, CatalogIndexEntry, ResolvedPackage
from acc.pkg.cli import EXIT_EC_FAILURE, EXIT_OK, EXIT_USER_ERROR, main
from acc.pkg.oci import OciError, OciRef, fetch, push

from tests.pkg.test_signed_attestations import (  # noqa: F401 — fixture
    DEV_POLICY, PROD_POLICY, _attest, signed_pkg,
)

DIGEST = "sha256:" + "a" * 64
needs_tools = pytest.mark.skipif(
    shutil.which("oras") is None or shutil.which("cosign") is None,
    reason="oras and cosign needed",
)


# ---------------------------------------------------------------------------
# References (pure)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text, repo, tag, digest, layout", [
    ("oci://quay.io/acc/roles:0.1.2", "quay.io/acc/roles", "0.1.2", "", False),
    (f"oci://quay.io/acc/roles@{DIGEST}", "quay.io/acc/roles", "", DIGEST, False),
    (f"oci://quay.io/acc/roles:0.1.2@{DIGEST}", "quay.io/acc/roles", "0.1.2", DIGEST, False),
    ("oci://localhost:5000/acc/roles", "localhost:5000/acc/roles", "", "", False),
    ("oci-layout://C:/tmp/layout:1.0.0", "C:/tmp/layout", "1.0.0", "", True),
    ("oci-layout:///srv/layout", "/srv/layout", "", "", True),
])
def test_parse(text, repo, tag, digest, layout) -> None:
    ref = OciRef.parse(text)
    assert (ref.repository, ref.tag, ref.digest, ref.layout) == (repo, tag, digest, layout)


def test_target_prefers_digest_and_defaults_latest() -> None:
    assert OciRef.parse("oci://r/x").target() == "r/x:latest"
    assert OciRef.parse(f"oci://r/x:1@{DIGEST}").target() == f"r/x@{DIGEST}"


@pytest.mark.parametrize("bad", ["quay.io/x", "oci://", "oci://r/x@sha256:short", "https://r/x"])
def test_parse_rejects(bad) -> None:
    with pytest.raises(OciError):
        OciRef.parse(bad)


def test_install_requires_a_digest(capsys) -> None:
    assert main(["install", "oci://quay.io/acc/roles:0.1.2", "--key", "k.pub"]) == EXIT_USER_ERROR
    assert "pins by digest" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Catalog: the server records the ref, the client checks the tarball
# ---------------------------------------------------------------------------


def test_store_accepts_only_a_pinned_registry_ref() -> None:
    assert _check_oci_ref(f" oci://quay.io/acc/roles@{DIGEST}\n".encode()) == \
        f"oci://quay.io/acc/roles@{DIGEST}\n".encode()
    for bad in (b"oci://quay.io/acc/roles:0.1.2", f"oci-layout:///x@{DIGEST}".encode(), b"junk"):
        with pytest.raises(RejectedUpload):
            _check_oci_ref(bad)


def test_index_entry_carries_oci_ref() -> None:
    entry = CatalogIndexEntry.model_validate({
        "name": "@acc/x", "version": "1.0.0", "tarball_sha256": "b" * 64,
        "oci_ref": f"oci://quay.io/acc/x@{DIGEST}"})
    assert entry.oci_ref.endswith(DIGEST)


def _resolved(tmp_path: Path, oci_ref: str, sha: str) -> ResolvedPackage:
    cat = Catalog.model_validate({"id": "c", "tier": "trusted", "mode": "file", "path": str(tmp_path),
                                  "required_signer": {"issuer": "i", "subject_pattern": ".*"}})
    entry = CatalogIndexEntry(name="@acc/demo", version="0.1.0", tarball_sha256=sha, oci_ref=oci_ref)
    return ResolvedPackage(catalog=cat, entry=entry)


# ---------------------------------------------------------------------------
# Hermetic round trip with the real oras + cosign
# ---------------------------------------------------------------------------


@pytest.fixture
def pushed(signed_pkg, tmp_path):
    pkg, key, pub = signed_pkg
    ev = _attest(pkg, key, "eval_pass", {"verdicts": {"granite": "pass"}}, tmp_path)
    smoke = _attest(pkg, key, "cat_abc_smoke", {"result": "pass"}, tmp_path)
    layout = tmp_path / "layout"
    result = push(pkg, f"oci-layout://{layout.as_posix()}:0.1.0",
                  signature=Path(str(pkg) + ".sig"), bundle=Path(str(pkg) + ".bundle"),
                  attestations=[ev, smoke])
    return pkg, pub, result


@needs_tools
def test_push_attaches_signature_and_attestations(pushed, tmp_path) -> None:
    pkg, _, result = pushed
    assert result.ref.pinned and result.ref.layout
    assert len(result.referrers) == 3
    got = fetch(result.ref, tmp_path / "out")
    assert got.package.read_bytes() == pkg.read_bytes()
    assert got.signature is not None and got.signature.read_bytes() == Path(str(pkg) + ".sig").read_bytes()
    assert sorted(a.name for a in got.attestations) == sorted(
        f"{pkg.name}.{k}.att.bundle" for k in ("eval_pass", "cat_abc_smoke"))


@needs_tools
def test_fetch_by_tag_pins_the_digest(pushed, tmp_path) -> None:
    _, _, result = pushed
    by_tag = fetch(f"oci-layout://{result.ref.repository}:0.1.0", tmp_path / "out")
    assert by_tag.ref.digest == result.ref.digest


@needs_tools
def test_verify_from_oci_passes_prod_policy_with_referrers(pushed) -> None:
    _, pub, result = pushed
    ref = str(result.ref)
    assert main(["--quiet", "verify", ref, "--key", str(pub),
                 "--ec-policy", str(PROD_POLICY)]) == EXIT_OK


@needs_tools
def test_verify_from_oci_without_attestations_fails_prod(signed_pkg, tmp_path) -> None:
    pkg, _, pub = signed_pkg
    result = push(pkg, f"oci-layout://{(tmp_path / 'bare').as_posix()}:0.1.0",
                  signature=Path(str(pkg) + ".sig"))
    assert main(["--quiet", "verify", str(result.ref), "--key", str(pub),
                 "--ec-policy", str(PROD_POLICY)]) == EXIT_EC_FAILURE
    assert main(["--quiet", "verify", str(result.ref), "--key", str(pub),
                 "--ec-policy", str(DEV_POLICY)]) == EXIT_OK


@needs_tools
def test_fetch_refuses_a_foreign_artifact(tmp_path) -> None:
    import subprocess
    layout = tmp_path / "foreign"
    (tmp_path / "f.txt").write_text("hello", encoding="utf-8")
    subprocess.run(["oras", "push", "--oci-layout", f"{layout.as_posix()}:1", "f.txt",
                    "--artifact-type", "application/vnd.example"],
                   cwd=tmp_path, check=True, capture_output=True)
    with pytest.raises(OciError, match="not an ACC package"):
        fetch(f"oci-layout://{layout.as_posix()}:1", tmp_path / "out")


@needs_tools
def test_cli_push_and_fetch(signed_pkg, tmp_path, capsys) -> None:
    pkg, _, _ = signed_pkg
    ref = f"oci-layout://{(tmp_path / 'cli').as_posix()}:0.1.0"
    assert main(["--json", "push", str(pkg), ref]) == EXIT_OK
    pushed = json.loads(capsys.readouterr().out)
    assert pushed["digest"].startswith("sha256:")
    out = tmp_path / "fetched"
    assert main(["--json", "fetch", ref, "-o", str(out)]) == EXIT_OK
    got = json.loads(capsys.readouterr().out)
    assert got["digest"] == pushed["digest"]
    assert (out / pkg.name).read_bytes() == pkg.read_bytes()
    assert (out / (pkg.name + ".sig")).is_file()


@needs_tools
def test_cli_push_refuses_unsigned(tmp_path, capsys) -> None:
    pkg = tmp_path / "u-0.1.0.accpkg"
    pkg.write_bytes(b"x")
    ref = f"oci-layout://{(tmp_path / 'u').as_posix()}:0.1.0"
    assert main(["push", str(pkg), ref]) != EXIT_OK
    assert "not signed" in capsys.readouterr().err


@needs_tools
def test_catalog_fetch_uses_oci_ref_and_checks_the_hash(pushed, tmp_path) -> None:
    from acc.pkg.fetch import TarballDownloadFailed, _materialise
    from acc.pkg.verify import sha256_file
    pkg, _, result = pushed
    good = _resolved(tmp_path, f"oci-layout://{result.ref.repository}@{result.ref.digest}",
                     sha256_file(pkg))
    tar, sig, bundle, atts = _materialise(good, tmp_path / "m1")
    assert tar.read_bytes() == pkg.read_bytes() and sig is not None and len(atts) == 2
    bad = _resolved(tmp_path, good.entry.oci_ref, "c" * 64)
    with pytest.raises(TarballDownloadFailed, match="does not match"):
        _materialise(bad, tmp_path / "m2")
