"""Phones that asked to be told, and telling them (vault proposal 064, slice 5).

**The registry.** A device is a push token on a platform, registered by a
person for themselves.  It is kept in one JSON file
(``ACC_WEBGUI_MOBILE_DEVICES``, default ``~/.acc/mobile-devices.json``, mode
0600) because, unlike a task handle, losing it on a restart would silently
stop every notification.  A token belongs to one person: registering a token
someone else holds moves it, which is what happens when a phone signs in as a
different user.

**The notice carries no content.**  It names the instance, the kind of thing
waiting and how many -- never a summary, a prompt or an evidence line.  Apple
and Google see that a decision exists, not what it is; the app pulls the
details over the authenticated API once it is unlocked.

**ACC does not hold APNs or FCM keys.**  The notice goes to a push gateway
(``ACC_WEBGUI_PUSH_URL``) -- the acc-connect relay's push proxy in the
acc-mobile repo, or anything that speaks the same contract::

    POST <ACC_WEBGUI_PUSH_URL>
    Authorization: Bearer <ACC_WEBGUI_PUSH_TOKEN>   (when set)
    {"platform": "ios"|"android", "token": "...", "kind": "decision",
     "count": 1, "instance": "<ACC_WEBGUI_MOBILE_INSTANCE>"}

2xx is delivered; **410 means the token is gone** and the device is removed;
anything else is retried twice with backoff and then logged.  With no gateway
configured nothing is sent -- push is off, and the stream still works.  A push
that never arrives changes nothing about the decision itself: its deadline is
the queue's, not the notifier's.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger("acc.webgui.mobile_push")

PLATFORMS = ("ios", "android")
#: Devices one person may register -- a bound, not a product limit.
MAX_DEVICES_PER_OWNER = 10
#: Seconds before each retry of a failed delivery.
RETRY_DELAYS_S = (1.0, 4.0)


def devices_path() -> Path:
    raw = os.environ.get("ACC_WEBGUI_MOBILE_DEVICES", "").strip()
    return Path(raw) if raw else Path.home() / ".acc" / "mobile-devices.json"


class DeviceStore:
    """The registered devices, read from and written to one file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path or devices_path()

    def _load(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            # Refuse rather than start empty: the next write would erase every
            # registration because one read failed.
            raise RuntimeError(f"device registry {self.path} is unreadable: {exc}") from exc
        devices = raw.get("devices") if isinstance(raw, dict) else None
        return [d for d in devices or [] if isinstance(d, dict)]

    def _save(self, devices: list[dict[str, Any]]) -> None:
        from acc._atomic_write import atomic_write_text  # noqa: PLC0415

        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.path, json.dumps({"devices": devices}, indent=2, sort_keys=True) + "\n",
            mode=0o600, backup=False, newline="",
        )

    def register(self, owner: str, *, platform: str, push_token: str, name: str = "",
                 device_id: str | None = None, tier: str = "") -> dict:
        """Add a device, or refresh the one already holding *push_token*.

        Refreshing *owner*'s own entry keeps its id and its pairing (slice 6).
        With *device_id* -- a paired phone whose push token changed -- that
        device is updated in place.  A token held by someone else moves to
        *owner* as a new, unpaired device.
        """
        devices = self._load()
        keep = next((d for d in devices if d.get("owner") == owner and (
            d.get("device_id") == device_id if device_id else d.get("push_token") == push_token
        )), None)
        devices = [d for d in devices if d is not keep and d.get("push_token") != push_token]
        if keep is None and sum(1 for d in devices if d.get("owner") == owner) >= MAX_DEVICES_PER_OWNER:
            raise ValueError(f"at most {MAX_DEVICES_PER_OWNER} devices per person")
        device = {
            **(keep or {}),
            "device_id": (keep or {}).get("device_id") or f"dev-{uuid.uuid4().hex[:12]}",
            "owner": owner,
            "platform": platform,
            "push_token": push_token,
            "name": name,
            # Slice 7: a decision handed to a tier reaches the phones of the
            # people at it, as they were when they registered.
            "tier": tier,
            "registered_at": time.time(),
        }
        devices.append(device)
        self._save(devices)
        return device

    def owners_at_tier(self, tier: str) -> list[str]:
        return sorted({str(d["owner"]) for d in self._load()
                       if d.get("tier") == tier and d.get("owner")})

    def get(self, owner: str, device_id: str) -> dict[str, Any] | None:
        return next((d for d in self._load()
                     if d.get("owner") == owner and d.get("device_id") == device_id), None)

    def bind(self, owner: str, device_id: str, *, dpop_jkt: str,
             step_up_jwk: dict[str, str] | None) -> dict[str, Any] | None:
        """Pair *owner*'s device with its keys (slice 6), replacing earlier ones,
        which ends every token bound to them.  None when it is not theirs."""
        devices = self._load()
        for device in devices:
            if device.get("owner") == owner and device.get("device_id") == device_id:
                device["dpop_jkt"] = dpop_jkt
                if step_up_jwk:
                    device["step_up_jwk"] = step_up_jwk
                else:
                    device.pop("step_up_jwk", None)
                device["paired_at"] = time.time()
                self._save(devices)
                return device
        return None

    def for_owner(self, owner: str) -> list[dict[str, Any]]:
        return [d for d in self._load() if d.get("owner") == owner]

    def remove(self, owner: str, device_id: str) -> bool:
        """Remove one of *owner*'s devices.  False when it is not theirs."""
        devices = self._load()
        kept = [d for d in devices
                if not (d.get("owner") == owner and d.get("device_id") == device_id)]
        if len(kept) == len(devices):
            return False
        self._save(kept)
        return True

    def forget_token(self, push_token: str) -> None:
        devices = self._load()
        kept = [d for d in devices if d.get("push_token") != push_token]
        if len(kept) != len(devices):
            self._save(kept)


