"""Packages as OCI artifacts (proposal 066 step 5).

A ``.accpkg`` is pushed to a registry (Quay, or any OCI registry) as an
artifact of type ``application/vnd.acc.pkg.v1+tar`` with the tarball as its
single layer.  Its signature, sigstore bundle and attestation bundles travel as
**referrers** of that manifest, so one digest names the package and everything
that vouches for it::

    quay.io/acc/finance-roles@sha256:…            application/vnd.acc.pkg.v1+tar
      ├── referrer  application/vnd.acc.pkg.signature.v1     <pkg>.sig, <pkg>.bundle
      └── referrer  application/vnd.acc.pkg.attestation.v1   <pkg>.eval-pass-v1.att.bundle

Nothing about trust changes: the signature and attestations are still about
the tarball's sha256 and are verified by :mod:`acc.pkg.verify` exactly as for a
file.  The registry is transport.

The work is done by ``oras`` (``ACC_ORAS_BIN``, same discovery as cosign).
References:

* ``oci://quay.io/acc/finance-roles:0.1.2`` or ``…@sha256:<digest>`` — a registry;
* ``oci-layout://<dir>:<tag>`` or ``…@sha256:<digest>`` — an OCI image layout on
  disk (air gap, removable media, tests).

Registry credentials come from oras' own store (``oras login``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

logger = logging.getLogger("acc.pkg.oci")

ORAS_BIN_ENV = "ACC_ORAS_BIN"
ORAS_DEFAULT_BIN = "oras"

ARTIFACT_TYPE = "application/vnd.acc.pkg.v1+tar"
LAYER_MEDIA_TYPE = "application/vnd.acc.pkg.layer.v1.tar+gzip"
SIGNATURE_TYPE = "application/vnd.acc.pkg.signature.v1"
ATTESTATION_TYPE = "application/vnd.acc.pkg.attestation.v1"
_SIG_MEDIA_TYPE = "application/vnd.dev.cosign.signature"
_BUNDLE_MEDIA_TYPE = "application/vnd.dev.sigstore.bundle+json"
_ATT_MEDIA_TYPE = "application/vnd.dev.sigstore.bundle+json;kind=attestation"

SCHEMES = ("oci://", "oci-layout://")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class OciError(Exception):
    """An OCI push or fetch failed."""


class OrasNotInstalled(OciError):
    """The ``oras`` binary isn't on PATH (or at ``ACC_ORAS_BIN``)."""


def is_oci_ref(text: str) -> bool:
    return str(text).startswith(SCHEMES)


@dataclass(frozen=True)
class OciRef:
    """A parsed ``oci://`` / ``oci-layout://`` reference."""

    repository: str          # registry/repo, or the layout directory
    tag: str = ""
    digest: str = ""
    layout: bool = False

    @classmethod
    def parse(cls, text: str) -> "OciRef":
        layout = text.startswith("oci-layout://")
        if not is_oci_ref(text):
            raise OciError(f"not an OCI reference (want oci:// or oci-layout://): {text!r}")
        body = text.split("://", 1)[1]
        digest = ""
        if "@" in body:
            body, digest = body.rsplit("@", 1)
            if not _DIGEST_RE.match(digest):
                raise OciError(f"bad digest in {text!r}: want sha256:<64 hex>")
        tag = ""
        head, sep, tail = body.rpartition(":")
        # A tag is the part after the last ':' that holds no path separator
        # (so registry ports and Windows drive letters are not tags).
        if sep and tail and not re.search(r"[/\\]", tail) and len(head) > 1:
            body, tag = head, tail
        if not body:
            raise OciError(f"empty repository in {text!r}")
        return cls(repository=body, tag=tag, digest=digest, layout=layout)

    @property
    def pinned(self) -> bool:
        return bool(self.digest)

    def target(self) -> str:
        """The reference as oras takes it (digest wins over tag)."""
        if self.digest:
            return f"{self.repository}@{self.digest}"
        return f"{self.repository}:{self.tag or 'latest'}"

    def with_digest(self, digest: str) -> "OciRef":
        return OciRef(self.repository, self.tag, digest, self.layout)

    def __str__(self) -> str:
        scheme = "oci-layout://" if self.layout else "oci://"
        return scheme + (f"{self.repository}@{self.digest}" if self.digest
                         else f"{self.repository}:{self.tag or 'latest'}")


