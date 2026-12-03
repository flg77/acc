"""Enterprise Contract policy — Stage 1.2 declarative checker.

Per brainstorm Q4 + the Stage 1 proposal's open decision Q1, the
canonical EC policy language is **Rego** (matching the Red Hat
Trusted Application Pipeline + the Enterprise Contract project's
own choice).  Stage 1.2 ships a **declarative YAML** form of the
same checks so the runtime doesn't have to depend on an OPA binary
at install time; the YAML policy is fully sufficient for the
attestation-presence set the brainstorm calls out (build provenance,
eval pass, Cat-A/B/C smoke).

A Stage 2 follow-up adds a Rego backend that shells out to ``opa
eval``; this module's :class:`EnterpriseContractPolicy` becomes a
narrow front-end that delegates to whichever backend the operator
points ``--ec-policy`` at (``.yaml`` ⇒ this checker, ``.rego`` ⇒
the OPA shell-out).

Policy schema (``policy/enterprise-contract.yaml``)
---------------------------------------------------

::

    schema_version: 1
    required_attestations:
      - kind: build_provenance
        # Optional: pin to a specific predicateType / format string
        predicate_type: "https://slsa.dev/provenance/v0.2"
      - kind: eval_pass
        # Stage 1.1's evals JSONL — checker requires presence + at
        # least one ``pass`` verdict per declared model
      - kind: cat_abc_smoke
    allow_empty_attestation_bundle: false   # Default; flip in dev
    minimum_signers: 1                      # Future: dual-signer

Attestation bundle (what the catalog serves alongside the .accpkg)
------------------------------------------------------------------

::

    [
      {"kind": "build_provenance", "sha256": "<64-hex>",
       "predicate_type": "https://slsa.dev/provenance/v0.2",
       "data": {...arbitrary attestation body...}},
      {"kind": "eval_pass", "sha256": "<64-hex>",
       "data": {"jsonl_sha256": "...", "verdicts": {"claude-sonnet": "pass", ...}}},
      ...
    ]

Stage 1.3 (publish) populates this bundle from Tekton Chains + the
Stage 1.1 evals runner.  Stage 1.2 just verifies presence + per-kind
requirements.

Signed attestations (proposal 066 step 2)
-----------------------------------------

The YAML rows above are claims anyone can write.  A **signed** attestation is
an in-toto statement in a cosign bundle (``acc-pkg attest``); ``verify``
checks its signature against the signer for its kind and its subject digest
against the package, then hands it here with ``verified=True``.  A policy
with ``require_signed_attestations: true`` (the production policy) counts
only those; unsigned rows become violations.  Whatever the policy, an
attestation whose subject is another artifact never satisfies a rule.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from acc import api_group
from acc.pkg.catalog import RequiredSigner

logger = logging.getLogger("acc.pkg.ec_policy")

# Default policy ships installed at ``/etc/acc/policy/enterprise-contract.yaml``
# (operator may override via ``--ec-policy`` CLI flag).  The constant
# lives here so the CLI + verify share the same fallback.
DEFAULT_POLICY_PATH = Path("/etc/acc/policy/enterprise-contract.yaml")

# Predicate types for ACC's own attestation kinds.  One namespace, derived from
# the API group, so a de-branding (proposal 066 §8 Q4) changes one constant.
_PREDICATE_BASE = f"https://{api_group.GROUP}/attestation"
DEFAULT_PREDICATE_TYPES: dict[str, str] = {
    "build_provenance": "https://slsa.dev/provenance/v1",
    "eval_pass": f"{_PREDICATE_BASE}/eval-pass/v1",
    "cat_abc_smoke": f"{_PREDICATE_BASE}/cat-abc-smoke/v1",
}


# ---------------------------------------------------------------------------
# Policy schema
# ---------------------------------------------------------------------------


class RequiredAttestation(BaseModel):
    """One required-attestation row in the policy."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., min_length=1)
    predicate_type: str = Field(
        "",
        description="If set, the attestation's predicate_type must match.",
    )
    require_verdict_pass: bool = Field(
        False,
        description=(
            "For ``eval_pass`` rows: every model in the verdicts dict "
            "must report ``pass`` (any other value fails)."
        ),
    )
    signer: RequiredSigner | None = Field(
        None,
        description=(
            "Who must have signed this kind of attestation.  Unset = the "
            "package's own signer.  Lets the eval attestor differ from the "
            "publisher."
        ),
    )

    def expected_predicate_type(self) -> str:
        """The policy's predicate type, else ACC's default for the kind."""
        return self.predicate_type or DEFAULT_PREDICATE_TYPES.get(self.kind, "")


