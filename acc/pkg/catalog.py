"""Layered catalog loader + resolver — Stage 0 slice 6.

The catalog file is the seam between Assistant decisions and
``acc-pkg install`` (brainstorm Q3b).  It declares **where** packages
live, **what tier** they belong to, and **which signer identity**
their cosign signatures must match.

Layering
--------

Three locations, narrowest scope wins on name collisions:

* **System**:    ``/etc/acc/catalogs.yaml`` (root-installed)
* **User**:      ``~/.acc/catalogs.yaml``
* **Workspace**: ``<cwd>/.acc/catalogs.yaml`` (per-collective override)

Within a single layer, ``priority:`` (higher wins) breaks ties when
two catalogs advertise the same ``@scope/name``.  Lower-numbered
priority = lower precedence (npm-style, not nice-style).

Modes
-----

* ``mode: https`` — fetches ``<url>/index.json`` listing available
  ``(name, version, sha256, signature_url)`` tuples.
* ``mode: file`` — globs ``<path>/<scope>/<name>-*.accpkg`` directly.
  Used for offline / edge bundles AND for the Stage-0 dev hub on
  acc1 K8s (operator publishes via ``kubectl cp`` → glob picks it up).

Both modes feed the same resolver; ``acc-pkg install`` doesn't care
which one served the bytes — the signing-floor check (slice 7)
applies identically.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from acc.pkg.sigstore import SigstoreEndpoints

logger = logging.getLogger("acc.pkg.catalog")


# ---------------------------------------------------------------------------
# Default catalog file locations
# ---------------------------------------------------------------------------

SYSTEM_CATALOG_PATH = Path("/etc/acc/catalogs.yaml")
USER_CATALOG_PATH = Path.home() / ".acc" / "catalogs.yaml"
WORKSPACE_CATALOG_DIR = ".acc"


def system_catalog_path() -> Path:
    return Path(os.environ.get("ACC_SYSTEM_CATALOG", str(SYSTEM_CATALOG_PATH)))


def user_catalog_path() -> Path:
    return Path(os.environ.get("ACC_USER_CATALOG", str(USER_CATALOG_PATH)))


def workspace_catalog_path(workspace: Path | None = None) -> Path:
    ws = workspace or Path.cwd()
    return ws / WORKSPACE_CATALOG_DIR / "catalogs.yaml"


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


# The signing tiers permitted by brainstorm Q3b.  Difference between
# them is policy depth, not signing presence — every tier requires a
# valid cosign signature against ``required_signer`` (slice 7
# enforces).
Tier = Literal["trusted", "tp", "community", "self"]
Mode = Literal["https", "file"]


class RequiredSigner(BaseModel):
    """Cosign identity a catalog requires of its signers.

    Two verification modes, distinguished by ``key_path``:

    * **Keyless (Stage 1+, default)**: ``issuer`` + ``subject_pattern``
      drive ``cosign verify-blob --certificate-oidc-issuer ...
      --certificate-identity-regexp ...``.
    * **Keypair (Stage 0 pilot)**: ``key_path`` points at a local
      cosign public-key PEM file; ``cosign verify-blob --key <path>``.
      ``issuer`` is kept (as a free-form audit label) but the regex
      check is skipped because the key IS the identity.
    """

    model_config = ConfigDict(extra="forbid")

    issuer: str = Field(..., description="OIDC issuer URL (or audit label in keypair mode)")
    subject_pattern: str = Field(
        ..., description="Regex matched against the cert subject (ignored in keypair mode)"
    )
    key_path: str = Field(
        "",
        description=(
            "If set, switches to keypair-mode verification using this "
            "PEM public key (Stage 0 pilot)."
        ),
    )

    @property
    def mode(self) -> str:
        return "keypair" if self.key_path else "keyless"

    @model_validator(mode="after")
    def _check_regex(self) -> "RequiredSigner":
        # In keyless mode subject_pattern must compile; in keypair mode
        # it's advisory only but we still validate it to catch typos.
        try:
            re.compile(self.subject_pattern)
        except re.error as exc:
            raise ValueError(
                f"invalid subject_pattern regex: {exc}"
            ) from exc
        return self


class Catalog(BaseModel):
    """One catalog entry as it appears in ``catalogs.yaml``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    tier: Tier
    mode: Mode
    required_signer: RequiredSigner
    priority: int = 100
    url: str = ""
    path: str = ""
    # A private Sigstore (RHTAS) this catalog's keyless signers use (066 step 6).
    # Empty = public Sigstore.
    sigstore: SigstoreEndpoints = Field(default_factory=SigstoreEndpoints)

    @model_validator(mode="after")
    def _check_mode_url_path(self) -> "Catalog":
        if self.mode == "https":
            if not self.url:
                raise ValueError("mode=https catalogs require url")
            if self.path:
                raise ValueError("mode=https catalogs must not declare path")
            if not (self.url.startswith("https://") or self.url.startswith("http://")):
                raise ValueError(
                    f"https catalog url must start with http(s)://: {self.url!r}"
                )
        else:  # file
            if not self.path:
                raise ValueError("mode=file catalogs require path")
            if self.url:
                raise ValueError("mode=file catalogs must not declare url")
        return self


