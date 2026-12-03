# 20261122-mobile-api — tasks

Vault proposal 064 Phase 1, slice 1 (read paths + ownership).

## 1. Ownership
- [x] `prompt_in` carries `requested_by` when the task names one
- [x] `sessions.get()`

## 2. Router
- [x] `acc/webgui/routes_mobile.py`: `instance`, `sessions`, `sessions/{id}?after=`
- [x] mounted only with `ACC_WEBGUI_MOBILE`; documented in `docs/webgui.md`

## 3. Tests
- [x] `tests/test_webgui_mobile.py` (8): off by default, 401 without auth, only mine, cursor, 404 for someone else's, owner stamped by the agent
- [x] webgui / sessions / tracelog / attribution / continuity suites green

## 4. Next slices
- [x] `POST /api/m/sessions` (server-named session) and `POST /api/m/sessions/{id}/turn` (owner-checked); 202 + task handle, reply collected in the background (`TURN_TIMEOUT_S` 3600)
- [x] `GET /api/m/tasks/{id}`: running / completed / refused / expired / failed; only the sender may poll
- [x] tests (8 more, 16 total): 202 at once, handle resolves, blocked → refused, continue my session, 404 writing into someone else's, viewer 403, unknown collective 404, foreign handle 404
- [x] ~~`POST /api/m/sessions/{id}/resume`~~: dropped, because replay does not follow `resumed_from` and an in-place turn already continues
- [x] `GET /api/m/events?after=&wait=`: per-user long poll, cursor-resumable, 500-event ring with `reset`; `task.progress` and `task.done`
- [x] tests (7 more, 23 total): auth, progress then done, isolation, wake on event, empty wait, wait cap, reset
- [x] `GET /api/m/decisions` (rows on my own work) and `POST /api/m/decisions/{id}` (approve / reject / answer via `oversight_decision`)
- [x] `ObserverHub.add_snapshot_listener`; `DecisionWatcher` → `decision.raised` / `decision.settled`
- [x] tests (9 more, 32 total): only mine, publishes what the WebGUI publishes, answer travels, 404 for someone else's or the wrong collective, 422 publishes nothing, viewer 403, raised then settled to the requester only, vanished row, hub listener survives a raising listener
- [x] delegated decisions (slice 7): rows whose latest delegation names me or my tier, with `relation`, `delegated_to` / `delegated_by`; an operator decides them, or hands one on (`DELEGATE`, as `acc-cli oversight delegate`)
- [x] stream: `decision.raised` to the new delegate, `decision.delegated` / `decision.settled` to everyone who had the row; a tier delegation pushes to the phones registered at that tier (device records its tier)
- [x] tests (9 more, 68 total), each guard checked by removing it
- [x] `POST/GET/DELETE /api/m/devices`: owner-bound, token never echoed, one token one person, 10 per person, persistent 0600 file
- [x] `mobile_push.Notifier`: content-free notice to `ACC_WEBGUI_PUSH_URL` on `decision.raised`, 410 removes, two retries, off when unset
- [x] tests (15 more, 47 total)
- [x] acc-mobile `relay/`: the push gateway (APNs/FCM) behind this contract, on acc-mobile branch `feat/push-gateway` (cdc47ab), checked end to end against `Notifier`
- [x] mobile token scope + DPoP: `POST /api/m/token` pairs a device with its key (RFC 7638 `cnf.jkt`), 1 h HS256 token under its own issuer, refreshed with itself up to 30 days from sign-in; every call checks the proof (method, path, `ath`, ±60 s, single-use `jti`) and that the device is still paired
- [x] biometric step-up: approving HIGH / CRITICAL / UNACCEPTABLE from a paired phone needs `ACC-Step-Up`, signed by the biometric-gated key over `{oversight_id, decision, answer}`; reject and lower risks do not
- [x] `approver_device` on the published decision; `approver_id` stays `webgui:<user>`
- [x] tests (12 more, 59 total), each guard checked by removing it
- [ ] key attestation (App Attest / Play Integrity) so the step-up key is known to be biometric-gated
- [ ] decide TUI ↔ WebGUI identity link (064 G1)
- [ ] bb3: Route + Keycloak + `ACC_WEBGUI_MOBILE=1`; `curl` lists only the caller's sessions