@dataclass(frozen=True)
class PushResult:
    ref: OciRef                      # pinned by digest
    referrers: dict[str, str]        # artifact type -> referrer manifest digest


@dataclass
class FetchedPackage:
    ref: OciRef                      # pinned by digest
    package: Path
    signature: Path | None = None
    bundle: Path | None = None
    attestations: list[Path] = field(default_factory=list)


# ---------------------------------------------------------------------------
# oras plumbing
# ---------------------------------------------------------------------------


def _oras_bin() -> str:
    raw = os.environ.get(ORAS_BIN_ENV, "").strip()
    found = shutil.which(raw or ORAS_DEFAULT_BIN)
    if not found:
        raise OrasNotInstalled(
            f"oras binary not found on PATH (set {ORAS_BIN_ENV} to override; "
            f"default tries {ORAS_DEFAULT_BIN!r})"
        )
    return found


def is_oras_available() -> bool:
    try:
        _oras_bin()
        return True
    except OrasNotInstalled:
        return False


def _oras(args: list[str], ref: OciRef, *, plain_http: bool, cwd: Path | None = None) -> str:
    cmd = [_oras_bin(), *args]
    if ref.layout:
        cmd.append("--oci-layout")
    elif plain_http:
        cmd.append("--plain-http")
    logger.debug("running %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=cwd)
    except OSError as exc:
        raise OrasNotInstalled(f"failed to exec oras: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise OciError(f"oras {args[0]} {ref} failed (rc={result.returncode}): {detail}")
    return result.stdout


def _json(text: str, what: str) -> dict:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise OciError(f"oras {what}: unreadable output ({exc})") from exc


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------


def push(
    package: Path,
    ref: OciRef | str,
    *,
    signature: Path | None = None,
    bundle: Path | None = None,
    attestations: Sequence[Path] = (),
    plain_http: bool = False,
) -> PushResult:
    """Push ``package`` and attach its signature and attestations as referrers."""
    ref = OciRef.parse(ref) if isinstance(ref, str) else ref
    package = Path(package).resolve()
    if not package.is_file():
        raise OciError(f"package not found: {package}")
    if ref.digest:
        raise OciError("push to a tag, not a digest: the digest is the result")
    if ref.layout:
        Path(ref.repository).mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="acc-oci-push-") as tmp:
        stage = Path(tmp)
        # oras records each file's name as its title; stage under fixed names
        # so the registry never carries a local path.
        shutil.copyfile(package, stage / package.name)
        out = _oras(["push", ref.target(), "--artifact-type", ARTIFACT_TYPE,
                     f"{package.name}:{LAYER_MEDIA_TYPE}", "--format", "json"],
                    ref, plain_http=plain_http, cwd=stage)
        digest = str(_json(out, "push").get("digest", ""))
        if not _DIGEST_RE.match(digest):
            raise OciError(f"oras push returned no digest for {ref}")
        pinned = ref.with_digest(digest)

        referrers: dict[str, str] = {}
        sig_files: list[str] = []
        for src, suffix, mtype in ((signature, ".sig", _SIG_MEDIA_TYPE),
                                   (bundle, ".bundle", _BUNDLE_MEDIA_TYPE)):
            if src is not None and Path(src).is_file():
                name = package.name + suffix
                shutil.copyfile(src, stage / name)
                sig_files.append(f"{name}:{mtype}")
        if sig_files:
            referrers[SIGNATURE_TYPE] = _attach(pinned, SIGNATURE_TYPE, sig_files, stage, plain_http)
        for i, att in enumerate(attestations):
            att = Path(att)
            if not att.is_file():
                raise OciError(f"attestation bundle not found: {att}")
            name = att.name if att.name.endswith(".att.bundle") else f"{package.name}.{i}.att.bundle"
            shutil.copyfile(att, stage / name)
            referrers[f"{ATTESTATION_TYPE}#{name}"] = _attach(
                pinned, ATTESTATION_TYPE, [f"{name}:{_ATT_MEDIA_TYPE}"], stage, plain_http)
    logger.info("pushed %s as %s (%d referrer(s))", package.name, pinned, len(referrers))
    return PushResult(ref=pinned, referrers=referrers)


def _attach(subject: OciRef, artifact_type: str, files: list[str], cwd: Path,
            plain_http: bool) -> str:
    out = _oras(["attach", subject.target(), "--artifact-type", artifact_type,
                 *files, "--format", "json"], subject, plain_http=plain_http, cwd=cwd)
    return str(_json(out, "attach").get("digest", ""))


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


def resolve(ref: OciRef | str, *, plain_http: bool = False) -> OciRef:
    """Pin ``ref`` to the digest its tag points at now."""
    ref = OciRef.parse(ref) if isinstance(ref, str) else ref
    if ref.digest:
        return ref
    digest = _oras(["resolve", ref.target()], ref, plain_http=plain_http).strip()
    if not _DIGEST_RE.match(digest):
        raise OciError(f"oras resolve {ref}: unexpected output {digest!r}")
    return ref.with_digest(digest)


def fetch(ref: OciRef | str, dest: Path, *, plain_http: bool = False) -> FetchedPackage:
    """Pull the package at ``ref`` and its signature / attestation referrers into ``dest``.

    Each referrer lands in its own subdirectory, so a referrer can never
    overwrite the package or another referrer's files.
    """
    pinned = resolve(ref, plain_http=plain_http)
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)

    manifest = _json(_oras(["manifest", "fetch", pinned.target()], pinned,
                           plain_http=plain_http), "manifest fetch")
    if manifest.get("artifactType") != ARTIFACT_TYPE:
        raise OciError(f"{pinned} is not an ACC package "
                       f"(artifactType {manifest.get('artifactType')!r}, want {ARTIFACT_TYPE!r})")
    layers = manifest.get("layers") or []
    if len(layers) != 1 or layers[0].get("mediaType") != LAYER_MEDIA_TYPE:
        raise OciError(f"{pinned}: expected exactly one {LAYER_MEDIA_TYPE} layer")

    pkg_dir = dest / "package"
    _oras(["pull", pinned.target(), "-o", str(pkg_dir)], pinned, plain_http=plain_http)
    pulled = [p for p in pkg_dir.iterdir() if p.is_file()]
    if len(pulled) != 1 or not pulled[0].name.endswith(".accpkg"):
        raise OciError(f"{pinned}: the artifact did not hold one .accpkg file")
    result = FetchedPackage(ref=pinned, package=pulled[0])

    tree = _json(_oras(["discover", pinned.target(), "--format", "json"], pinned,
                       plain_http=plain_http), "discover")
    for n, referrer in enumerate(tree.get("referrers") or []):
        rtype = referrer.get("artifactType")
        if rtype not in (SIGNATURE_TYPE, ATTESTATION_TYPE):
            continue
        rdir = dest / f"referrer-{n}"
        _oras(["pull", pinned.with_digest(str(referrer.get("digest", ""))).target(),
               "-o", str(rdir)], pinned, plain_http=plain_http)
        for f in sorted(p for p in rdir.iterdir() if p.is_file()):
            if rtype == ATTESTATION_TYPE and f.name.endswith(".att.bundle"):
                result.attestations.append(f)
            elif rtype == SIGNATURE_TYPE and f.name.endswith(".sig") and result.signature is None:
                result.signature = f
            elif rtype == SIGNATURE_TYPE and f.name.endswith(".bundle") and result.bundle is None:
                result.bundle = f
    logger.info("fetched %s (signature=%s, bundle=%s, %d attestation(s))", pinned,
                bool(result.signature), bool(result.bundle), len(result.attestations))
    return result