class CatalogFile(BaseModel):
    """Top-level container — ``catalogs:`` as a list."""

    model_config = ConfigDict(extra="forbid")

    catalogs: list[Catalog] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Catalog index (the data a catalog serves)
# ---------------------------------------------------------------------------


class CatalogIndexEntry(BaseModel):
    """One row of a catalog's ``index.json`` (https mode) or one matched
    glob entry (file mode).
    """

    # Tolerate unknown fields: the published index.json schema evolves (newer
    # generators add fields such as `bundle_url`) and an older agent's resolver
    # must not reject the entire catalog over a field it doesn't consume.
    # Forbidding extras made EVERY entry fail validation, so the index parsed to
    # zero entries → "no catalog advertises X" (proposal 032 §11 catalog schema
    # drift, observed live: extra_forbidden on `bundle_url`).
    model_config = ConfigDict(extra="ignore")

    name: str
    version: str
    tarball_sha256: str = Field(..., min_length=64, max_length=64)
    tarball_url: str = ""             # https mode
    tarball_path: str = ""            # file mode
    signature_url: str = ""           # https mode (relative or absolute)
    signature_path: str = ""          # file mode
    # Sigstore bundle (cosign --bundle): an alternative to the detached
    # signature that the publisher (acc-pkg publish) emits alongside it.
    # Accepted + carried so a newer catalog index parses; verification
    # still uses the detached signature today (acc-spearhead#92).
    bundle_url: str = ""              # https mode
    bundle_path: str = ""             # file mode
    # oci://<repo>@sha256:<digest> (066 step 5).  When set and oras is
    # available, the package, signature and attestations are pulled from the
    # registry; the tarball must still hash to tarball_sha256.
    oci_ref: str = ""


class ResolvedPackage(BaseModel):
    """The catalog resolver's output: chosen catalog + index entry,
    plus any alternates that also advertise this ``@scope/name``.
    """

    model_config = ConfigDict(extra="forbid")

    catalog: Catalog
    entry: CatalogIndexEntry
    alternates: list[Catalog] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Layered loading
# ---------------------------------------------------------------------------


def _load_one(path: Path) -> list[Catalog]:
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"malformed YAML in {path}: {exc}") from exc
    parsed = CatalogFile.model_validate(data)
    return parsed.catalogs


#: The catalog every ACC install starts connected to (openspec 20260603).
#:
#: Before this, a fresh host had NO catalogs at all: the three file layers all
#: default to paths that do not exist, so ``/catalog list`` reported "(none
#: configured)" and nothing could be resolved until an operator hand-wrote a
#: file.  That contradicted the product assumption that ACC always reaches its
#: own catalog and lists the rest from there.
#:
#: ``tier: community`` is deliberate and is NOT a statement that this catalog is
#: untrusted -- it selects the DEEPEST install-time policy (proposal 045 Q1), so
#: the shipped default is checked at least as hard as anything an operator adds
#: by hand.  The signer below is a real trust anchor: it is the GitHub Actions
#: OIDC identity that ``publish-family-packs.yml`` signs with, so a package is
#: only installable if it was built by that workflow in that repo.
_BUILTIN_CATALOG_SPEC: dict = {
    "id": "acc-canonical",
    "tier": "community",
    "mode": "https",
    "url": "https://flg77.github.io/acc-ecosystem",
    "priority": 100,
    "required_signer": {
        "issuer": "https://token.actions.githubusercontent.com",
        "subject_pattern": r"^https://github\.com/flg77/acc-ecosystem/",
    },
}


