"""The corporate logo, kept by the server for everyone (Settings → Appearance).

The colours are each person's own choice and stay in their browser; the logo
belongs to the deployment, so an operator sets it once and every session shows
it.  Two stores, one per deployment shape, each an explicit opt-in -- the same
two :mod:`acc.secret_writer` uses:

* **configmap** (``ACC_WEBGUI_BRANDING_CONFIGMAP``) -- a cluster (OpenShift).
  The web GUI reads and merge-patches key ``logo`` of that one ConfigMap in its
  own namespace.  The ACC operator sets all of it up for a corpus with a
  WebGUI: it creates ``<corpus>-webgui-branding``, grants the UI
  ServiceAccount ``get`` and ``patch`` on it alone (``resourceNames``), and
  names it here.  Nothing is left to do but upload the logo.
* **directory** (``ACC_WEBGUI_BRANDING_DIR``) -- a standalone host: a volume
  mounted read-write into the web GUI; the logo is the file ``logo`` in it.

With neither, the page says so and the logo stays in each browser, like the
colours.  The logo is stored as the ``data:`` URL the browser uploads; it is
only ever shown through ``<img>``, where an SVG runs no script.

Viewers read it.  Only operators change it.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from acc.webgui.auth import Principal, require_operator, require_viewer

logger = logging.getLogger("acc.webgui.branding")

router = APIRouter(prefix="/api/branding", tags=["branding"])

CONFIGMAP_VAR = "ACC_WEBGUI_BRANDING_CONFIGMAP"
DIR_VAR = "ACC_WEBGUI_BRANDING_DIR"
KEY = "logo"

#: The decoded image.  Base64 of it stays well under a ConfigMap's 1 MiB.
MAX_BYTES = 512 * 1024

_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|svg\+xml|webp));base64,([A-Za-z0-9+/=]+)$")


class BrandingError(Exception):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _store() -> tuple[str, str, str]:
    """``(kind, where, reason)`` -- *kind* is "" when nothing is configured."""
    from acc.deploy import environment  # noqa: PLC0415

    here = environment()
    configmap = os.environ.get(CONFIGMAP_VAR, "").strip()
    if configmap:
        where = f"ConfigMap {configmap}" + (f" in namespace {here.namespace}" if here.namespace else "")
        return "configmap", where, ""
    directory = os.environ.get(DIR_VAR, "").strip()
    if directory:
        return "directory", directory, ""
    if here.cluster:
        return "", "", (f"no branding ConfigMap is set ({CONFIGMAP_VAR}) -- the ACC "
                        "operator sets it for a corpus with a WebGUI; update the operator")
    return "", "", f"no branding volume is mounted ({DIR_VAR} is unset)"


def check(logo: object) -> str:
    """Refuse anything but a PNG / JPEG / SVG / WebP data URL up to 512 KB."""
    if not isinstance(logo, str):
        raise BrandingError("the logo is not a data: URL")
    match = _DATA_URL.match(logo)
    if not match:
        raise BrandingError("use a PNG, JPEG, SVG or WebP image")
    try:
        size = len(base64.b64decode(match.group(2), validate=True))
    except (binascii.Error, ValueError):
        raise BrandingError("the image is not valid base64") from None
    if size > MAX_BYTES:
        raise BrandingError(f"the image is {size // 1024} KB -- the limit is {MAX_BYTES // 1024} KB")
    return logo


# --- the ConfigMap ----------------------------------------------------------


def _configmap(method: str, body: dict | None = None) -> dict:
    from acc.deploy import environment  # noqa: PLC0415
    from acc.deployment import ClusterReadError, _api_base, _sa_dir  # noqa: PLC0415

    name = os.environ.get(CONFIGMAP_VAR, "").strip()
    namespace = environment().namespace
    if not namespace:
        raise BrandingError("this pod does not know its namespace (no ServiceAccount mount)", status=500)
    try:
        base = _api_base()
        token = (_sa_dir() / "token").read_text(encoding="utf-8").strip()
    except (ClusterReadError, OSError) as exc:
        raise BrandingError(f"cannot reach the Kubernetes API from here ({exc})", status=502) from exc
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/merge-patch+json"
        data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/api/v1/namespaces/{namespace}/configmaps/{name}",
        data=data, method=method, headers=headers,
    )
    context = None
    if base.startswith("https://"):
        ca = _sa_dir() / "ca.crt"
        context = ssl.create_default_context(cafile=str(ca)) if ca.is_file() else ssl.create_default_context()
    verb = "read" if method == "GET" else "patch"
    try:
        with urllib.request.urlopen(request, timeout=8.0, context=context) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise BrandingError(
                f"this pod's ServiceAccount may not {verb} ConfigMap {name} in {namespace} "
                f"(HTTP {exc.code}) -- the ACC operator grants that for a corpus with a "
                "WebGUI; update the operator", status=403,
            ) from exc
        if exc.code == 404:
            raise BrandingError(f"ConfigMap {name} does not exist in {namespace} -- the ACC "
                                "operator creates it for a corpus with a WebGUI; update the operator",
                                status=409) from exc
        raise BrandingError(f"the cluster refused to {verb} ConfigMap {name} (HTTP {exc.code})",
                            status=502) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise BrandingError(f"cannot reach the Kubernetes API ({type(exc).__name__})", status=502) from exc


# --- read / write -----------------------------------------------------------


def read() -> str | None:
    kind, _, _ = _store()
    if kind == "configmap":
        return (_configmap("GET").get("data") or {}).get(KEY) or None
    if kind == "directory":
        try:
            return (Path(os.environ[DIR_VAR].strip()) / KEY).read_text(encoding="ascii") or None
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BrandingError(f"cannot read the logo ({type(exc).__name__})", status=500) from exc
    return None


def write(logo: str | None) -> None:
    """Store *logo*, or remove it when ``None``."""
    kind, _, reason = _store()
    if kind == "configmap":
        # A merge patch with null removes the key and leaves the others.
        _configmap("PATCH", {"data": {KEY: logo}})
    elif kind == "directory":
        root = Path(os.environ[DIR_VAR].strip())
        try:
            if logo is None:
                (root / KEY).unlink(missing_ok=True)
                return
            # Written beside the target and renamed over it: a reader sees the
            # old logo or the new one, never half of one.
            fd, tmp = tempfile.mkstemp(dir=root, prefix=f".{KEY}.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(logo)
            os.replace(tmp, root / KEY)
        except OSError as exc:
            raise BrandingError(f"cannot write into {root} ({type(exc).__name__}) -- is the "
                                "branding volume mounted read-write?", status=500) from exc
    else:
        raise BrandingError(reason, status=409)


@router.get("")
def get_branding(principal: Principal = Depends(require_viewer)) -> dict[str, Any]:
    kind, where, reason = _store()
    try:
        logo = read()
    except BrandingError as exc:
        # The page still renders; it says why the shared logo is missing.
        return {"logo": None, "stored": bool(kind), "where": where, "reason": str(exc)}
    return {"logo": logo, "stored": bool(kind), "where": where, "reason": reason}


@router.put("/logo")
async def set_logo(request: Request, principal: Principal = Depends(require_operator)) -> dict[str, Any]:
    """Body ``{"logo": "data:image/...;base64,..."}``."""
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="the body is not JSON") from None
    try:
        write(check(body.get("logo") if isinstance(body, dict) else None))
    except BrandingError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    logger.info("branding: %s set the logo (%s)", principal.user, _store()[1])
    return {"written_by": principal.user}


@router.delete("/logo")
def remove_logo(principal: Principal = Depends(require_operator)) -> dict[str, Any]:
    try:
        write(None)
    except BrandingError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    logger.info("branding: %s removed the logo (%s)", principal.user, _store()[1])
    return {"written_by": principal.user}
