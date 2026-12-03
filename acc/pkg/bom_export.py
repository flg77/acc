"""Export an AgentBOM as a CycloneDX SBOM (proposal 066 step 9).

Trusted Profile Analyzer (TPA) ingests CycloneDX and labels a document that
carries a ``machine-learning-model`` component as an ``aibom``.  This module
maps an AgentBOM onto CycloneDX JSON so an agentset can sit next to the
container SBOMs in TPA:

=====================  ==========================================================
AgentBOM               CycloneDX
=====================  ==========================================================
the agentset           ``metadata.component`` (``application``)
``spec.packages``      ``library`` components, purl ``pkg:generic/<scope>/<name>``
``spec.governance``    the same, with ``acc:role = governance``
``spec.roles``         ``application`` components, one per role
role ``model``         ``machine-learning-model`` components (from ``models.yaml``)
``spec.capabilities``  components with a SHA-256 hash, depending on their package
=====================  ==========================================================

CycloneDX 1.5 is the default because it is the lowest version TPA documents;
``spec_version="1.6"`` changes only ``specVersion`` and ``$schema``.  The output
is deterministic for a given BOM and timestamp: the serial number is derived
from the BOM's sha256, so re-exporting an unchanged BOM yields the same serial.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from acc.pkg.agent_bom import BUILTIN_SOURCE, AgentBOM

SPEC_VERSIONS = ("1.5", "1.6")
DEFAULT_SPEC_VERSION = "1.5"

# A fixed namespace so the serial number is a pure function of the BOM bytes.
_SERIAL_NS = uuid.UUID("6f0d7a3e-3c1b-4c55-9a51-0a6b2f0e6600")


def _split_pin(pin: str) -> tuple[str, str, str]:
    """``@scope/name@1.2.3`` -> ``("scope", "name", "1.2.3")``."""
    body = pin[1:] if pin.startswith("@") else pin
    path, _, version = body.rpartition("@")
    scope, _, name = path.partition("/")
    return scope, name, version


def _purl(pin: str) -> str:
    scope, name, version = _split_pin(pin)
    return f"pkg:generic/{scope}/{name}@{version}?type=accpkg"


def _props(**kv: str) -> list[dict[str, str]]:
    return [{"name": f"acc:{k.replace('_', '.')}", "value": v} for k, v in kv.items() if v]


def _timestamp() -> str:
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    when = (datetime.fromtimestamp(int(epoch), tz=timezone.utc) if epoch.isdigit()
            else datetime.now(timezone.utc))
    return when.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _model_component(model_id: str, models: dict[str, Any]) -> dict[str, Any]:
    entry = models.get(model_id)
    comp: dict[str, Any] = {
        "type": "machine-learning-model",
        "bom-ref": f"model:{model_id}",
        "name": (getattr(entry, "model", "") or model_id) if entry else model_id,
    }
    if entry is not None:
        comp["properties"] = _props(
            model_id=model_id,
            backend=entry.backend,
            provider=getattr(entry, "provider", ""),
            base_url=entry.base_url,
        )
    else:
        # Named by the BOM but not in this host's models.yaml: say so rather
        # than invent a supplier or version.
        comp["properties"] = _props(model_id=model_id, model_resolved="false")
    return comp


def export_cyclonedx(
    bom: AgentBOM,
    *,
    bom_bytes: bytes,
    spec_version: str = DEFAULT_SPEC_VERSION,
    models: dict[str, Any] | None = None,
    tool_version: str = "",
) -> dict[str, Any]:
    """Return the CycloneDX JSON document for ``bom``.

    ``bom_bytes`` is the BOM file as signed; its sha256 becomes the serial
    number seed and an ``acc:agentbom.sha256`` property, which ties the SBOM
    back to the signed AgentBOM.  ``models`` maps ``model_id`` to a
    ``models.yaml`` entry (see :func:`acc.models.load_models`).
    """
    if spec_version not in SPEC_VERSIONS:
        raise ValueError(f"unsupported CycloneDX version {spec_version!r}; use one of {SPEC_VERSIONS}")
    models = models or {}
    spec = bom.spec
    bom_sha = hashlib.sha256(bom_bytes).hexdigest()
    root_ref = f"agentbom:{bom.name}"

    components: list[dict[str, Any]] = []
    deps: dict[str, list[str]] = {root_ref: []}

    def add(comp: dict[str, Any], parent: str = root_ref) -> None:
        if any(c["bom-ref"] == comp["bom-ref"] for c in components):
            return
        components.append(comp)
        deps.setdefault(parent, []).append(comp["bom-ref"])

    for kind, pins in (("package", spec.packages), ("governance", spec.governance)):
        for pin in pins:
            scope, name, version = _split_pin(pin)
            add({
                "type": "library",
                "bom-ref": f"pkg:{pin}",
                "group": f"@{scope}",
                "name": name,
                "version": version,
                "purl": _purl(pin),
                "properties": _props(role=kind),
            })

    for role in spec.roles:
        ref = f"role:{role.name}"
        add({
            "type": "application",
            "bom-ref": ref,
            "name": role.name,
            "properties": _props(kind="role", model=role.model or "(corpus default)"),
        })
        if role.model:
            model = _model_component(role.model, models)
            add(model, parent=root_ref)
            deps.setdefault(ref, []).append(model["bom-ref"])

    for cap in spec.capabilities:
        ref = f"capability:{cap.kind}:{cap.name}"
        parent = root_ref if cap.source == BUILTIN_SOURCE else f"pkg:{cap.source}"
        add({
            "type": "application" if cap.kind == "mcp" else "library",
            "bom-ref": ref,
            "name": cap.name,
            "hashes": [{"alg": "SHA-256", "content": cap.sha256}],
            "properties": _props(kind=cap.kind, source=cap.source),
        }, parent=parent)

    signer = spec.required_signer
    doc: dict[str, Any] = {
        "$schema": f"http://cyclonedx.org/schema/bom-{spec_version}.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": spec_version,
        "serialNumber": f"urn:uuid:{uuid.uuid5(_SERIAL_NS, bom_sha)}",
        "version": 1,
        "metadata": {
            "timestamp": _timestamp(),
            "tools": {"components": [
                {"type": "application", "name": "acc-pkg", "version": tool_version or "unknown"},
            ]},
            "component": {
                "type": "application",
                "bom-ref": root_ref,
                "name": bom.name,
                **({"description": spec.intent} if spec.intent else {}),
                "properties": _props(
                    kind="AgentBOM",
                    apiVersion=bom.apiVersion,
                    agentbom_sha256=bom_sha,
                    targets=",".join(spec.targets),
                    residency=spec.residency,
                    policy=spec.policy,
                    signer_issuer=signer.issuer,
                    signer_subject_pattern=signer.subject_pattern,
                ),
            },
        },
        "components": components,
        "dependencies": [{"ref": ref, "dependsOn": on} for ref, on in deps.items()],
    }
    return doc


def export_file(
    bom_path: Path,
    *,
    spec_version: str = DEFAULT_SPEC_VERSION,
    models_path: Path | None = None,
    tool_version: str = "",
) -> dict[str, Any]:
    """Load ``bom_path`` (and ``models.yaml`` when present) and export it."""
    from acc.models import load_models  # noqa: PLC0415
    from acc.pkg.agent_bom import load_agent_bom  # noqa: PLC0415

    bom = load_agent_bom(bom_path)
    models = {m.model_id: m for m in load_models(models_path)}
    return export_cyclonedx(
        bom,
        bom_bytes=Path(bom_path).read_bytes(),
        spec_version=spec_version,
        models=models,
        tool_version=tool_version,
    )
