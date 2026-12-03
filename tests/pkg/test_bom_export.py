"""CycloneDX export of an AgentBOM (proposal 066 step 9)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from acc.models import ModelEntry
from acc.pkg.agent_bom import AgentBOM
from acc.pkg.bom_export import export_cyclonedx
from acc.pkg.cli import main

SHA = "a" * 64


def _bom(**spec_over) -> AgentBOM:
    spec = {
        "schema_version": 2,
        "intent": "a finance research desk",
        "roles": [{"name": "analyst", "model": "llama"}, {"name": "writer", "model": ""}],
        "packages": ["@acc/finance-roles@0.1.2"],
        "governance": ["@acc/eu-ai-act@1.0.0"],
        "targets": ["rhoai", "edge"],
        "residency": "on-prem",
        "required_signer": {"issuer": "https://issuer", "subject_pattern": "acc/.*"},
        "capabilities": [
            {"name": "filings", "kind": "skill", "source": "@acc/finance-roles@0.1.2", "sha256": SHA},
            {"name": "shell", "kind": "mcp", "source": "builtin", "sha256": "b" * 64},
        ],
    }
    spec.update(spec_over)
    return AgentBOM.model_validate({"metadata": {"name": "desk"}, "spec": spec})


MODELS = {"llama": ModelEntry(model_id="llama", backend="vllm", model="llama-3.3-70b",
                              base_url="https://vllm.local/v1")}


def _by_ref(doc: dict) -> dict[str, dict]:
    return {c["bom-ref"]: c for c in doc["components"]}


def test_shape_and_aibom_marker() -> None:
    doc = export_cyclonedx(_bom(), bom_bytes=b"x", models=MODELS)
    assert doc["bomFormat"] == "CycloneDX" and doc["specVersion"] == "1.5"
    assert doc["serialNumber"].startswith("urn:uuid:")
    comps = _by_ref(doc)
    # TPA labels an SBOM `aibom` when it carries a machine-learning-model.
    model = comps["model:llama"]
    assert model["type"] == "machine-learning-model" and model["name"] == "llama-3.3-70b"
    assert comps["pkg:@acc/finance-roles@0.1.2"]["purl"] == "pkg:generic/acc/finance-roles@0.1.2?type=accpkg"
    gov = comps["pkg:@acc/eu-ai-act@1.0.0"]
    assert {"name": "acc:role", "value": "governance"} in gov["properties"]
    assert comps["capability:skill:filings"]["hashes"] == [{"alg": "SHA-256", "content": SHA}]
    assert comps["capability:mcp:shell"]["type"] == "application"


def test_dependencies_link_roles_models_and_capabilities() -> None:
    deps = {d["ref"]: d["dependsOn"] for d in
            export_cyclonedx(_bom(), bom_bytes=b"x", models=MODELS)["dependencies"]}
    assert "model:llama" in deps["role:analyst"]
    assert "capability:skill:filings" in deps["pkg:@acc/finance-roles@0.1.2"]
    assert "capability:mcp:shell" in deps["agentbom:desk"]
    every_ref = {c["bom-ref"] for c in export_cyclonedx(_bom(), bom_bytes=b"x")["components"]}
    for on in deps.values():
        assert set(on) <= every_ref


def test_role_on_corpus_default_has_no_model_component() -> None:
    doc = export_cyclonedx(_bom(roles=[{"name": "writer", "model": ""}]), bom_bytes=b"x")
    assert not [c for c in doc["components"] if c["type"] == "machine-learning-model"]
    role = _by_ref(doc)["role:writer"]
    assert {"name": "acc:model", "value": "(corpus default)"} in role["properties"]


def test_unknown_model_is_marked_unresolved() -> None:
    doc = export_cyclonedx(_bom(), bom_bytes=b"x", models={})
    model = _by_ref(doc)["model:llama"]
    assert model["name"] == "llama"
    assert {"name": "acc:model.resolved", "value": "false"} in model["properties"]


def test_serial_is_stable_and_tracks_the_bom_bytes(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    a = export_cyclonedx(_bom(), bom_bytes=b"one")
    assert a == export_cyclonedx(_bom(), bom_bytes=b"one")
    assert a["metadata"]["timestamp"] == "2023-11-14T22:13:20Z"
    assert a["serialNumber"] != export_cyclonedx(_bom(), bom_bytes=b"two")["serialNumber"]


def test_spec_version_16_and_rejects_others() -> None:
    doc = export_cyclonedx(_bom(), bom_bytes=b"x", spec_version="1.6")
    assert doc["specVersion"] == "1.6" and doc["$schema"].endswith("bom-1.6.schema.json")
    with pytest.raises(ValueError):
        export_cyclonedx(_bom(), bom_bytes=b"x", spec_version="1.4")


def test_cli_export_writes_file_and_warns_unsigned(tmp_path: Path, capsys) -> None:
    src = tmp_path / "bom.yaml"
    src.write_text(yaml.safe_dump(_bom().model_dump(mode="json")), encoding="utf-8")
    models = tmp_path / "models.yaml"
    models.write_text(yaml.safe_dump({"models": [MODELS["llama"].model_dump()]}), encoding="utf-8")
    out = tmp_path / "bom.cdx.json"
    rc = main(["bom", "export", str(src), "--models", str(models), "-o", str(out)])
    assert rc == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert _by_ref(doc)["model:llama"]["type"] == "machine-learning-model"
    assert "not signed" in capsys.readouterr().err
