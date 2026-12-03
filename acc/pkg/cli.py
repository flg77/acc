"""``acc-pkg`` CLI — Stage 0 slice 8.

Glues the manifest / build / install / verify / catalog modules
together behind an automation-friendly argparse interface.

Contract (per brainstorm Q3 + ``20260603-acc-pkg-pilot`` proposal)
--------

* ``--quiet`` suppresses all non-error stdout.
* ``--json`` emits machine-readable output for ``install``,
  ``verify``, ``inspect``, ``list``.
* Idempotent re-install: same ``(name, version)`` whose content hash
  matches → exit 0, no-op, ``was_already_installed=true``.
* No interactive prompts.
* Deterministic exit codes:

  ===  ============================================
  0    ok
  1    user / arg error (missing file, bad CLI args)
  2    manifest schema failure / Pydantic validation
  3    dependency resolution failure
  4    content-hash / sha256 mismatch
  5    signature missing or rejected
  ===  ============================================

Subcommands
-----------

* ``acc-pkg build <src> -o <out>``
* ``acc-pkg install <pkg.accpkg> [--signature <sig>]
        [--allow-unsigned] [--catalog <catalogs.yaml>]``
* ``acc-pkg verify <pkg.accpkg> --signature <sig>
        (--key <pub> | --issuer <oidc> --subject <regex>)``
* ``acc-pkg inspect <pkg.accpkg>``
* ``acc-pkg list [--available [--name <@scope/name>]]``
* ``acc-pkg bom resolve <bom.yaml>`` / ``acc-pkg bom verify <bom.yaml> --running``
  (061: pin and check every skill and MCP of an AgentBOM)
* ``acc-pkg bom sign <bom.yaml>`` (066: sign the BOM; ``bom verify`` checks it)
* ``acc-pkg attest <pkg> --predicate <json> --type <kind|uri>``
  (066: a signed in-toto attestation about the package, for
  ``install --attestation-bundle``)
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import logging
import sys
import tarfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from acc.capability_validator import PackageValidationError
from acc.pkg.build import MANIFEST_NAME, build as build_pkg
from acc.pkg.catalog import RequiredSigner, list_available, resolve
from acc.pkg.install import (
    AlreadyInstalled,
    ContentHashMismatch,
    InstallError,
    MissingDependency,
    UnsafePath,
    install as install_pkg,
)
from acc.pkg.manifest import AccPkgManifest
from acc.pkg.registry import Registry
from acc.pkg.verify import (
    CosignNotInstalled,
    EnterpriseContractRejected,
    SignatureMissing,
    SignatureRejected,
    VerifyError,
    verify as verify_pkg,
)

logger = logging.getLogger("acc.pkg.cli")

# ---------------------------------------------------------------------------
# Exit codes — single source of truth, exported for tests
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_USER_ERROR = 1
EXIT_SCHEMA = 2
EXIT_DEPS = 3
EXIT_HASH_MISMATCH = 4
EXIT_SIGNATURE = 5
EXIT_EC_FAILURE = 6   # Stage 1.2 — Enterprise Contract policy violation


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


class _Output:
    """Centralises ``--quiet`` / ``--json`` handling."""

    def __init__(self, quiet: bool, as_json: bool, stream=None) -> None:
        # Resolve sys.stdout at call time, NOT in the default arg
        # (which would bind to the import-time stdout and miss
        # pytest's capsys patching).
        self.quiet = quiet
        self.as_json = as_json
        self.stream = stream if stream is not None else sys.stdout

    def info(self, text: str) -> None:
        if self.quiet:
            return
        print(text, file=self.stream)

    def emit(self, payload: dict | list) -> None:
        """Always emit (even under --quiet) if --json is set, suppressed
        otherwise.
        """
        if self.as_json:
            json.dump(payload, self.stream, indent=2, sort_keys=True, default=str)
            self.stream.write("\n")
        elif not self.quiet:
            # Human-readable rendering for non-JSON, non-quiet mode.
            self._render_human(payload)

    def _render_human(self, payload: Any) -> None:
        if isinstance(payload, list):
            for row in payload:
                self._render_human(row)
            return
        if isinstance(payload, dict):
            for k, v in payload.items():
                print(f"  {k}: {v}", file=self.stream)
            return
        print(str(payload), file=self.stream)


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def _cmd_build(args: argparse.Namespace, out: _Output) -> int:
    src = Path(args.source).resolve()
    if not src.is_dir():
        print(f"error: source not a directory: {src}", file=sys.stderr)
        return EXIT_USER_ERROR
    output = Path(args.output).resolve()
    try:
        result = build_pkg(src, output, validate=not args.no_validate)
    except PackageValidationError as exc:
        # Proposal 033 WS-A — "verify before packaging".  A malformed
        # capability manifest / inconsistent role config blocks the build
        # so it never ships to a user; --no-validate is the escape hatch.
        print("error: package failed capability validation:", file=sys.stderr)
        for finding in exc.findings:
            print(f"  {finding}", file=sys.stderr)
        return EXIT_SCHEMA
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except ValidationError as exc:
        print(f"error: manifest invalid:\n{exc}", file=sys.stderr)
        return EXIT_SCHEMA
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR

    out.emit({
        "ok": True,
        "name": result.manifest.name,
        "version": result.manifest.version,
        "content_sha256": result.content_sha256,
        "tarball_sha256": result.tarball_sha256,
        "output": str(result.output_path),
    })
    return EXIT_OK


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


def _ec_engine(args: argparse.Namespace) -> str:
    """``--ec-engine`` else ``ACC_EC_ENGINE`` else yaml (066 step 8)."""
    from acc.pkg.conforma import engine_from_env  # noqa: PLC0415
    return engine_from_env(getattr(args, "ec_engine", None))


def _cmd_install(args: argparse.Namespace, out: _Output) -> int:
    pkg = Path(args.package).resolve()
    if not pkg.is_file():
        print(f"error: package not found: {pkg}", file=sys.stderr)
        return EXIT_USER_ERROR

    # Signature handling — Stage 0 enforces the signing floor unless
    # operator explicitly waives it.  The CLI is the only seam that
    # exposes the override; programmatic ``install()`` doesn't have one.
    sig_path = Path(args.signature) if args.signature else _infer_sig(pkg)
    bundle_path = Path(args.bundle) if args.bundle else _infer_bundle(pkg)
    if not args.allow_unsigned:
        have_sig = sig_path is not None and sig_path.is_file()
        have_bundle = bundle_path is not None and bundle_path.is_file()
        # The floor is satisfied by EITHER a detached .sig OR a sigstore
        # bundle — keyless verification uses the bundle, and a publisher may
        # ship the bundle alone.  verify_pkg picks --bundle over --signature.
        if not have_sig and not have_bundle:
            print(
                f"error: no signature found (looked at {sig_path} and "
                f"{bundle_path}); supply --signature/--bundle or pass "
                "--allow-unsigned (audit-logged)",
                file=sys.stderr,
            )
            return EXIT_SIGNATURE
        # Verify before install.  Requires a RequiredSigner — Stage 0
        # CLI accepts inline key/issuer/subject flags (no catalog
        # resolution; that's Stage 1).
        if not (args.key or (args.issuer and args.subject)):
            print(
                "error: signature verification requires --key OR "
                "(--issuer + --subject); or pass --allow-unsigned",
                file=sys.stderr,
            )
            return EXIT_USER_ERROR
        signer = RequiredSigner(
            issuer=args.issuer or "pilot-keypair",
            subject_pattern=args.subject or ".*",
            key_path=args.key or "",
        )
        attestations_path = Path(args.attestations) if args.attestations else None
        ec_policy_path = Path(args.ec_policy) if args.ec_policy else None
        try:
            verify_pkg(
                pkg, sig_path, signer,
                bundle_path=bundle_path if have_bundle else None,
                attestations_path=attestations_path,
                attestation_bundles=[Path(b) for b in args.attestation_bundle],
                ec_policy_path=ec_policy_path,
                ec_engine=_ec_engine(args),
            )
        except SignatureMissing as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_SIGNATURE
        except SignatureRejected as exc:
            print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
            return EXIT_SIGNATURE
        except EnterpriseContractRejected as exc:
            print(f"error: {exc}", file=sys.stderr)
            for v in exc.violations:
                print(f"  - {v}", file=sys.stderr)
            return EXIT_EC_FAILURE
        except (CosignNotInstalled, VerifyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_SIGNATURE
    else:
        # Operator-explicit + audit-logged.  Logged at WARN so it shows
        # up even in default verbosity.
        logger.warning(
            "AUDIT: --allow-unsigned bypass for %s by operator", pkg
        )

    # Install
    try:
        result = install_pkg(pkg)
    except ContentHashMismatch as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_HASH_MISMATCH
    except MissingDependency as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_DEPS
    except UnsafePath as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except AlreadyInstalled as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except ValidationError as exc:
        print(f"error: manifest invalid:\n{exc}", file=sys.stderr)
        return EXIT_SCHEMA
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR

    out.emit({
        "ok": True,
        "name": result.entry.name,
        "version": result.entry.version,
        "install_path": str(result.install_path),
        "content_sha256": result.entry.content_sha256,
        "was_already_installed": result.was_already_installed,
    })
    return EXIT_OK


def _infer_sig(pkg: Path) -> Path | None:
    """Default signature lookup: ``<pkg>.sig`` next to the package."""
    sig = pkg.parent / (pkg.name + ".sig")
    return sig


def _infer_bundle(pkg: Path) -> Path:
    """Default sigstore-bundle lookup: ``<pkg>.bundle`` next to the package.

    Keyless verification needs the bundle (signature + cert + Rekor entry);
    a detached ``.sig`` alone makes cosign refuse.  Catalogs publish the
    bundle next to the ``.sig``, so the CLI discovers it here the same way
    ``_infer_sig`` discovers the detached signature.
    """
    return pkg.parent / (pkg.name + ".bundle")


# ---------------------------------------------------------------------------
# verify (standalone)
# ---------------------------------------------------------------------------


def _cmd_verify(args: argparse.Namespace, out: _Output) -> int:
    pkg = Path(args.package).resolve()
    sig = Path(args.signature).resolve() if args.signature else _infer_sig(pkg)
    bundle = Path(args.bundle).resolve() if args.bundle else _infer_bundle(pkg)
    have_bundle = bundle is not None and bundle.is_file()
    if not (args.key or (args.issuer and args.subject)):
        print(
            "error: --key OR (--issuer + --subject) required",
            file=sys.stderr,
        )
        return EXIT_USER_ERROR
    signer = RequiredSigner(
        issuer=args.issuer or "pilot-keypair",
        subject_pattern=args.subject or ".*",
        key_path=args.key or "",
    )
    attestations_path = Path(args.attestations) if args.attestations else None
    ec_policy_path = Path(args.ec_policy) if args.ec_policy else None
    try:
        result = verify_pkg(
            pkg, sig, signer,
            bundle_path=bundle if have_bundle else None,
            attestations_path=attestations_path,
            attestation_bundles=[Path(b) for b in args.attestation_bundle],
            ec_policy_path=ec_policy_path,
            ec_engine=_ec_engine(args),
        )
    except SignatureMissing as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SIGNATURE
    except SignatureRejected as exc:
        print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
        return EXIT_SIGNATURE
    except EnterpriseContractRejected as exc:
        print(f"error: {exc}", file=sys.stderr)
        for v in exc.violations:
            print(f"  - {v}", file=sys.stderr)
        return EXIT_EC_FAILURE
    except (CosignNotInstalled, VerifyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SIGNATURE

    out.emit({
        "ok": True,
        "mode": result.mode,
        "signer_identity": result.signer_identity,
    })
    return EXIT_OK


# ---------------------------------------------------------------------------
# inspect
# ---------------------------------------------------------------------------


def _read_manifest_from_pkg(pkg_path: Path) -> AccPkgManifest:
    with gzip.open(pkg_path, "rb") as gz, tarfile.open(fileobj=gz, mode="r|") as tar:
        first = next(iter(tar))
        if first.name != MANIFEST_NAME:
            raise InstallError(
                f"package missing manifest as first entry; got {first.name!r}"
            )
        data = tar.extractfile(first).read()
    return AccPkgManifest.model_validate(yaml.safe_load(data) or {})


def _cmd_inspect(args: argparse.Namespace, out: _Output) -> int:
    pkg = Path(args.package).resolve()
    if not pkg.is_file():
        print(f"error: package not found: {pkg}", file=sys.stderr)
        return EXIT_USER_ERROR
    try:
        manifest = _read_manifest_from_pkg(pkg)
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except ValidationError as exc:
        print(f"error: manifest invalid:\n{exc}", file=sys.stderr)
        return EXIT_SCHEMA

    out.emit(manifest.model_dump(mode="json"))
    return EXIT_OK


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def _cmd_list(args: argparse.Namespace, out: _Output) -> int:
    if args.available:
        ws = Path(args.workspace).resolve() if args.workspace else None
        try:
            available = list_available(name=args.name, workspace=ws)
        except Exception as exc:  # noqa: BLE001
            print(f"error: catalog read failed: {exc}", file=sys.stderr)
            return EXIT_USER_ERROR
        rows = [
            {
                "catalog": cat.id,
                "tier": cat.tier,
                "name": entry.name,
                "version": entry.version,
                "source": entry.tarball_url or entry.tarball_path,
            }
            for cat, entry in available
        ]
        out.emit(rows)
        return EXIT_OK

    # Local registry
    reg = Registry()
    rows = [
        {
            "name": e.name,
            "version": e.version,
            "install_path": e.install_path,
            "installed_at": e.installed_at,
        }
        for e in reg.list()
    ]
    out.emit(rows)
    return EXIT_OK


# ---------------------------------------------------------------------------
# Argparse wiring
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RPM-like query verbs (capability index over installed packages)
# ---------------------------------------------------------------------------


def _cmd_owner(args: argparse.Namespace, out: _Output) -> int:
    """``-qf`` — which installed package provides a role/skill/mcp."""
    from acc.pkg.capability_index import find_owners  # noqa: PLC0415

    owners = find_owners(args.name, kind=args.kind)
    if not owners:
        print(
            f"error: no installed package provides "
            f"{args.kind or 'capability'} {args.name!r}",
            file=sys.stderr,
        )
        return EXIT_USER_ERROR
    out.emit([
        {"name": args.name, "kind": k[:-1], "package": e.name,
         "version": e.version, "install_path": e.install_path}
        for e, k in owners
    ])
    return EXIT_OK


def _cmd_contents(args: argparse.Namespace, out: _Output) -> int:
    """``-ql`` — list roles/skills/mcps an installed package provides."""
    from acc.pkg.capability_index import find_package, package_provides  # noqa: PLC0415

    entry = find_package(args.package)
    if entry is None:
        print(f"error: not installed: {args.package}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({"package": entry.name, "version": entry.version,
              **package_provides(entry)})
    return EXIT_OK


def _cmd_info(args: argparse.Namespace, out: _Output) -> int:
    """``-qi`` — package detail (``@scope/name``) or capability ownership."""
    from acc.pkg.capability_index import (  # noqa: PLC0415
        find_owners, find_package, package_provides,
    )

    name = args.name
    if name.startswith("@") and "/" in name:
        entry = find_package(name)
        if entry is None:
            print(f"error: not installed: {name}", file=sys.stderr)
            return EXIT_USER_ERROR
        out.emit({
            "package": entry.name, "version": entry.version,
            "install_path": entry.install_path,
            "installed_at": entry.installed_at,
            "content_sha256": entry.content_sha256,
            "provides": package_provides(entry),
        })
        return EXIT_OK
    owners = find_owners(name, kind=args.kind)
    if not owners:
        print(f"error: unknown package/capability: {name}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit([
        {"name": name, "kind": k[:-1], "package": e.name, "version": e.version}
        for e, k in owners
    ])
    return EXIT_OK


def _cmd_verify_installed(args: argparse.Namespace, out: _Output) -> int:
    """``-V`` — re-check installed content hashes (tamper detection)."""
    from acc.pkg.capability_index import find_package, verify_installed  # noqa: PLC0415

    reg = Registry()
    if args.package:
        entry = find_package(args.package, registry=reg)
        if entry is None:
            print(f"error: not installed: {args.package}", file=sys.stderr)
            return EXIT_USER_ERROR
        entries = [entry]
    else:
        entries = reg.list()
    rows = []
    bad = False
    for e in entries:
        ok, detail = verify_installed(e)
        bad = bad or not ok
        rows.append({"package": e.name, "version": e.version, "ok": ok, "detail": detail})
    out.emit(rows)
    return EXIT_OK if not bad else EXIT_HASH_MISMATCH


def _cmd_uninstall(args: argparse.Namespace, out: _Output) -> int:
    """``-e`` — remove an installed package (refuses if depended on, unless --force)."""
    from acc.pkg.capability_index import find_dependents  # noqa: PLC0415
    from acc.pkg.install import uninstall as uninstall_pkg  # noqa: PLC0415

    deps = find_dependents(args.package)
    if deps and not args.force:
        print(
            f"error: {args.package} is required by "
            f"{', '.join(e.name for e in deps)} — use --force",
            file=sys.stderr,
        )
        return EXIT_DEPS
    entry = uninstall_pkg(args.package, args.pkg_version)
    if entry is None:
        print(f"error: not installed: {args.package}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({"uninstalled": f"{entry.name}@{entry.version}"})
    return EXIT_OK


def _cmd_rdeps(args: argparse.Namespace, out: _Output) -> int:
    """``--whatrequires`` — installed packages that depend_on <pkg>."""
    from acc.pkg.capability_index import find_dependents  # noqa: PLC0415

    out.emit([
        {"package": e.name, "version": e.version}
        for e in find_dependents(args.package)
    ])
    return EXIT_OK


# ---------------------------------------------------------------------------
# Contributor scaffolding (init / new-role / validate)
# ---------------------------------------------------------------------------


def _cmd_init(args: argparse.Namespace, out: _Output) -> int:
    from acc.pkg.scaffold import init_pack  # noqa: PLC0415

    try:
        d = init_pack(
            args.name, scope=args.scope, kind=args.kind, domain=args.domain,
            version=args.version,
            output=Path(args.output).resolve() if args.output else None,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({"created": str(d),
              "name": f"@{args.scope.lstrip('@')}/{args.name.replace('-', '_')}"})
    return EXIT_OK


def _cmd_new_role(args: argparse.Namespace, out: _Output) -> int:
    from acc.pkg.scaffold import add_role  # noqa: PLC0415

    try:
        add_role(Path(args.pack).resolve(), args.role, domain=args.domain)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({"added_role": args.role, "pack": args.pack})
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace, out: _Output) -> int:
    from acc.pkg.scaffold import validate_pack  # noqa: PLC0415

    errs = validate_pack(Path(args.pack).resolve())
    out.emit({"ok": not errs, "errors": errs})
    return EXIT_OK if not errs else EXIT_SCHEMA


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="acc-pkg",
        description="ACC role-package toolchain (build / verify / install / inspect / list).",
    )
    from acc import __version__ as _acc_version  # noqa: PLC0415
    p.add_argument("--version", action="version", version=f"acc-pkg {_acc_version}")
    p.add_argument("--quiet", action="store_true", help="suppress non-error stdout")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="emit machine-readable JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    # build
    b = sub.add_parser("build", help="build a .accpkg from a source tree")
    b.add_argument("source", help="path to the source tree containing accpkg.yaml")
    b.add_argument("-o", "--output", required=True, help="output .accpkg path")
    b.add_argument("--no-validate", action="store_true",
                   help="skip the capability-validation gate (proposal 033 WS-A)")

    # install
    i = sub.add_parser("install", help="install a .accpkg")
    i.add_argument("package", help="path to the .accpkg file, or oci://<repo>@sha256:<digest>")
    i.add_argument("--plain-http", action="store_true",
                   help="talk HTTP, not HTTPS, to the registry (local test registries)")
    i.add_argument("--signature", help="path to detached signature (default: <pkg>.sig)")
    i.add_argument("--bundle",
                   help="path to sigstore bundle for keyless verify "
                        "(default: <pkg>.bundle)")
    i.add_argument("--key", help="cosign public-key PEM path (keypair mode)")
    i.add_argument("--issuer", help="OIDC issuer (keyless mode)")
    i.add_argument("--subject", help="OIDC subject regex (keyless mode)")
    i.add_argument("--allow-unsigned", action="store_true",
                   help="bypass signature verification (operator-explicit, audit-logged)")
    i.add_argument("--attestations",
                   help="path to attestation bundle YAML (Stage 1.2)")
    i.add_argument("--attestation-bundle", action="append", default=[],
                   help="signed attestation (cosign bundle from `acc-pkg attest`); "
                        "repeatable")
    i.add_argument("--ec-engine", choices=["yaml", "rego"], default=None,
                   help="judge attestations with the YAML checker (default) or the Rego "
                        "policy via Conforma ec / opa (or set ACC_EC_ENGINE)")
    i.add_argument("--ec-policy",
                   help="path to Enterprise Contract policy YAML "
                        "(default: /etc/acc/policy/enterprise-contract.yaml)")

    # verify
    v = sub.add_parser("verify", help="verify a .accpkg signature without installing")
    v.add_argument("package", help="path to the .accpkg file, or an oci:// reference")
    v.add_argument("--plain-http", action="store_true",
                   help="talk HTTP, not HTTPS, to the registry (local test registries)")

    # push / fetch (066 step 5 — packages as OCI artifacts)
    ps = sub.add_parser("push", help="push a .accpkg and its signature + attestations to an OCI registry")
    ps.add_argument("package", help="path to the .accpkg file")
    ps.add_argument("ref", help="oci://<registry>/<repo>:<tag> or oci-layout://<dir>:<tag>")
    ps.add_argument("--signature", help="detached signature (default: <pkg>.sig)")
    ps.add_argument("--bundle", help="sigstore bundle (default: <pkg>.bundle)")
    ps.add_argument("--attestation-bundle", action="append", default=None,
                    help="attestation to attach; repeatable (default: <pkg>.*.att.bundle)")
    ps.add_argument("--allow-unsigned", action="store_true",
                    help="push without a signature (development only)")
    ps.add_argument("--plain-http", action="store_true", help="HTTP registry (local tests)")
    fe = sub.add_parser("fetch", help="pull a package and its signature + attestations from an OCI registry")
    fe.add_argument("ref", help="oci://… or oci-layout://… (tag or @sha256:digest)")
    fe.add_argument("-o", "--output", default=".", help="directory to write into (default: cwd)")
    fe.add_argument("--plain-http", action="store_true", help="HTTP registry (local tests)")
    v.add_argument("--signature",
                   help="path to detached signature (default: <pkg>.sig; "
                        "keypair mode)")
    v.add_argument("--bundle",
                   help="path to sigstore bundle for keyless verify "
                        "(default: <pkg>.bundle)")
    v.add_argument("--key", help="cosign public-key PEM path (keypair mode)")
    v.add_argument("--issuer", help="OIDC issuer (keyless mode)")
    v.add_argument("--subject", help="OIDC subject regex (keyless mode)")
    v.add_argument("--attestations",
                   help="path to attestation bundle YAML (Stage 1.2)")
    v.add_argument("--attestation-bundle", action="append", default=[],
                   help="signed attestation (cosign bundle from `acc-pkg attest`); "
                        "repeatable")
    v.add_argument("--ec-engine", choices=["yaml", "rego"], default=None,
                   help="judge attestations with the YAML checker (default) or the Rego "
                        "policy via Conforma ec / opa (or set ACC_EC_ENGINE)")
    v.add_argument("--ec-policy",
                   help="path to Enterprise Contract policy YAML "
                        "(default: /etc/acc/policy/enterprise-contract.yaml)")

    # inspect
    s = sub.add_parser("inspect", help="pretty-print a package's manifest")
    s.add_argument("package", help="path to the .accpkg file")

    # eval (Stage 1.1 — load + summarise; real LLM run is Stage 1.2)
    e = sub.add_parser("eval", help="load + summarise a package's evals/ tree")
    e.add_argument("package", help="path to an installed package directory")

    # login (Stage 1.3 — surface OIDC token + issuer status)
    sub.add_parser("login", help="report OIDC token + issuer readiness for publish")

    # trust (066 step 6 — a private Sigstore / Trusted Artifact Signer)
    tr = sub.add_parser("trust", help="fetch the TUF trust root of a private Sigstore (RHTAS)")
    ts = tr.add_subparsers(dest="trust_cmd", required=True)
    ti = ts.add_parser("init", help="cosign initialize against a catalog's (or a given) TUF mirror")
    ti.add_argument("--catalog", help="catalog id whose sigstore.tuf_mirror / tuf_root to use")
    ti.add_argument("--mirror", help="TUF mirror URL (instead of --catalog)")
    ti.add_argument("--root", help="initial root.json shipped out of band (with --mirror)")

    # publish (Stage 1.3 — sign + upload to catalog endpoint)
    pub = sub.add_parser("publish", help="sign (keyless or keypair) + upload a .accpkg to a catalog")
    pub.add_argument("package", help="path to the .accpkg file")
    pub.add_argument("--catalog-url", required=True,
                     help="base URL of the catalog upload endpoint")
    pub.add_argument("--token",
                     help="bearer token for the catalog endpoint (optional)")
    pub.add_argument("--issuer",
                     help="OIDC issuer URL (default: public Sigstore)")
    pub.add_argument("--key",
                     help="cosign private key for keypair signing "
                          "(else keyless; or set COSIGN_PRIVATE_KEY)")

    # attest (066 — a signed in-toto statement about a package)
    att = sub.add_parser("attest", help="sign an attestation (eval pass, smoke, ...) about a .accpkg")
    att.add_argument("package", help="path to the .accpkg (or any blob) the statement is about")
    att.add_argument("--predicate", required=True, help="predicate JSON file")
    att.add_argument("--type", required=True, dest="predicate_type",
                     help="predicate type URI, or an ACC kind: eval_pass, cat_abc_smoke, build_provenance")
    att.add_argument("-o", "--output", default=None,
                     help="bundle path (default: <pkg>.<type>.att.bundle)")
    att.add_argument("--issuer", help="OIDC issuer URL (keyless; default: public Sigstore)")
    att.add_argument("--key", help="cosign private key for keypair signing "
                                   "(else keyless; or set COSIGN_PRIVATE_KEY)")

    # golden-pack (use-case portability — export the golden store as a pack)
    gp = sub.add_parser(
        "golden-pack",
        help="build (+ optionally publish) the golden-prompt store as a "
             "@scope/* pack (auto-loaded on install via golden/)")
    gp.add_argument("name", help="scoped package name, e.g. @you/my-usecase")
    gp.add_argument("--version", required=True, help="exact semver X.Y.Z")
    gp.add_argument("--from", dest="prompts_root",
                    help="prompt store dir (default: the writable golden store)")
    gp.add_argument("-o", "--output",
                    help="output .accpkg path "
                         "(default: <scope-name>-<version>.accpkg)")
    gp.add_argument("--description", default="", help="pack description")
    gp.add_argument("--catalog-url",
                    help="if set, sign + publish to this catalog after building")
    gp.add_argument("--key",
                    help="cosign private key for keypair signing (publish)")
    gp.add_argument("--token",
                    help="bearer token for the catalog endpoint (publish)")
    gp.add_argument("--issuer", help="OIDC issuer URL (keyless publish)")

    # list
    l = sub.add_parser("list", help="list installed packages or catalog availability")
    l.add_argument("--available", action="store_true",
                   help="list packages available from configured catalogs")
    l.add_argument("--name", help="filter --available by scoped name")
    l.add_argument("--workspace", help="workspace dir whose .acc/catalogs.yaml to include")

    # owner (rpm -qf): which installed package provides a capability
    o = sub.add_parser("owner", aliases=["qf"],
                       help="which installed package provides a role/skill/mcp")
    o.add_argument("name")
    o.add_argument("--kind", choices=["role", "skill", "mcp"], default=None)

    # contents (rpm -ql): what an installed package provides
    c = sub.add_parser("contents", aliases=["ql"],
                       help="list roles/skills/mcps an installed package provides")
    c.add_argument("package", help="@scope/name")

    # info (rpm -qi): package detail or capability ownership
    inf = sub.add_parser("info", aliases=["qi"],
                         help="package detail (@scope/name) or capability ownership")
    inf.add_argument("name", help="@scope/name OR a role/skill/mcp name")
    inf.add_argument("--kind", choices=["role", "skill", "mcp"], default=None)

    # verify-installed (rpm -V): re-check on-disk content hashes
    vi = sub.add_parser("verify-installed", aliases=["qv"],
                        help="re-check installed content hashes (tamper detection)")
    vi.add_argument("package", nargs="?", default=None,
                    help="@scope/name (default: all installed)")

    # uninstall (rpm -e)
    un = sub.add_parser("uninstall", aliases=["remove"],
                        help="remove an installed package (tree + registry entry)")
    un.add_argument("package", help="@scope/name")
    un.add_argument("--version", dest="pkg_version", default=None)
    un.add_argument("--force", action="store_true",
                    help="remove even if other packages depend on it")

    # rdeps (rpm --whatrequires)
    rd = sub.add_parser("rdeps", help="installed packages that depend_on <pkg>")
    rd.add_argument("package", help="@scope/name")

    # init — scaffold a contributable role pack
    ini = sub.add_parser("init", help="scaffold a new role pack to fill in")
    ini.add_argument("name", help="role/pack base name (snake or kebab case)")
    ini.add_argument("--scope", required=True, help="your scope, e.g. @you")
    ini.add_argument("--kind", choices=["role", "agentset"], default="role")
    ini.add_argument("--domain", default="custom", help="domain_id for the role(s)")
    ini.add_argument("--version", default="0.1.0")
    ini.add_argument("--output", default=None, help="target dir (default ./<name>)")

    # new-role — add a role to an existing pack
    nr = sub.add_parser("new-role", help="add a role to an existing pack source dir")
    nr.add_argument("role")
    nr.add_argument("--pack", default=".", help="pack source dir (default cwd)")
    nr.add_argument("--domain", default="custom")

    # validate — lint a pack source tree before build
    val = sub.add_parser("validate", help="lint a pack source tree before build")
    val.add_argument("pack", nargs="?", default=".", help="pack source dir (default cwd)")

    # bom — capability pins in an AgentBOM (061)
    bom = sub.add_parser("bom", help="pin and check the skills and MCPs of an AgentBOM")
    bs = bom.add_subparsers(dest="bom_cmd", required=True)
    br = bs.add_parser("resolve", help="fill spec.capabilities[] from installed packs + the built-in manifest")
    br.add_argument("bom", help="path to the AgentBOM yaml")
    br.add_argument("-o", "--output", default=None, help="write here (default: rewrite the input)")
    br.add_argument("--roles-root", default=None, help="in-tree roles/ (default: the host layout)")
    bsg = bs.add_parser("sign", help="sign the BOM file (writes <bom>.sig + <bom>.bundle)")
    bsg.add_argument("bom", help="path to the AgentBOM yaml")
    bsg.add_argument("--key", help="cosign private key for keypair signing "
                                   "(else keyless; or set COSIGN_PRIVATE_KEY)")
    bsg.add_argument("--issuer", help="OIDC issuer URL (keyless; default: public Sigstore)")
    bv = bs.add_parser("verify", help="check the BOM's signature and pins; --running recomputes every capability digest here")
    bv.add_argument("bom", help="path to the AgentBOM yaml")
    bv.add_argument("--running", action="store_true",
                    help="recompute each pinned capability's sha256 on this host")
    bv.add_argument("--signature", help="detached signature (default: <bom>.sig)")
    bv.add_argument("--bundle", help="sigstore bundle (default: <bom>.bundle)")
    bv.add_argument("--key", help="cosign public key the BOM must be signed with")
    bv.add_argument("--issuer", help="OIDC issuer the BOM signer must have (with --subject)")
    bv.add_argument("--subject", help="OIDC subject regex the BOM signer must match")
    bv.add_argument("--allow-unsigned", action="store_true",
                    help="skip the BOM signature check (development only)")
    bx = bs.add_parser("export", help="write the BOM as a CycloneDX SBOM (models as machine-learning-model)")
    bx.add_argument("bom", help="path to the AgentBOM yaml")
    bx.add_argument("--format", default="cyclonedx", choices=["cyclonedx"], help="output format")
    bx.add_argument("--spec-version", default="1.5", choices=["1.5", "1.6"],
                    help="CycloneDX version (default 1.5, the lowest Trusted Profile Analyzer documents)")
    bx.add_argument("--models", default=None, help="models.yaml to resolve role models (default: the host's)")
    bx.add_argument("-o", "--output", default=None, help="write here (default: stdout)")

    return p


def _bom_sign(args: argparse.Namespace, out: _Output) -> int:
    """``acc-pkg bom sign`` — sign the BOM file itself (066 step 1)."""
    from acc.pkg.publish import CosignSignFailed, PublishError, sign_blob  # noqa: PLC0415

    path = Path(args.bom).resolve()
    try:
        artefacts = sign_blob(
            path,
            oidc_issuer=args.issuer or "https://oauth2.sigstore.dev/auth",
            key_path=args.key,
            bundle_path=_infer_bundle(path),
        )
    except CosignSignFailed as exc:
        print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
        return EXIT_SIGNATURE
    except PublishError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({
        "bom": str(path),
        "signature": str(artefacts.signature_path),
        "bundle": str(artefacts.bundle_path) if artefacts.bundle_path else None,
        "rekor_log_index": artefacts.rekor_log_index,
    })
    return EXIT_OK


def _bom_check_signature(args: argparse.Namespace, bom) -> tuple[int, dict]:
    """Verify the BOM file's own signature.  Returns (exit code, facts)."""
    path = Path(args.bom).resolve()
    sig = Path(args.signature).resolve() if args.signature else _infer_sig(path)
    bundle = Path(args.bundle).resolve() if args.bundle else _infer_bundle(path)
    if args.allow_unsigned:
        logger.warning("AUDIT: --allow-unsigned: BOM signature not checked for %s", path)
        return EXIT_OK, {"signed": False}
    if not sig.is_file() and not bundle.is_file():
        print(f"error: the BOM is not signed (no {sig.name} or {bundle.name}): "
              "run `acc-pkg bom sign` or pass --allow-unsigned", file=sys.stderr)
        return EXIT_SIGNATURE, {}
    if args.key or (args.issuer and args.subject):
        signer = RequiredSigner(
            issuer=args.issuer or "pilot-keypair",
            subject_pattern=args.subject or ".*",
            key_path=args.key or "",
        )
        source = "flags"
    else:
        # The BOM names its own signer, so a forger can rewrite both.  Say so.
        signer = bom.spec.required_signer
        source = "bom"
        print("warning: BOM signature checked against the signer the BOM itself names; "
              "pass --key or --issuer/--subject to anchor it outside the file",
              file=sys.stderr)
    from acc.pkg.verify import verify_signature  # noqa: PLC0415
    try:
        result = verify_signature(path, sig, signer, bundle_path=bundle)
    except SignatureRejected as exc:
        print(f"error: the BOM signature does not verify ({exc}); the file changed "
              f"after signing or was signed by someone else\n{exc.cosign_stderr}",
              file=sys.stderr)
        return EXIT_SIGNATURE, {}
    except (CosignNotInstalled, VerifyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SIGNATURE, {}
    return EXIT_OK, {"signed": True, "signer": result.signer_identity, "signer_source": source}


def _cmd_bom(args: argparse.Namespace, out: _Output) -> int:
    """``acc-pkg bom resolve|sign|verify`` — capability pins (061), signature (066)."""
    from acc.pkg.agent_bom import (  # noqa: PLC0415
        load_agent_bom, resolve_capabilities, verify_running,
    )

    try:
        bom = load_agent_bom(args.bom)
    except FileNotFoundError:
        print(f"error: no such file: {args.bom}", file=sys.stderr)
        return EXIT_USER_ERROR
    except ValidationError as exc:
        print(f"error: AgentBOM failed validation:\n{exc}", file=sys.stderr)
        return EXIT_SCHEMA

    if args.bom_cmd == "resolve":
        pins, problems = resolve_capabilities(
            bom, roles_root=Path(args.roles_root) if args.roles_root else None)
        if problems:
            for p in problems:
                print(f"error: {p}", file=sys.stderr)
            print(f"error: {len(problems)} capability(ies) cannot be pinned; "
                  f"{args.bom} not written", file=sys.stderr)
            return EXIT_HASH_MISMATCH
        bom.spec.capabilities = pins
        bom.spec.schema_version = 2
        target = Path(args.output) if args.output else Path(args.bom)
        target.write_text(bom.to_yaml(), encoding="utf-8")
        if _infer_sig(target.resolve()).is_file() or _infer_bundle(target.resolve()).is_file():
            print(f"warning: {target} changed; its signature is stale: "
                  "run `acc-pkg bom sign` again", file=sys.stderr)
        out.emit({"bom": bom.name, "capabilities": len(pins), "written": str(target)})
        return EXIT_OK

    if args.bom_cmd == "sign":
        return _bom_sign(args, out)

    if args.bom_cmd == "export":
        from acc import __version__ as _acc_version  # noqa: PLC0415
        from acc.pkg.bom_export import export_file  # noqa: PLC0415
        doc = export_file(Path(args.bom), spec_version=args.spec_version,
                          models_path=Path(args.models) if args.models else None,
                          tool_version=_acc_version)
        text = json.dumps(doc, indent=2) + "\n"
        if not (_infer_sig(Path(args.bom).resolve()).is_file()
                or _infer_bundle(Path(args.bom).resolve()).is_file()):
            print("warning: the BOM is not signed; the SBOM's acc:agentbom.sha256 "
                  "points at an unsigned file", file=sys.stderr)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            out.emit({"bom": bom.name, "format": "cyclonedx", "specVersion": args.spec_version,
                      "components": len(doc["components"]), "written": args.output})
        else:
            sys.stdout.write(text)
        return EXIT_OK

    # verify
    if not bom.signing_floor_ok():
        print("error: the BOM names no keyless signing identity (required_signer)", file=sys.stderr)
        return EXIT_SIGNATURE
    rc, sig_facts = _bom_check_signature(args, bom)
    if rc != EXIT_OK:
        return rc
    if not bom.spec.capabilities:
        print("error: the BOM pins no capabilities: run `acc-pkg bom resolve` first", file=sys.stderr)
        return EXIT_HASH_MISMATCH
    if not args.running:
        out.emit({"bom": bom.name, "capabilities": len(bom.spec.capabilities), "ok": True,
                  **sig_facts})
        return EXIT_OK
    rows = verify_running(bom)
    bad = [r for r in rows if not r.ok]
    out.emit([{"name": r.name, "kind": r.kind, "source": r.source, "ok": r.ok,
               "expected": r.expected, "actual": r.actual, "message": r.message()}
              for r in rows])
    for r in bad:
        print(f"error: {r.message()}", file=sys.stderr)
    return EXIT_OK if not bad else EXIT_HASH_MISMATCH


def _cmd_eval(args: argparse.Namespace, out: _Output) -> int:
    """Stage 1.1 — load + summarise a package's evals/ tree.

    Validates every YAML file under ``evals/`` and prints a per-
    package summary (count of behavioral + safety evals, curated-
    panel size).  Stage 1.2 adds the real-LLM execution path against
    the resolved panel.
    """
    from acc.pkg.evals import load_evals  # noqa: PLC0415

    pkg = Path(args.package).resolve()
    if not pkg.is_dir():
        print(f"error: not an installed package dir: {pkg}", file=sys.stderr)
        return EXIT_USER_ERROR

    try:
        loaded = load_evals(pkg)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SCHEMA

    payload = {
        "package_path": str(pkg),
        "behavior_count": len(loaded.behavior),
        "safety_count": len(loaded.safety),
        "curated_panel_size": (
            len(loaded.curated.additional_models)
            if loaded.curated else 0
        ),
        "include_rhoai_default": (
            loaded.curated.include_rhoai_default if loaded.curated else False
        ),
        "evals": {
            "behavior": [e.name for e in loaded.behavior],
            "safety": [e.name for e in loaded.safety],
        },
    }
    out.emit(payload)
    return EXIT_OK


def _cmd_login(args: argparse.Namespace, out: _Output) -> int:
    """Stage 1.3 — surface OIDC token + issuer status."""
    from acc.pkg.publish import login_hint  # noqa: PLC0415

    out.emit(login_hint())
    return EXIT_OK


def _from_oci(handler, *, require_digest: bool):
    """Run ``install`` / ``verify`` on an ``oci://`` reference (066 step 5).

    The package, its signature and its attestations are pulled into a temporary
    directory and handed to the file-based command unchanged, so an OCI install
    passes exactly the same signature and policy checks as a file install.
    """
    def run(args: argparse.Namespace, out: _Output) -> int:
        from acc.pkg.oci import OciError, OciRef, fetch, is_oci_ref  # noqa: PLC0415

        if not is_oci_ref(args.package):
            return handler(args, out)
        import tempfile  # noqa: PLC0415
        try:
            ref = OciRef.parse(args.package)
        except OciError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USER_ERROR
        if require_digest and not ref.pinned:
            print(f"error: install pins by digest: use {ref.repository}@sha256:<digest> "
                  "(`acc-pkg fetch` prints the digest a tag points at)", file=sys.stderr)
            return EXIT_USER_ERROR
        with tempfile.TemporaryDirectory(prefix="acc-oci-") as tmp:
            try:
                got = fetch(ref, Path(tmp), plain_http=args.plain_http)
            except OciError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return EXIT_USER_ERROR
            logger.info("oci: %s -> %s", ref, got.ref)
            args.package = str(got.package)
            if not args.signature and got.signature:
                args.signature = str(got.signature)
            if not args.bundle and got.bundle:
                args.bundle = str(got.bundle)
            args.attestation_bundle = [*args.attestation_bundle, *map(str, got.attestations)]
            return handler(args, out)
    return run


def _cmd_push(args: argparse.Namespace, out: _Output) -> int:
    """``acc-pkg push`` — a package + its signature and attestations to OCI (066 step 5)."""
    from acc.pkg.oci import OciError, push  # noqa: PLC0415

    pkg = Path(args.package).resolve()
    if not pkg.is_file():
        print(f"error: package not found: {pkg}", file=sys.stderr)
        return EXIT_USER_ERROR
    sig = Path(args.signature).resolve() if args.signature else _infer_sig(pkg)
    bundle = Path(args.bundle).resolve() if args.bundle else _infer_bundle(pkg)
    if not sig.is_file() and not bundle.is_file():
        if not args.allow_unsigned:
            print(f"error: {pkg.name} is not signed (no {sig.name} or {bundle.name}); "
                  "sign it first or pass --allow-unsigned", file=sys.stderr)
            return EXIT_SIGNATURE
        logger.warning("AUDIT: --allow-unsigned: pushing unsigned %s", pkg)
    if args.attestation_bundle is None:
        attestations = sorted(pkg.parent.glob(pkg.name + ".*.att.bundle"))
    else:
        attestations = [Path(a) for a in args.attestation_bundle]
    try:
        result = push(pkg, args.ref, signature=sig if sig.is_file() else None,
                      bundle=bundle if bundle.is_file() else None,
                      attestations=attestations, plain_http=args.plain_http)
    except OciError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({
        "ref": str(result.ref),
        "uri": result.ref.repository,
        "digest": result.ref.digest,
        "referrers": result.referrers,
        "attestations": [str(a) for a in attestations],
    })
    return EXIT_OK


def _cmd_fetch(args: argparse.Namespace, out: _Output) -> int:
    """``acc-pkg fetch`` — pull a package + signature + attestations from OCI."""
    import shutil  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    from acc.pkg.oci import OciError, fetch  # noqa: PLC0415

    dest = Path(args.output).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="acc-oci-") as tmp:
        try:
            got = fetch(args.ref, Path(tmp), plain_http=args.plain_http)
        except OciError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USER_ERROR
        pkg = dest / got.package.name
        written = {"package": pkg}
        if got.signature:
            written["signature"] = dest / (pkg.name + ".sig")
        if got.bundle:
            written["bundle"] = dest / (pkg.name + ".bundle")
        shutil.copyfile(got.package, pkg)
        for key, src in (("signature", got.signature), ("bundle", got.bundle)):
            if src:
                shutil.copyfile(src, written[key])
        atts = []
        for src in got.attestations:
            target = dest / src.name
            n = 1
            while target.exists() or target in atts:
                target = dest / f"{src.name[:-len('.att.bundle')]}.{n}.att.bundle"
                n += 1
            shutil.copyfile(src, target)
            atts.append(target)
    out.emit({"ref": str(got.ref), "digest": got.ref.digest,
              **{k: str(v) for k, v in written.items()},
              "attestations": [str(a) for a in atts]})
    return EXIT_OK