def public_view(device: dict[str, Any]) -> dict[str, Any]:
    """A device as its owner sees it -- the token is theirs, but it is a
    credential for reaching their phone, so it is never echoed back."""
    view = {key: device.get(key) for key in ("device_id", "platform", "name", "registered_at")}
    view["paired"] = bool(device.get("dpop_jkt"))
    view["step_up"] = bool(device.get("step_up_jwk"))
    return view


async def _post(url: str, body: dict[str, Any], headers: dict[str, str]) -> int:
    """POST one notice; the status code.  Separate so a test can replace it."""
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(url, json=body, headers=headers)
    return response.status_code


class Notifier:
    """Sends content-free notices to an owner's devices through the gateway."""

    def __init__(self, store: DeviceStore) -> None:
        self.store = store
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    def enabled() -> bool:
        return bool(os.environ.get("ACC_WEBGUI_PUSH_URL", "").strip())

    def notify(self, owner: str, kind: str, count: int = 1) -> None:
        """Schedule a notice to every device *owner* registered.  Never raises."""
        if not self.enabled():
            return
        try:
            devices = self.store.for_owner(owner)
        except Exception:  # noqa: BLE001 -- a broken registry must not stop the stream
            logger.exception("mobile push: device registry unreadable")
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("mobile push: no event loop to send from; %d notice(s) dropped",
                           len(devices))
            return
        for device in devices:
            task = loop.create_task(self._deliver(device, kind, count))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _deliver(self, device: dict[str, Any], kind: str, count: int) -> None:
        url = os.environ.get("ACC_WEBGUI_PUSH_URL", "").strip()
        secret = os.environ.get("ACC_WEBGUI_PUSH_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        body = {
            "platform": device.get("platform"),
            "token": device.get("push_token"),
            "kind": kind,
            "count": count,
            "instance": os.environ.get("ACC_WEBGUI_MOBILE_INSTANCE", "").strip(),
        }
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS_S)):
            if delay:
                await asyncio.sleep(delay)
            try:
                status = await _post(url, body, headers)
            except Exception as exc:  # noqa: BLE001 -- retried, then logged
                status, error = 0, exc
            else:
                error = None
            if 200 <= status < 300:
                return
            if status == 410:
                logger.info("mobile push: gateway says device %s is gone; removing it",
                            device.get("device_id"))
                self.store.forget_token(str(device.get("push_token", "")))
                return
            logger.debug("mobile push: attempt %d to %s failed (status=%s, error=%s)",
                         attempt + 1, device.get("device_id"), status, error)
        logger.warning("mobile push: could not notify device %s", device.get("device_id"))
