"""Cosign signature verification — Stage 0 slice 7.

This module enforces the **signing floor** described in brainstorm
Q3b: every ``.accpkg`` install verifies a cosign signature against
the resolving catalog's :class:`RequiredSigner` BEFORE the installer
unpacks anything.  No tier is exempt — community packages are signed
too; tiers differ only in policy depth, not signing presence.

Two verification modes
----------------------

* **Keypair** (Stage 0 pilot): the catalog declares
  ``required_signer.key_path = "/path/to/cosign.pub"``.  We invoke::

      cosign verify-blob --key <pub> --signature <sig> <pkg>

* **Keyless** (Stage 1+): the catalog declares
  ``required_signer.{issuer, subject_pattern}``.  We invoke::

      cosign verify-blob \\
        --certificate-oidc-issuer <issuer> \\
        --certificate-identity-regexp <subject_pattern> \\
        --signature <sig> <pkg>

Attestations (Stage 1.2, signed since proposal 066)
---------------------------------------------------

After the signature, ``verify()`` runs the Enterprise Contract policy over
the package's attestations.  Signed attestations are cosign bundles holding
an in-toto statement (``acc-pkg attest``); each is checked with::

    cosign verify-blob-attestation --bundle <b> --type <predicateType> <signer> <pkg>

against the signer the policy names for that kind (default: the package's
signer).  cosign refuses a statement whose subject is not this package; ACC
re-checks the subject digest itself before the predicate reaches the policy.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from acc.pkg.catalog import RequiredSigner
from acc.pkg.sigstore import SigstoreEndpoints

logger = logging.getLogger("acc.pkg.verify")

COSIGN_BIN_ENV = "ACC_COSIGN_BIN"
COSIGN_DEFAULT_BIN = "cosign"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class VerifyError(Exception):
    """Base for all verification failures."""


class CosignNotInstalled(VerifyError):
    """The ``cosign`` binary isn't on PATH (or at ``ACC_COSIGN_BIN``)."""


class SignatureRejected(VerifyError):
    """Cosign refused the signature.  Carries the cosign stderr for audit."""

    def __init__(self, msg: str, cosign_stderr: str) -> None:
        super().__init__(msg)
        self.cosign_stderr = cosign_stderr


class SignatureMissing(VerifyError):
    """No signature artefact was supplied AND the catalog requires signing.

    Stage 0 default: signing is required.  Operator override via the
    CLI ``--allow-unsigned`` flag is operator-explicit and
    audit-logged (slice 8).
    """


class EnterpriseContractRejected(VerifyError):
    """Stage 1.2 — EC policy violation.

    Cosign succeeded, but the attestation bundle (or its absence)
    violates the active Enterprise Contract policy.  Carries the full
    violations tuple for audit display.
    """

    def __init__(self, msg: str, violations: tuple[str, ...]) -> None:
        super().__init__(msg)
        self.violations = violations


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    mode: str                       # "keypair" | "keyless"
    cosign_stdout: str
    cosign_stderr: str
    signer_identity: str            # human-readable: pubkey path or OIDC identity


# ---------------------------------------------------------------------------
# Cosign binary discovery
# ---------------------------------------------------------------------------


def _cosign_bin() -> str:
    """Return the cosign executable path; raise if not found."""
    import os
    raw = os.environ.get(COSIGN_BIN_ENV, "").strip()
    candidate = raw or COSIGN_DEFAULT_BIN
    found = shutil.which(candidate)
    if not found:
        raise CosignNotInstalled(
            f"cosign binary not found on PATH "
            f"(set {COSIGN_BIN_ENV} to override; default tries {COSIGN_DEFAULT_BIN!r})"
        )
    return found


def _signer_args(required_signer: RequiredSigner) -> tuple[list[str], str]:
    """cosign flags + a human-readable identity for ``required_signer``."""
    if required_signer.mode == "keypair":
        key = Path(required_signer.key_path).resolve()
        if not key.is_file():
            raise VerifyError(
                f"keypair-mode catalog points at missing pubkey: {key}"
            )
        # Keypair mode is the air-gap / no-egress tier: the public key IS the
        # identity, and the signer publishes with `--tlog-upload=false`, so
        # there is no Rekor entry to find.  Without this, cosign 2.x fails with
        # "signature not found in transparency log" on every offline keypair
        # install (backlog 006 documents keypair as the `--insecure-ignore-tlog`
        # path).  Keyless mode is untouched — it still requires the tlog.
        return ["--key", str(key), "--insecure-ignore-tlog"], f"keypair:{key.name}"
    return (
        [
            "--certificate-oidc-issuer", required_signer.issuer,
            "--certificate-identity-regexp", required_signer.subject_pattern,
        ],
        f"keyless:{required_signer.issuer} ~ {required_signer.subject_pattern}",
    )