def _cmd_trust(args: argparse.Namespace, out: _Output) -> int:
    """``acc-pkg trust init`` — fetch a private Sigstore's TUF root (066 step 6).

    The root lands in a cache that belongs to the mirror; every later keyless
    cosign call for a catalog with that mirror runs with ``TUF_ROOT`` there.
    """
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    from acc.pkg.catalog import list_catalogs  # noqa: PLC0415
    from acc.pkg.sigstore import SigstoreEndpoints  # noqa: PLC0415

    if bool(args.catalog) == bool(args.mirror):
        print("error: pass exactly one of --catalog or --mirror", file=sys.stderr)
        return EXIT_USER_ERROR
    if args.catalog:
        match = [c for c in list_catalogs() if c.id == args.catalog]
        if not match:
            print(f"error: no catalog with id {args.catalog!r}", file=sys.stderr)
            return EXIT_USER_ERROR
        endpoints = match[0].sigstore
        if not endpoints.tuf_mirror:
            print(f"error: catalog {args.catalog!r} names no sigstore.tuf_mirror "
                  "(it uses public Sigstore; nothing to initialize)", file=sys.stderr)
            return EXIT_USER_ERROR
    else:
        endpoints = SigstoreEndpoints(tuf_mirror=args.mirror, tuf_root=args.root or "")
    if endpoints.tuf_root and not Path(endpoints.tuf_root).is_file():
        print(f"error: root.json not found: {endpoints.tuf_root}", file=sys.stderr)
        return EXIT_USER_ERROR
    try:
        from acc.pkg.verify import _cosign_bin  # noqa: PLC0415
        cmd = endpoints.initialize_cmd(_cosign_bin())
    except CosignNotInstalled as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    cache = endpoints.tuf_cache()
    assert cache is not None
    cache.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False,
                            env={**os.environ, **endpoints.env()})
    if result.returncode != 0:
        print(f"error: cosign initialize failed (rc={result.returncode})\n{result.stderr}",
              file=sys.stderr)
        return EXIT_SIGNATURE
    out.emit({"mirror": endpoints.tuf_mirror, "tuf_root": str(cache),
              "root_json": endpoints.tuf_root or None})
    return EXIT_OK


