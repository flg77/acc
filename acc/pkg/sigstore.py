"""Private Sigstore endpoints for keyless signing (proposal 066 step 6).

By default cosign trusts the public Sigstore instance (Fulcio, Rekor and the
TUF root at tuf-repo-cdn.sigstore.dev).  Red Hat Trusted Artifact Signer
(RHTAS) runs the same services inside the cluster, and an air-gapped site has
no route to the public ones.  A catalog names its instance in
``catalogs.yaml``::

    catalogs:
      - id: acc-internal
        ...
        sigstore:
          fulcio_url: https://fulcio.rhtas.apps.example
          rekor_url:  https://rekor.rhtas.apps.example
          tuf_mirror: https://tuf.rhtas.apps.example
          tuf_root:   /etc/acc/sigstore/root.json

and ACC passes those to every keyless cosign call for that catalog.

The TUF root is fetched once with ``acc-pkg trust init`` (``cosign
initialize --mirror --root``) into a cache directory that belongs to that
mirror, and every later cosign call for the catalog runs with ``TUF_ROOT``
pointing there.  Two catalogs on the same RHTAS share the cache; catalogs on
different instances never read each other's root.

Keypair mode is untouched: the public key is the trust anchor and nothing is
logged to a transparency log.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

SIGSTORE_HOME_ENV = "ACC_SIGSTORE_HOME"


def sigstore_home() -> Path:
    """Where ACC keeps one TUF cache per mirror (``~/.acc/sigstore``)."""
    raw = os.environ.get(SIGSTORE_HOME_ENV, "").strip()
    return Path(raw) if raw else Path.home() / ".acc" / "sigstore"


class SigstoreEndpoints(BaseModel):
    """A Sigstore instance.  Every field empty = public Sigstore."""

    model_config = ConfigDict(extra="forbid")

    fulcio_url: str = Field("", description="Fulcio CA (signing only)")
    rekor_url: str = Field("", description="Rekor transparency log")
    tuf_mirror: str = Field("", description="TUF repository serving the trust root")
    tuf_root: str = Field("", description="initial root.json, shipped out of band")

    @property
    def is_public(self) -> bool:
        return not (self.fulcio_url or self.rekor_url or self.tuf_mirror)

    def tuf_cache(self) -> Path | None:
        """The ``TUF_ROOT`` cache for this mirror, or None for public Sigstore."""
        if not self.tuf_mirror:
            return None
        key = hashlib.sha256(self.tuf_mirror.rstrip("/").encode()).hexdigest()[:16]
        return sigstore_home() / key

    def sign_args(self) -> list[str]:
        """cosign ``sign-blob`` / ``attest-blob`` flags (keyless)."""
        args: list[str] = []
        if self.fulcio_url:
            args += ["--fulcio-url", self.fulcio_url]
        if self.rekor_url:
            args += ["--rekor-url", self.rekor_url]
        return args

    def verify_args(self) -> list[str]:
        """cosign ``verify-blob`` / ``verify-blob-attestation`` flags (keyless)."""
        return ["--rekor-url", self.rekor_url] if self.rekor_url else []

    def env(self) -> dict[str, str]:
        """Environment for a cosign call against this instance."""
        cache = self.tuf_cache()
        return {"TUF_ROOT": str(cache)} if cache is not None else {}

    def initialize_cmd(self, cosign: str) -> list[str]:
        """``cosign initialize`` for this mirror (``acc-pkg trust init``)."""
        if not self.tuf_mirror:
            raise ValueError("no tuf_mirror: public Sigstore needs no `trust init`")
        cmd = [cosign, "initialize", "--mirror", self.tuf_mirror]
        if self.tuf_root:
            cmd += ["--root", self.tuf_root]
        return cmd