class EnterpriseContractPolicy(BaseModel):
    """Top-level EC policy model."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(1, ge=1)
    required_attestations: list[RequiredAttestation] = Field(default_factory=list)
    allow_empty_attestation_bundle: bool = False
    require_signed_attestations: bool = Field(
        False,
        description=(
            "Count only attestations whose signature and subject verified "
            "(signed in-toto bundles).  True in the production policy."
        ),
    )
    minimum_signers: int = Field(1, ge=1, le=8)

    @field_validator("required_attestations")
    @classmethod
    def _no_duplicate_kinds(cls, v: list[RequiredAttestation]) -> list[RequiredAttestation]:
        seen: set[str] = set()
        for entry in v:
            if entry.kind in seen:
                raise ValueError(f"required_attestations contains duplicate kind {entry.kind!r}")
            seen.add(entry.kind)
        return v

    def kind_for_predicate_type(self, predicate_type: str) -> str:
        """Map a signed statement's predicate type to a policy kind.

        A policy row wins over ACC's defaults; an unknown type keeps its
        predicate type as its kind (it then satisfies no rule).
        """
        for row in self.required_attestations:
            if row.expected_predicate_type() == predicate_type:
                return row.kind
        for kind, pt in DEFAULT_PREDICATE_TYPES.items():
            if pt == predicate_type:
                return kind
        return predicate_type

    def row_for_kind(self, kind: str) -> RequiredAttestation | None:
        return next((r for r in self.required_attestations if r.kind == kind), None)


# ---------------------------------------------------------------------------
# Attestation envelope (what publishers + verify pass around)
# ---------------------------------------------------------------------------


class Attestation(BaseModel):
    """One in-toto-shaped attestation row."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., min_length=1)
    sha256: str = Field(..., min_length=64, max_length=64)
    predicate_type: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    verified: bool = Field(
        False,
        description=(
            "Set only by acc-pkg after cosign verified the signature and the "
            "subject.  A bundle file may not set it."
        ),
    )
    signer_identity: str = ""


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def load_policy(path: Path | None = None) -> EnterpriseContractPolicy:
    """Load a YAML policy file (defaults to :data:`DEFAULT_POLICY_PATH`).

    A missing policy file is treated as the **empty policy** — no
    required attestations, signing floor only.  This makes the
    transition gentle: Stage 1.2 ships without forcing every existing
    package to grow an attestation bundle overnight; operators that
    want stricter enforcement drop the bundled
    ``policy/enterprise-contract.yaml`` into place.
    """
    target = path or DEFAULT_POLICY_PATH
    if not target.is_file():
        logger.debug(
            "ec_policy: no policy at %s — using empty policy", target,
        )
        return EnterpriseContractPolicy()
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"malformed YAML in {target}: {exc}") from exc
    return EnterpriseContractPolicy.model_validate(raw)


def load_attestations(path: Path | None) -> list[Attestation]:
    """Load an attestation bundle from a YAML or JSON file.

    The file is a top-level list of attestation rows.  Missing file
    returns an empty list; bundle-empty enforcement is done by the
    checker (so the operator can override via
    ``allow_empty_attestation_bundle: true``).
    """
    if path is None or not path.is_file():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(
            f"{path}: attestation bundle top-level must be a list"
        )
    rows: list[Attestation] = []
    for row in raw:
        if isinstance(row, dict) and ("verified" in row or "signer_identity" in row):
            raise ValueError(
                f"{path}: 'verified' and 'signer_identity' are set by acc-pkg "
                "after signature verification, not by an attestation file"
            )
        rows.append(Attestation.model_validate(row))
    return rows


# ---------------------------------------------------------------------------
# Checker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicyCheckResult:
    ok: bool
    violations: tuple[str, ...]
    matched_kinds: tuple[str, ...]   # which required attestations were present


def check_policy(
    policy: EnterpriseContractPolicy,
    attestations: Iterable[Attestation],
    *,
    subject_sha256: str | None = None,
    violations_in: Iterable[str] = (),
) -> PolicyCheckResult:
    """Run every policy rule against the attestation bundle.

    ``subject_sha256`` is the digest of the artifact being installed; an
    attestation about anything else never counts.  ``violations_in`` carries
    failures found before the policy ran (a signed attestation that did not
    verify), so the caller gets one list.

    Returns a :class:`PolicyCheckResult` with the full list of
    violations (so the caller can render them all rather than only
    surfacing the first failure).  Pure / deterministic.
    """
    bundle = list(attestations)
    violations: list[str] = list(violations_in)
    matched: list[str] = []

    if not bundle and not violations:
        if policy.allow_empty_attestation_bundle:
            # The dev policy's escape hatch: no evidence at all is accepted.
            # A bundle that IS present is still checked in full below.
            return PolicyCheckResult(ok=True, violations=(), matched_kinds=())
        if policy.required_attestations:
            violations.append("attestation bundle is empty")

    def _usable(a: Attestation, kind: str) -> bool:
        if subject_sha256 and a.sha256 != subject_sha256:
            violations.append(
                f"{kind}: attestation subject {a.sha256[:12]}... is not this "
                f"package ({subject_sha256[:12]}...)"
            )
            return False
        if policy.require_signed_attestations and not a.verified:
            violations.append(
                f"{kind}: attestation is not signed (the policy requires "
                "signed in-toto attestations)"
            )
            return False
        return True

    for required in policy.required_attestations:
        candidates = [a for a in bundle if a.kind == required.kind]
        if not candidates:
            violations.append(f"missing required attestation: {required.kind}")
            continue
        # Prefer a verified row; judge the best one.
        candidates.sort(key=lambda a: not a.verified)
        found = candidates[0]
        if not _usable(found, required.kind):
            continue
        if required.predicate_type and found.predicate_type != required.predicate_type:
            violations.append(
                f"{required.kind}: predicate_type mismatch "
                f"(expected {required.predicate_type!r}, got {found.predicate_type!r})"
            )
            continue
        if required.require_verdict_pass:
            verdicts = found.data.get("verdicts", {})
            if not isinstance(verdicts, dict) or not verdicts:
                violations.append(
                    f"{required.kind}: no verdicts recorded in attestation data"
                )
                continue
            bad = [m for m, v in verdicts.items() if v != "pass"]
            if bad:
                violations.append(
                    f"{required.kind}: non-pass verdicts on models: {sorted(bad)}"
                )
                continue
        matched.append(required.kind)

    return PolicyCheckResult(
        ok=not violations,
        violations=tuple(violations),
        matched_kinds=tuple(matched),
    )


__all__ = [
    "DEFAULT_POLICY_PATH",
    "DEFAULT_PREDICATE_TYPES",
    "Attestation",
    "EnterpriseContractPolicy",
    "PolicyCheckResult",
    "RequiredAttestation",
    "check_policy",
    "load_attestations",
    "load_policy",
]