def _cmd_publish(args: argparse.Namespace, out: _Output) -> int:
    """Stage 1.3 — sign + upload a .accpkg to a catalog endpoint."""
    from acc.pkg.publish import (  # noqa: PLC0415
        CatalogUploadFailed,
        CosignSignFailed,
        PublishError,
        publish,
    )

    pkg = Path(args.package).resolve()
    if not pkg.is_file():
        print(f"error: package not found: {pkg}", file=sys.stderr)
        return EXIT_USER_ERROR

    try:
        result = publish(
            pkg, args.catalog_url,
            token=args.token,
            oidc_issuer=args.issuer or "https://oauth2.sigstore.dev/auth",
            key_path=args.key,
        )
    except CosignSignFailed as exc:
        print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
        return EXIT_SIGNATURE
    except CatalogUploadFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except PublishError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR

    out.emit({
        "ok": True,
        "tarball_url": result.tarball_url,
        "signature_url": result.signature_url,
        "rekor_log_index": result.rekor_log_index,
    })
    return EXIT_OK


def _cmd_attest(args: argparse.Namespace, out: _Output) -> int:
    """066 step 2 — sign an in-toto attestation about a package."""
    from acc.pkg.ec_policy import DEFAULT_PREDICATE_TYPES  # noqa: PLC0415
    from acc.pkg.publish import CosignSignFailed, PublishError, attest_blob  # noqa: PLC0415

    ptype = DEFAULT_PREDICATE_TYPES.get(args.predicate_type, args.predicate_type)
    if "://" not in ptype:
        print(f"error: unknown attestation kind {args.predicate_type!r}; use a predicate "
              f"type URI or one of {sorted(DEFAULT_PREDICATE_TYPES)}", file=sys.stderr)
        return EXIT_USER_ERROR
    try:
        json.loads(Path(args.predicate).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: predicate must be a readable JSON file: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    try:
        bundle = attest_blob(
            Path(args.package), Path(args.predicate), ptype,
            output_path=Path(args.output) if args.output else None,
            oidc_issuer=args.issuer or "https://oauth2.sigstore.dev/auth",
            key_path=args.key,
        )
    except CosignSignFailed as exc:
        print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
        return EXIT_SIGNATURE
    except PublishError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    out.emit({"package": str(Path(args.package).resolve()), "predicate_type": ptype,
              "bundle": str(bundle)})
    return EXIT_OK


def _cmd_golden_pack(args: argparse.Namespace, out: _Output) -> int:
    """Build (+ optionally publish) the golden-prompt store as a pack."""
    from acc.pkg.golden_pack import build_golden_pack  # noqa: PLC0415

    try:
        result = build_golden_pack(
            args.name, args.version,
            prompts_root=Path(args.prompts_root) if args.prompts_root else None,
            output_path=Path(args.output) if args.output else None,
            description=args.description,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USER_ERROR
    except ValidationError as exc:
        print(f"error: manifest invalid:\n{exc}", file=sys.stderr)
        return EXIT_SCHEMA

    payload: dict = {
        "ok": True,
        "name": result.manifest.name,
        "version": result.manifest.version,
        "output": str(result.output_path),
        "tarball_sha256": result.tarball_sha256,
    }

    # Optional publish (sign + upload) — reuses the acc-pkg publish path.
    if args.catalog_url:
        from acc.pkg.publish import (  # noqa: PLC0415
            CatalogUploadFailed,
            CosignSignFailed,
            PublishError,
            publish,
        )
        try:
            pub = publish(
                result.output_path, args.catalog_url,
                token=args.token,
                oidc_issuer=args.issuer or "https://oauth2.sigstore.dev/auth",
                key_path=args.key,
            )
        except CosignSignFailed as exc:
            print(f"error: {exc}\n{exc.cosign_stderr}", file=sys.stderr)
            return EXIT_SIGNATURE
        except (CatalogUploadFailed, PublishError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USER_ERROR
        payload.update({
            "published": True,
            "tarball_url": pub.tarball_url,
            "signature_url": pub.signature_url,
        })

    out.emit(payload)
    return EXIT_OK


_HANDLERS = {
    "bom": _cmd_bom,
    "build": _cmd_build,
    "golden-pack": _cmd_golden_pack,
    "install": _from_oci(_cmd_install, require_digest=True),
    "verify": _from_oci(_cmd_verify, require_digest=False),
    "push": _cmd_push,
    "fetch": _cmd_fetch,
    "inspect": _cmd_inspect,
    "list": _cmd_list,
    "owner": _cmd_owner, "qf": _cmd_owner,
    "contents": _cmd_contents, "ql": _cmd_contents,
    "info": _cmd_info, "qi": _cmd_info,
    "verify-installed": _cmd_verify_installed, "qv": _cmd_verify_installed,
    "uninstall": _cmd_uninstall, "remove": _cmd_uninstall,
    "rdeps": _cmd_rdeps,
    "init": _cmd_init,
    "new-role": _cmd_new_role,
    "validate": _cmd_validate,
    "eval": _cmd_eval,
    "login": _cmd_login,
    "trust": _cmd_trust,
    "publish": _cmd_publish,
    "attest": _cmd_attest,
}


def main(argv: list[str] | None = None) -> int:
    from acc import paths as _paths  # noqa: PLC0415
    _paths.adopt_shared_umask()      # IN-07: a package the operator installs stays the service's too
    parser = _build_parser()
    args = parser.parse_args(argv)
    # Logging — INFO by default, suppressed in --quiet.
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(message)s",
    )
    out = _Output(quiet=args.quiet, as_json=args.as_json)
    handler = _HANDLERS[args.cmd]
    try:
        return handler(args, out)
    except KeyboardInterrupt:  # pragma: no cover
        return EXIT_USER_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