def builtin_catalogs() -> list[Catalog]:
    """The built-in default catalog layer, freshly constructed.

    Built per call rather than shared at module scope: :class:`Catalog` is a
    mutable Pydantic model, and a caller that edited a shared instance would
    silently change what every later caller resolves against.
    """
    return [Catalog.model_validate(_BUILTIN_CATALOG_SPEC)]


def load_catalogs(workspace: Path | None = None) -> list[list[Catalog]]:
    """Return ``[builtin, system, user, workspace]`` catalog layers.

    The outer list preserves layer order from broad to narrow; the
    resolver walks it in reverse so workspace wins.  Empty layers
    produce empty inner lists.

    The built-in layer is the broadest, so every configured layer outranks it.
    A built-in entry is **dropped entirely** when any file layer declares the
    same id -- that is what makes it overridable: an operator who writes their
    own ``acc-canonical`` (an internal mirror, a ``mode: file`` path for an
    air-gapped site) replaces the default rather than racing it, and
    ``/catalog list`` shows one entry instead of two confusing ones.

    Note the consequence of always shipping a default: a host with no network
    will attempt this catalog on resolve and log a fetch warning.  Overriding
    the id with a ``mode: file`` catalog is the supported way to point an
    isolated site somewhere reachable.
    """
    system = _load_one(system_catalog_path())
    user = _load_one(user_catalog_path())
    ws = _load_one(workspace_catalog_path(workspace))
    configured = {c.id for c in (*system, *user, *ws)}
    builtin = [c for c in builtin_catalogs() if c.id not in configured]
    return [builtin, system, user, ws]


# ---------------------------------------------------------------------------
# Index fetching — per mode
# ---------------------------------------------------------------------------


class IndexFetchError(Exception):
    """An index could not be fetched or parsed.

    :func:`fetch_index` swallows this to an empty list so the resolver can keep
    walking other catalogs; :func:`fetch_index_strict` re-raises it so the
    diagnostic path can tell an unreachable catalog apart from a genuinely
    absent package (proposal 032 Finding D).
    """


