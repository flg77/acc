"""Private Sigstore (RHTAS) endpoints reach every keyless cosign call (066 step 6).

cosign is mocked at :func:`subprocess.run`: these tests pin the flags and the
``TUF_ROOT`` cosign is started with.  Signing and verifying against a real
RHTAS with egress to public Sigstore blocked is the live check (066 §7, G4).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from acc.pkg.catalog import Catalog, RequiredSigner
from acc.pkg.cli import main
from acc.pkg.publish import attest_blob, sign_blob
from acc.pkg.sigstore import SigstoreEndpoints
from acc.pkg.verify import verify_signature

RHTAS = SigstoreEndpoints(
    fulcio_url="https://fulcio.rhtas.example",
    rekor_url="https://rekor.rhtas.example",
    tuf_mirror="https://tuf.rhtas.example",
)
KEYLESS = RequiredSigner(issuer="https://keycloak.example/realms/acc", subject_pattern=".*")


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ACC_SIGSTORE_HOME", str(tmp_path / "sigstore"))
    monkeypatch.setattr("acc.pkg.verify._cosign_bin", lambda: "cosign")
    monkeypatch.setattr("acc.pkg.publish._cosign_bin", lambda: "cosign")
    monkeypatch.delenv("COSIGN_PRIVATE_KEY", raising=False)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict | None]] = []

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="Verified OK\n", stderr="")


def _flag(cmd: list[str], name: str) -> str | None:
    return cmd[cmd.index(name) + 1] if name in cmd else None


def test_public_sigstore_is_the_default() -> None:
    e = SigstoreEndpoints()
    assert e.is_public and e.sign_args() == [] and e.verify_args() == [] and e.env() == {}
    assert Catalog.model_validate({
        "id": "c", "tier": "community", "mode": "file", "path": "/x",
        "required_signer": {"issuer": "i", "subject_pattern": ".*"},
    }).sigstore.is_public


def test_catalog_parses_sigstore_block() -> None:
    cat = Catalog.model_validate({
        "id": "internal", "tier": "trusted", "mode": "file", "path": "/x",
        "required_signer": {"issuer": "i", "subject_pattern": ".*"},
        "sigstore": RHTAS.model_dump(),
    })
    assert cat.sigstore.rekor_url == "https://rekor.rhtas.example"
    with pytest.raises(ValueError):
        Catalog.model_validate({
            "id": "x", "tier": "trusted", "mode": "file", "path": "/x",
            "required_signer": {"issuer": "i", "subject_pattern": ".*"},
            "sigstore": {"rekor": "typo"},
        })


def test_tuf_cache_belongs_to_the_mirror(tmp_path: Path) -> None:
    a = RHTAS.tuf_cache()
    assert a is not None and a.parent == tmp_path / "sigstore"
    assert a == SigstoreEndpoints(tuf_mirror="https://tuf.rhtas.example/").tuf_cache()
    assert a != SigstoreEndpoints(tuf_mirror="https://tuf.other.example").tuf_cache()


def test_keyless_verify_uses_private_rekor_and_tuf_root(tmp_path: Path) -> None:
    blob, bundle = tmp_path / "x.accpkg", tmp_path / "x.accpkg.bundle"
    blob.write_bytes(b"pkg")
    bundle.write_text("{}", encoding="utf-8")
    rec = _Recorder()
    with patch("acc.pkg.verify.subprocess.run", rec):
        verify_signature(blob, None, KEYLESS, bundle_path=bundle, sigstore=RHTAS)
    cmd, env = rec.calls[0]
    assert _flag(cmd, "--rekor-url") == "https://rekor.rhtas.example"
    assert env is not None and env["TUF_ROOT"] == str(RHTAS.tuf_cache())


def test_keypair_verify_ignores_endpoints(tmp_path: Path) -> None:
    blob, sig, pub = tmp_path / "x", tmp_path / "x.sig", tmp_path / "k.pub"
    for f in (blob, sig, pub):
        f.write_bytes(b"x")
    rec = _Recorder()
    with patch("acc.pkg.verify.subprocess.run", rec):
        verify_signature(blob, sig, RequiredSigner(issuer="k", subject_pattern=".*",
                                                   key_path=str(pub)), sigstore=RHTAS)
    cmd, env = rec.calls[0]
    assert "--rekor-url" not in cmd and env is None


def test_keyless_sign_and_attest_use_private_fulcio_and_rekor(tmp_path: Path) -> None:
    blob, pred = tmp_path / "x.accpkg", tmp_path / "p.json"
    blob.write_bytes(b"pkg")
    pred.write_text("{}", encoding="utf-8")
    rec = _Recorder()
    with patch("acc.pkg.publish.subprocess.run", rec):
        sign_blob(blob, identity_token="t", sigstore=RHTAS)
        attest_blob(blob, pred, "https://x/y/v1", identity_token="t", sigstore=RHTAS)
    for cmd, env in rec.calls:
        assert _flag(cmd, "--fulcio-url") == "https://fulcio.rhtas.example"
        assert _flag(cmd, "--rekor-url") == "https://rekor.rhtas.example"
        assert env["TUF_ROOT"] == str(RHTAS.tuf_cache())


def test_trust_init_with_mirror(tmp_path: Path, capsys) -> None:
    root = tmp_path / "root.json"
    root.write_text("{}", encoding="utf-8")
    rec = _Recorder()
    with patch("subprocess.run", rec):
        rc = main(["--json", "trust", "init", "--mirror", "https://tuf.rhtas.example",
                   "--root", str(root)])
    assert rc == 0
    cmd, env = rec.calls[0]
    assert cmd[1:] == ["initialize", "--mirror", "https://tuf.rhtas.example", "--root", str(root)]
    assert env["TUF_ROOT"] == str(RHTAS.tuf_cache())
    assert RHTAS.tuf_cache().is_dir()


def test_trust_init_from_catalog_and_errors(tmp_path: Path, monkeypatch, capsys) -> None:
    cats = tmp_path / "catalogs.yaml"
    cats.write_text(yaml.safe_dump({"catalogs": [
        {"id": "internal", "tier": "trusted", "mode": "file", "path": str(tmp_path),
         "required_signer": {"issuer": "i", "subject_pattern": ".*"},
         "sigstore": {"tuf_mirror": "https://tuf.rhtas.example"}},
        {"id": "public", "tier": "community", "mode": "file", "path": str(tmp_path),
         "required_signer": {"issuer": "i", "subject_pattern": ".*"}},
    ]}), encoding="utf-8")
    monkeypatch.setenv("ACC_USER_CATALOG", str(cats))
    monkeypatch.setattr("acc.pkg.catalog.list_catalogs",
                        lambda workspace=None: [Catalog.model_validate(c) for c in
                                                yaml.safe_load(cats.read_text())["catalogs"]])
    rec = _Recorder()
    with patch("subprocess.run", rec):
        assert main(["trust", "init", "--catalog", "internal"]) == 0
        assert main(["trust", "init", "--catalog", "public"]) == 1
        assert main(["trust", "init", "--catalog", "nope"]) == 1
        assert main(["trust", "init"]) == 1
        assert main(["trust", "init", "--mirror", "https://m", "--root", str(tmp_path / "missing.json")]) == 1
    assert len(rec.calls) == 1
    assert "public Sigstore" in capsys.readouterr().err