def _keyless_args(
    required_signer: RequiredSigner, sigstore: SigstoreEndpoints | None,
) -> tuple[list[str], dict[str, str]]:
    """Extra verify flags + env for a private Sigstore (066 step 6); keypair: none."""
    if sigstore is None or required_signer.mode == "keypair":
        return [], {}
    return sigstore.verify_args(), sigstore.env()


def _run_cosign(
    cmd: list[str], env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    import os  # noqa: PLC0415
    logger.debug("running %s", " ".join(cmd))
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=False,
            env={**os.environ, **env} if env else None,
        )
    except OSError as exc:
        raise CosignNotInstalled(f"failed to exec cosign: {exc}") from exc


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Signed attestations (proposal 066 step 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedStatement:
    """An in-toto statement whose signature and subject cosign verified."""

    predicate_type: str
    predicate: dict[str, Any]
    subject_sha256: str
    signer_identity: str
    bundle_path: Path


class AttestationRejected(VerifyError):
    """A signed attestation failed verification (signature, type or subject)."""


def _read_envelope(bundle_path: Path) -> dict[str, Any]:
    """The DSSE envelope inside a cosign attestation bundle.

    Handles cosign's two bundle shapes: the legacy ``--bundle`` JSON whose
    ``base64Signature`` is the DSSE envelope, and the protobuf-spec sigstore
    bundle with a ``dsseEnvelope``.
    """
    doc = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
    if "dsseEnvelope" in doc:
        return doc["dsseEnvelope"]
    return json.loads(base64.b64decode(doc["base64Signature"]))


def read_statement(bundle_path: Path) -> dict[str, Any]:
    """Return the in-toto statement inside a cosign attestation bundle.

    **Unverified** — used to learn the predicate type before verifying.
    """
    try:
        envelope = _read_envelope(bundle_path)
        statement = json.loads(base64.b64decode(envelope["payload"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AttestationRejected(
            f"{Path(bundle_path).name}: not a cosign attestation bundle ({exc})"
        ) from exc
    if not isinstance(statement, dict) or "predicateType" not in statement:
        raise AttestationRejected(
            f"{Path(bundle_path).name}: bundle payload is not an in-toto statement"
        )
    return statement


def verify_attestation(
    blob_path: Path,
    bundle_path: Path,
    required_signer: RequiredSigner,
    *,
    predicate_type: str | None = None,
    sigstore: SigstoreEndpoints | None = None,
) -> VerifiedStatement:
    """Verify one signed attestation about ``blob_path``.

    cosign checks the signature against ``required_signer``, the predicate
    type, and that a subject digest matches the blob.  ACC then re-reads the
    statement and requires a sha256 subject equal to the blob's digest, so a
    predicate never reaches the policy without that binding.
    """
    blob_path = Path(blob_path).resolve()
    bundle_path = Path(bundle_path).resolve()
    statement = read_statement(bundle_path)
    ptype = predicate_type or str(statement.get("predicateType", ""))
    signer_flags, identity = _signer_args(required_signer)
    extra, env = _keyless_args(required_signer, sigstore)
    cmd = [_cosign_bin(), "verify-blob-attestation", "--type", ptype, *signer_flags, *extra]
    if required_signer.mode == "keypair":
        # NEVER hand a keypair verification the bundle: cosign 2.4 then
        # verifies against the public key embedded in the bundle's `cert`
        # field instead of --key, so an attestation signed with ANY key
        # passes.  The bare DSSE envelope as --signature is checked against
        # --key.  (Keyless keeps --bundle: there the cert is checked against
        # the Fulcio root and the identity regex.)
        import tempfile  # noqa: PLC0415
        try:
            envelope = _read_envelope(bundle_path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AttestationRejected(
                f"{bundle_path.name}: not a cosign attestation bundle ({exc})"
            ) from exc
        with tempfile.TemporaryDirectory(prefix="acc-att-") as tmp:
            env_path = Path(tmp) / "envelope.json"
            env_path.write_text(json.dumps(envelope), encoding="utf-8")
            result = _run_cosign(cmd + ["--signature", str(env_path), str(blob_path)])
    else:
        result = _run_cosign(cmd + ["--bundle", str(bundle_path), str(blob_path)], env)
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise AttestationRejected(
            f"{bundle_path.name}: cosign rejected the attestation "
            f"(signer={identity}): {detail[-1] if detail else 'rc=' + str(result.returncode)}"
        )
    digest = sha256_file(blob_path)
    subjects = {
        str((s.get("digest") or {}).get("sha256", ""))
        for s in statement.get("subject") or [] if isinstance(s, dict)
    }
    if digest not in subjects:
        raise AttestationRejected(
            f"{bundle_path.name}: statement subject is not {blob_path.name} "
            f"(sha256 {digest[:12]}...)"
        )
    predicate = statement.get("predicate")
    return VerifiedStatement(
        predicate_type=ptype,
        predicate=predicate if isinstance(predicate, dict) else {},
        subject_sha256=digest,
        signer_identity=identity,
        bundle_path=bundle_path,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def verify_signature(
    blob_path: Path,
    signature_path: Path | None,
    required_signer: RequiredSigner,
    *,
    bundle_path: Path | None = None,
    sigstore: SigstoreEndpoints | None = None,
) -> VerifyResult:
    """Check a cosign signature on any blob (a package, an AgentBOM).

    The signature half of :func:`verify`, without the EC policy.  Raises
    :class:`SignatureMissing`, :class:`CosignNotInstalled` or
    :class:`SignatureRejected`.
    """
    blob_path = Path(blob_path).resolve()
    if not blob_path.is_file():
        raise VerifyError(f"not found: {blob_path}")
    have_bundle = bundle_path is not None and Path(bundle_path).is_file()
    have_sig = signature_path is not None and Path(signature_path).is_file()
    if not have_sig and not have_bundle:
        raise SignatureMissing(
            f"no signature at {signature_path} and no sigstore bundle; "
            "the signing floor "
            "requires every install to carry a cosign signature "
            "(override with the operator-explicit --allow-unsigned)"
        )

    cosign = _cosign_bin()
    signer_flags, signer_identity = _signer_args(required_signer)
    extra, env = _keyless_args(required_signer, sigstore)
    cmd = [cosign, "verify-blob", *signer_flags, *extra]
    # Keypair mode verifies with --key + the detached signature when there is
    # one; keyless always needs the bundle (for the cert).
    #
    # KEYLESS NEEDS THE CERTIFICATE.  A detached `.sig` is only the
    # signature bytes — cosign has no key and no cert, and refuses with
    # "provide a key with --key or --sk, a certificate to verify against
    # with --certificate, or a bundle with --bundle".  ACC surfaced that
    # as SignatureRejected, indistinguishable from a genuinely bad
    # signature, so keyless verification could NEVER succeed
    # (acc-spearhead#92).  The sigstore bundle carries signature + cert +
    # Rekor entry, and publishers already emit it next to the .sig — pass
    # it and drop --signature, which cosign rejects alongside --bundle.
    use_bundle = have_bundle and (required_signer.mode != "keypair" or not have_sig)
    if use_bundle:
        # --bundle supersedes --signature; cosign rejects both together.
        cmd += ["--bundle", str(Path(bundle_path).resolve())]
    else:
        assert signature_path is not None
        cmd += ["--signature", str(signature_path)]
    cmd += [str(blob_path)]

    result = _run_cosign(cmd, env)
    if result.returncode != 0:
        raise SignatureRejected(
            f"cosign rejected the signature (rc={result.returncode}); "
            f"signer={signer_identity}",
            cosign_stderr=result.stderr,
        )

    logger.info(
        "verified %s against %s (mode=%s)",
        blob_path.name, signer_identity, required_signer.mode,
    )
    return VerifyResult(
        ok=True,
        mode=required_signer.mode,
        cosign_stdout=result.stdout,
        cosign_stderr=result.stderr,
        signer_identity=signer_identity,
    )


def verify(
    pkg_path: Path,
    signature_path: Path | None,
    required_signer: RequiredSigner,
    *,
    bundle_path: Path | None = None,
    attestations_path: Path | None = None,
    attestation_bundles: Sequence[Path] = (),
    ec_policy_path: Path | None = None,
    sigstore: SigstoreEndpoints | None = None,
    ec_engine: str = "yaml",
) -> VerifyResult:
    """Verify ``pkg_path`` against ``signature_path`` for ``required_signer``.

    Stage 1.2: the resolved EC policy at ``ec_policy_path`` (default
    :data:`acc.pkg.ec_policy.DEFAULT_POLICY_PATH`) runs after cosign
    succeeds, over the unsigned rows in ``attestations_path`` and the signed
    in-toto bundles in ``attestation_bundles`` (proposal 066).  Policy
    violations raise :class:`EnterpriseContractRejected` — a sub-error of
    :class:`VerifyError`.

    Returns a :class:`VerifyResult` on success.  Raises:

    * :class:`SignatureMissing` if NEITHER ``signature_path`` nor
      ``bundle_path`` exists.  A publisher may ship only the bundle —
      that is still a signed artefact, so it satisfies the floor.
    * :class:`CosignNotInstalled` if cosign isn't on PATH.
    * :class:`SignatureRejected` if cosign returns non-zero (carries
      the cosign stderr for audit).
    * :class:`EnterpriseContractRejected` if the EC policy fails, including
      a signed attestation that did not verify.
    """
    pkg_path = pkg_path.resolve()
    if not pkg_path.is_file():
        raise VerifyError(f"package not found: {pkg_path}")
    sig_result = verify_signature(
        pkg_path, signature_path, required_signer, bundle_path=bundle_path,
        sigstore=sigstore,
    )

    # Stage 1.2 — Enterprise Contract policy depth.
    from acc.pkg.ec_policy import (  # noqa: PLC0415
        Attestation, check_policy, load_attestations, load_policy,
    )
    policy = load_policy(ec_policy_path)
    attestations = load_attestations(attestations_path)
    pkg_digest = sha256_file(pkg_path)
    pre_violations: list[str] = []
    for bundle in attestation_bundles:
        try:
            statement = read_statement(Path(bundle))
            ptype = str(statement.get("predicateType", ""))
            kind = policy.kind_for_predicate_type(ptype)
            row = policy.row_for_kind(kind)
            signer = row.signer if row is not None and row.signer else required_signer
            verified = verify_attestation(
                pkg_path, Path(bundle), signer, predicate_type=ptype,
                sigstore=sigstore,
            )
        except AttestationRejected as exc:
            pre_violations.append(str(exc))
            continue
        attestations.append(Attestation(
            kind=kind,
            sha256=verified.subject_sha256,
            predicate_type=verified.predicate_type,
            data=verified.predicate,
            verified=True,
            signer_identity=verified.signer_identity,
        ))
    if ec_engine == "rego":
        # 066 step 8: the same rules, judged by the Rego policy (ec or opa).
        from acc.pkg.conforma import RegoEngineError, check_policy_rego  # noqa: PLC0415
        try:
            policy_result = check_policy_rego(
                policy, attestations,
                subject_sha256=pkg_digest, violations_in=pre_violations,
            )
        except RegoEngineError as exc:
            raise VerifyError(f"EC policy (rego engine): {exc}") from exc
    else:
        policy_result = check_policy(
            policy, attestations,
            subject_sha256=pkg_digest, violations_in=pre_violations,
        )
    if not policy_result.ok:
        logger.warning(
            "ec_policy: %d violation(s) for %s: %s",
            len(policy_result.violations), pkg_path.name,
            "; ".join(policy_result.violations),
        )
        raise EnterpriseContractRejected(
            f"EC policy violations ({len(policy_result.violations)}): "
            + "; ".join(policy_result.violations),
            violations=policy_result.violations,
        )
    if policy_result.matched_kinds:
        logger.info(
            "ec_policy: %d required attestation(s) matched: %s",
            len(policy_result.matched_kinds),
            ", ".join(policy_result.matched_kinds),
        )
    elif policy.required_attestations:
        # No attestations matched but no violations either — means
        # empty bundle + allow_empty_attestation_bundle=true.  Note
        # the soft-pass for audit.
        logger.info(
            "ec_policy: empty attestation bundle accepted (policy.allow_empty_attestation_bundle=true)"
        )

    return sig_result


def is_cosign_available() -> bool:
    """Check whether the cosign binary is reachable.

    Useful for the CLI to print a helpful "cosign not installed; install
    it before running verify/install" message rather than a stack
    trace.
    """
    try:
        _cosign_bin()
        return True
    except CosignNotInstalled:
        return False