def _fetch_index_https_strict(catalog: Catalog) -> list[CatalogIndexEntry]:
    """Fetch + parse ``<url>/index.json`` for an https catalog, RAISING
    :class:`IndexFetchError` on any network/parse failure (no silent []).
    """
    index_url = catalog.url.rstrip("/") + "/index.json"
    try:
        with urllib.request.urlopen(index_url, timeout=10) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.URLError as exc:
        raise IndexFetchError(f"GET {index_url}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IndexFetchError(f"{index_url}: malformed index.json ({exc})") from exc
    return [CatalogIndexEntry.model_validate(e) for e in data.get("packages", [])]


def _fetch_index_https(catalog: Catalog) -> list[CatalogIndexEntry]:
    """Best-effort https index fetch: logs + returns [] on failure so the
    resolver can keep walking the remaining catalogs.
    """
    try:
        return _fetch_index_https_strict(catalog)
    except IndexFetchError as exc:
        logger.warning("catalog %s: %s", catalog.id, exc)
        return []


_ACCPKG_RE = re.compile(r"^(?P<name>[^/]+)-(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\.accpkg$")


def _fetch_index_file(catalog: Catalog) -> list[CatalogIndexEntry]:
    """Glob ``<path>/<scope>/<name>-<version>.accpkg`` for a file catalog.

    Filename pattern: ``<name>-<version>.accpkg`` directly under
    ``<path>/<scope>/`` — matches what the bundler + Stage-0 dev hub
    produce.  Sidecar ``.sha256`` and ``.sig`` files are picked up
    from the same dir.
    """
    base = Path(catalog.path)
    if not base.is_dir():
        return []
    entries: list[CatalogIndexEntry] = []
    for scope_dir in sorted(base.iterdir()):
        if not scope_dir.is_dir():
            continue
        scope = scope_dir.name
        for accpkg in sorted(scope_dir.glob("*.accpkg")):
            m = _ACCPKG_RE.match(accpkg.name)
            if not m:
                continue
            name = f"@{scope}/{m['name']}"
            version = m["version"]
            sha_file = accpkg.with_suffix(".accpkg.sha256")
            if not sha_file.is_file():
                logger.warning(
                    "catalog %s: %s missing sidecar sha256 — skipping",
                    catalog.id, accpkg.name,
                )
                continue
            sha = sha_file.read_text(encoding="utf-8").strip().split()[0]
            sig_file = accpkg.with_suffix(".accpkg.sig")
            entries.append(
                CatalogIndexEntry(
                    name=name,
                    version=version,
                    tarball_sha256=sha,
                    tarball_path=str(accpkg),
                    signature_path=str(sig_file) if sig_file.is_file() else "",
                )
            )
    return entries


def fetch_index(catalog: Catalog) -> list[CatalogIndexEntry]:
    """Mode-agnostic index fetcher (best-effort: [] on failure)."""
    if catalog.mode == "https":
        return _fetch_index_https(catalog)
    return _fetch_index_file(catalog)


def fetch_index_strict(catalog: Catalog) -> list[CatalogIndexEntry]:
    """Like :func:`fetch_index` but RAISES :class:`IndexFetchError` instead of
    swallowing fetch/parse failures — lets :func:`explain_resolution_failure`
    distinguish an unreachable catalog from a genuinely absent package
    (proposal 032 Finding D).
    """
    if catalog.mode == "https":
        return _fetch_index_https_strict(catalog)
    return _fetch_index_file(catalog)


def explain_resolution_failure(
    name: str, constraint: str, *, workspace: Path | None = None
) -> str:
    """Build a self-diagnosing message for a failed resolve (proposal 032 Finding D).

    The bare "no catalog advertises X matching C" cannot distinguish three very
    different causes: the catalog could not be FETCHED (egress / availability —
    the live coding-pack symptom hid here), the name is genuinely ABSENT, or the
    name IS published but no version satisfies the constraint. Re-walk the
    catalogs once (only on the failure path) and say which. Never let the
    diagnostic itself mask the original failure.
    """
    try:
        consulted: list[str] = []
        fetch_failures: dict[str, str] = {}
        versions_seen: list[str] = []
        for catalog in _iter_layered(workspace):
            consulted.append(catalog.id)
            try:
                index = fetch_index_strict(catalog)
            except IndexFetchError as exc:
                fetch_failures[catalog.id] = str(exc)
                continue
            versions_seen.extend(e.version for e in index if e.name == name)
        return _format_resolution_failure(
            name, constraint, consulted, fetch_failures, sorted(set(versions_seen))
        )
    except Exception as exc:  # noqa: BLE001 — diagnostics must never mask the failure
        return (
            f"no catalog advertises {name} matching {constraint!r} "
            f"(diagnostics unavailable: {exc})"
        )


def _format_resolution_failure(
    name: str,
    constraint: str,
    consulted: list[str],
    fetch_failures: dict[str, str],
    versions_seen: list[str],
) -> str:
    """Pure formatter for :func:`explain_resolution_failure` (unit-tested)."""
    head = f"no catalog advertises {name} matching {constraint!r}"
    detail: list[str] = []
    if not consulted:
        detail.append("no catalogs are configured")
    if fetch_failures:
        fails = "; ".join(f"{cid} ({err})" for cid, err in fetch_failures.items())
        detail.append(
            f"{len(fetch_failures)}/{len(consulted)} catalog(s) could not be fetched "
            f"(check egress / availability): {fails}"
        )
    if versions_seen:
        detail.append(
            f"{name} IS published at {', '.join(versions_seen)} but none satisfy "
            f"{constraint!r} — check the version constraint"
        )
    elif consulted and not fetch_failures:
        detail.append(
            f"{name} is not present in any reachable catalog "
            f"({', '.join(consulted)}) — stale index or wrong package name"
        )
    return head + (" — " + "; ".join(detail) if detail else "")


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def _iter_layered(workspace: Path | None) -> Iterator[Catalog]:
    """Yield catalogs in resolution order: workspace > user > system,
    and within each layer by priority desc.
    """
    layers = load_catalogs(workspace)
    # Reverse so workspace (last loaded) is walked first
    for layer in reversed(layers):
        # Stable sort: priority desc, then id asc for determinism
        for cat in sorted(layer, key=lambda c: (-c.priority, c.id)):
            yield cat


def resolve(
    name: str,
    version: str | None = None,
    *,
    workspace: Path | None = None,
) -> ResolvedPackage | None:
    """Resolve ``@scope/name@version`` against layered catalogs.

    With ``version=None``, returns the highest-priority catalog's
    *newest* entry for the name.  Alternates carry every other
    catalog that also advertises this name (regardless of version) —
    the Compliance pane displays them for operator override.

    Returns ``None`` if no catalog advertises the name (with the
    requested version, if specified).
    """
    primary: tuple[Catalog, CatalogIndexEntry] | None = None
    alternates: list[Catalog] = []

    for catalog in _iter_layered(workspace):
        try:
            index = fetch_index(catalog)
        except Exception as exc:  # noqa: BLE001
            logger.warning("catalog %s: index fetch failed (%s)", catalog.id, exc)
            continue

        matches = [e for e in index if e.name == name]
        if version is not None:
            matches = [e for e in matches if e.version == version]
        if not matches:
            continue

        if primary is None:
            # Take the newest version this catalog offers
            chosen = sorted(matches, key=lambda e: e.version, reverse=True)[0]
            primary = (catalog, chosen)
        else:
            alternates.append(catalog)

    if primary is None:
        return None

    cat, entry = primary
    return ResolvedPackage(catalog=cat, entry=entry, alternates=alternates)


def resolve_constraint(
    name: str,
    constraint: str,
    *,
    workspace: Path | None = None,
) -> ResolvedPackage | None:
    """Resolve ``@scope/name`` against a semver *constraint* (Stage 1.5.3).

    Like :func:`resolve` but accepts range constraints (``^1.2``,
    ``~1.2.3``, ``>=1.2 <2.0``, etc.) rather than an exact version.
    Walks layered catalogs in resolution order; within the chosen
    catalog picks the *highest* version satisfying the constraint.
    Alternates carry every other catalog that also advertises this
    name (for the Compliance pane).

    Returns ``None`` if no catalog has a version satisfying the
    constraint.
    """
    # Lazy import so acc.pkg.catalog doesn't pull _semver at module
    # load time (catalog is loaded by code paths that don't otherwise
    # need install-time semver math).
    from acc.pkg._semver import version_satisfies  # noqa: PLC0415

    primary: tuple[Catalog, CatalogIndexEntry] | None = None
    alternates: list[Catalog] = []

    for catalog in _iter_layered(workspace):
        try:
            index = fetch_index(catalog)
        except Exception as exc:  # noqa: BLE001
            logger.warning("catalog %s: index fetch failed (%s)", catalog.id, exc)
            continue

        matches = [
            e for e in index
            if e.name == name and version_satisfies(e.version, constraint)
        ]
        if not matches:
            continue

        if primary is None:
            chosen = sorted(matches, key=lambda e: e.version, reverse=True)[0]
            primary = (catalog, chosen)
        else:
            alternates.append(catalog)

    if primary is None:
        return None

    cat, entry = primary
    return ResolvedPackage(catalog=cat, entry=entry, alternates=alternates)


@dataclass(frozen=True)
class CatalogFetchError:
    """One catalog whose index could not be fetched (proposal 056 §4.5).

    Surfaces where the resolver used to ``continue`` silently: the Marketplace
    shows the row *"<id>: unreachable — its packages are hidden"* instead of
    a shorter list nobody can tell apart from a complete one.
    """

    id: str
    url: str      # the https url, or the file path
    error: str


def list_available_with_errors(
    name: str | None = None,
    *,
    workspace: Path | None = None,
) -> tuple[list[tuple[Catalog, CatalogIndexEntry]], list[CatalogFetchError]]:
    """:func:`list_available`, plus every catalog that could not be fetched.

    Uses :func:`fetch_index_strict` so an unreachable https catalog is an
    error row rather than an empty index.
    """
    out: list[tuple[Catalog, CatalogIndexEntry]] = []
    errors: list[CatalogFetchError] = []
    for catalog in _iter_layered(workspace):
        try:
            index = fetch_index_strict(catalog)
        except Exception as exc:  # noqa: BLE001
            logger.warning("catalog %s: index fetch failed (%s)", catalog.id, exc)
            errors.append(CatalogFetchError(
                id=catalog.id, url=catalog.url or catalog.path, error=str(exc),
            ))
            continue
        for entry in index:
            if name is None or entry.name == name:
                out.append((catalog, entry))
    return out, errors


def list_available(
    name: str | None = None,
    *,
    workspace: Path | None = None,
) -> list[tuple[Catalog, CatalogIndexEntry]]:
    """List every advertised ``(catalog, entry)`` pair across layers.

    With ``name`` set, filter to that scoped name.  Useful for the
    Marketplace TUI pane (Stage 2) and ``acc-pkg list --available``.
    An unreachable catalog is logged and skipped; callers that must show
    the miss use :func:`list_available_with_errors`.
    """
    out, _errors = list_available_with_errors(name, workspace=workspace)
    return out


# ---------------------------------------------------------------------------
# Discovery — proposal 045 Slice 2 (the `/catalog list` UX + assistant query)
# ---------------------------------------------------------------------------


def list_catalogs(workspace: Path | None = None) -> list[Catalog]:
    """Every configured catalog, de-duplicated by id, in a stable order.

    The discovery list behind ``/catalog list`` + the assistant's
    catalog-query: one row per distinct catalog across the built-in / system /
    user / workspace layers, the narrower layer winning on an id clash
    (workspace > user > system > built-in), then ordered priority-desc, id-asc
    — a stable numbering the ``/catalog <num> --list-roles`` drill-in can index
    into.

    Never empty on a stock install: the built-in default (:func:`builtin_catalogs`)
    is always present unless an operator has overridden its id.

    Pure config read (no index fetch, no network) — cheap + always available.
    """
    out: list[Catalog] = []
    seen: set[str] = set()
    for catalog in _iter_layered(workspace):  # workspace-first → narrower wins
        if catalog.id in seen:
            continue
        seen.add(catalog.id)
        out.append(catalog)
    out.sort(key=lambda c: (-c.priority, c.id))
    return out


def catalog_entries(catalog: Catalog) -> list[CatalogIndexEntry]:
    """The packages one catalog advertises (best-effort: [] if unreachable).

    Thin wrapper over :func:`fetch_index` so the discovery UX +
    ``/catalog <num> --list-roles`` enumerate a single catalog's packs without
    walking every layer.  Roles are package-granular (a pack advertises one
    index entry, not its roles) — installing the pack is what enumerates its
    roles, so this is honest about the pack-level granularity.
    """
    try:
        return fetch_index(catalog)
    except Exception as exc:  # noqa: BLE001 — unreachable catalog → empty, not raise
        logger.warning("catalog %s: entry list failed (%s)", catalog.id, exc)
        return []


def add_user_catalog(
    *,
    id: str,
    url: str,
    signer_issuer: str,
    signer_subject: str,
    tier: str = "community",
    signer_key_path: str = "",
    priority: int = 100,
) -> Catalog:
    """Append an https catalog to the USER layer (``~/.acc/catalogs.yaml``).

    The ``/catalog add <url>`` UX writes here so an operator (or the assistant,
    on the operator's behalf) can point ACC at a remote catalog — e.g. the
    acc-ecosystem Pages catalog — at runtime, closing the "empty catalog" edge
    gap without a rebuild.

    Trust is unchanged: this adds a **source** only; every package still
    verifies against ``required_signer`` at install (the signing floor), so a
    signer identity is REQUIRED (no insecure default).  Default ``tier`` is
    ``community`` (deepest install-time policy — proposal 045 Q1).

    Refuses a duplicate id in the user layer; creates the file + parent dir if
    absent; only ever touches the user layer (never system/workspace).  Returns
    the added Catalog.  Raises ``ValueError`` on a dup id or invalid catalog
    (Pydantic — e.g. a non-http(s) url or a bad signer regex).
    """
    path = user_catalog_path()
    existing = _load_one(path)
    if any(c.id == id for c in existing):
        raise ValueError(f"catalog id {id!r} already exists in {path}")
    cat = Catalog(
        id=id, tier=tier, mode="https", url=url, priority=priority,
        required_signer=RequiredSigner(
            issuer=signer_issuer,
            subject_pattern=signer_subject,
            key_path=signer_key_path,
        ),
    )
    updated = CatalogFile(catalogs=[*existing, cat])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(updated.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    logger.info("add_user_catalog: added %s (%s) → %s", id, url, path)
    return cat


# Known one-word aliases for ``/catalog add <alias>`` — convenience only.  The
# signer is ALWAYS discovered from the resolved URL's descriptor (never from
# this table), so an alias is a shortcut to a URL, not a trust decision.
KNOWN_CATALOG_ALIASES: dict[str, str] = {
    "acc-ecosystem": "https://flg77.github.io/acc-ecosystem",
}


def resolve_catalog_alias(token: str) -> str:
    """Map a known one-word alias to its URL; pass a URL (or anything else)
    through unchanged."""
    t = (token or "").strip()
    return KNOWN_CATALOG_ALIASES.get(t.lower(), t)


class CatalogDescriptor(BaseModel):
    """A catalog's self-description at ``<url>/catalog.json`` (proposal 045 3a).

    Lets ``/catalog add <url>`` **discover the catalog's declared signer
    dynamically** — the operator confirms the add after seeing this, and that
    confirmation is the trust anchor.  ``extra="ignore"`` so a newer descriptor
    (with extra fields) still parses.
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., min_length=1)
    tier: Tier = "community"
    description: str = ""
    required_signer: RequiredSigner


def fetch_catalog_descriptor(url: str) -> CatalogDescriptor:
    """Fetch + parse ``<url>/catalog.json`` — the catalog's self-description.

    RAISES :class:`IndexFetchError` on any network / parse / validation failure
    so ``/catalog add`` surfaces exactly why discovery failed instead of falling
    back to an insecure default signer.
    """
    desc_url = url.rstrip("/") + "/catalog.json"
    try:
        with urllib.request.urlopen(desc_url, timeout=10) as response:
            raw = response.read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001 — any network/URL error → uniform error
        raise IndexFetchError(f"could not fetch {desc_url}: {exc}") from exc
    try:
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise IndexFetchError(f"malformed catalog.json at {desc_url}: {exc}") from exc
    try:
        return CatalogDescriptor.model_validate(data)
    except Exception as exc:  # noqa: BLE001 — pydantic ValidationError → IndexFetchError
        raise IndexFetchError(f"invalid catalog.json at {desc_url}: {exc}") from exc


def add_catalog_from_url(token: str, *, priority: int = 100) -> Catalog:
    """High-level ``/catalog add``: resolve an alias→URL, **discover** the
    catalog's declared signer from ``<url>/catalog.json``, then add it to the
    user layer with that signer.

    Raises :class:`IndexFetchError` (discovery failed) or ``ValueError``
    (duplicate id / invalid catalog).  The caller shows the operator the
    discovered id / tier / signer (transparency) + the outcome.
    """
    url = resolve_catalog_alias(token)
    desc = fetch_catalog_descriptor(url)
    return add_user_catalog(
        id=desc.id,
        url=url,
        tier=desc.tier,
        signer_issuer=desc.required_signer.issuer,
        signer_subject=desc.required_signer.subject_pattern,
        signer_key_path=desc.required_signer.key_path,
        priority=priority,
    )
