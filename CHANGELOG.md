# Changelog

All notable changes to the **`flg77/acc`** runtime are recorded here.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning per [SemVer](https://semver.org/spec/v2.0.0.html).

Tracked since proposal 003 (ACC TUI usability hardening,
2026-05-13) — earlier changes are reconstructable from
`git log` but not back-filled into this file.

## [Unreleased]

## [0.32.1] — 2026-12-03

**Fix: the web GUI image starts.** A patch release so the 0.32 web GUI can run; nothing else changes.

### Fixed

- **The web GUI image starts again.** The 0.31.0 and 0.32.0 `acc-webgui` containers crash-looped at startup with `No module named 'jwt'`. The app imports the mobile API when it is assembled, the mobile API's `mobile_auth` imports PyJWT, and `Containerfile.webgui` installs its own short dependency list, which did not have it. Leaving the mobile API off did not help: the import comes before the switch is read. PyJWT is on the list now. The image build also ends by importing every `acc.webgui` module as the runtime user, so a dependency the list misses fails the build instead of the container, and a unit test checks the list against the package's module-level imports. The agent and TUI images were not affected. Found on lighthouse (2026-11-24) while moving it to the 0.31.0 images built on acc1, whose test gate passed: no step of that build starts an image.

## [0.32.0] — 2026-12-03

### Added
- **Signed AgentBOM** (proposal 066 step 1). `acc-pkg bom sign <bom>` writes `<bom>.sig` + `<bom>.bundle`; `acc-pkg bom verify` checks the signature first and fails on an unsigned or edited BOM (`--allow-unsigned` for development). `--key` / `--issuer` + `--subject` anchor the signer outside the file; without them `bom verify` warns that it trusted the signer the BOM names.
- **Signed attestations** (066 step 2). `acc-pkg attest <pkg> --type eval_pass|cat_abc_smoke|<uri> --predicate <json>` signs an in-toto statement about the package; `install` / `verify --attestation-bundle` (repeatable) verifies its signature against the policy's signer for that kind (new per-row `signer:`) and its subject digest against the package.
- **Production policy** `policy/enterprise-contract.prod.yaml` (066 step 3): no empty evidence, `require_signed_attestations: true`.
- **Packages in OCI registries** (066 step 5). `acc-pkg push <pkg> oci://<repo>:<tag>` pushes the package as an `application/vnd.acc.pkg.v1+tar` artifact with its signature and attestation bundles as referrers; `acc-pkg fetch` pulls them; `install` / `verify` accept `oci://<repo>@sha256:<digest>` (install refuses a tag) and `oci-layout://<dir>` for air-gapped media. Catalogs may list `oci_ref`; catalog installs then pull from the registry and still check `tarball_sha256`. Needs `oras` (`ACC_ORAS_BIN`).
- **Private Sigstore / Trusted Artifact Signer** (066 step 6). A catalog's `sigstore:` block (`fulcio_url`, `rekor_url`, `tuf_mirror`, `tuf_root`) reaches every keyless cosign call for that catalog; `acc-pkg trust init` runs `cosign initialize` into a TUF cache per mirror.
- **Rego policy** (066 step 8). `acc/pkg/data/conforma/acc_attestations.rego` holds the attestation rules for Conforma and `opa`; `install` / `verify --ec-engine rego` (or `ACC_EC_ENGINE=rego`) uses it, with the YAML policy as its rule data. A 15-case golden set gives the same violations from both engines.
- **CycloneDX export** (066 step 9). `acc-pkg bom export <bom> [--spec-version 1.5|1.6]` writes the AgentBOM as CycloneDX, with role models as `machine-learning-model` components for Trusted Profile Analyzer's `aibom` label.
- **Tekton template rewritten** (066 step 7). `gitops/tekton/pipelines/accpkg-build.yaml`: build, evals, keyless sign + attest, OCI push with the Chains type hint `PKG-ARTIFACT_OUTPUTS`, a production-policy gate, then optional AgentBOM signing, catalog listing and Conforma. Not yet run on a cluster.

### Changed
- `gitops/tekton/pipelines/accpkg-build.yaml` no longer has a `publish` task; listing in a catalog is the optional `catalog` task after the gate, and the pipeline now needs an image with acc-pkg, cosign, oras and opa (or ec) plus an `eval-script` that writes the eval and smoke predicates.

### Fixed
- `allow_empty_attestation_bundle: true` now accepts an install with no attestations; before, the missing-required rule still failed it, so the flag had no effect.
- Keypair attestations are verified from the DSSE envelope with `--key`: cosign 2.4 verifies a keypair attestation **bundle** against the public key embedded in it, which accepts any signer.

## [0.31.0] — 2026-11-24

**WebGUI look** — the WebGUI takes the Summit Connect deck's visual style by default: dark grid canvas, Red Hat red, glowing panels, mono table heads, the section's question as an eyebrow. **Settings → Appearance** picks a colour palette (five presets or custom) and light / dark / system — each person's own, kept in their browser — and the corporate logo for the masthead. On OpenShift the server keeps the logo for everyone in a ConfigMap the ACC operator creates and grants (`ACC_WEBGUI_BRANDING_CONFIGMAP`; standalone: `ACC_WEBGUI_BRANDING_DIR`), changed by operators only from that page; without either it stays per browser. See `docs/webgui.md`.

**Upgrade notes (read before upgrading):**
- **Callers of the OpenAI-compatible endpoint get their own memory and the requester ceiling.** A request now runs as its API key's principal (`compat:<subject>`) instead of as the web GUI's own account. For a key that is already in use this means: what it did before the upgrade is no longer recalled, and a conversation named with `X-ACC-Session` before the upgrade starts again (earlier episodes and turns stay in the operator's `tui` scope and are not moved). It no longer reads the operator's memory or another key's. Proposals and tool calls above MEDIUM risk are refused instead of queued or run. The same holds for a specialist the assistant hands the request to: its turn used to run unattributed, with its role's grants as the only limit, and now runs in the key's memory and under the key's ceiling, so a specialist's tool call above MEDIUM is refused when the hand-off came from a compat request. An `auth: oauth` MCP needs a connection for `compat:<subject>` (`acc-cli oauth connect <provider> --for compat:<subject>`). Nothing to configure; eval mode, the response shape and the poll route are unchanged.
- The WebGUI now opens dark regardless of the OS setting; Settings → Appearance → "Follow the system" restores the old behaviour.
- The shared logo on OpenShift needs the ACC operator with WebGUI branding (acc-spearhead-operator, `<corpus>-webgui-branding` ConfigMap + grant + `ACC_WEBGUI_BRANDING_CONFIGMAP`). With an older operator the Appearance page says so and keeps the logo per browser.

### Added

- **Eval mode on the OpenAI-compatible endpoint.** A request with `"acc": {"mode": "eval"}` runs the assistant's hand-off without a person and answers with the settled result (the assistant's review of the specialist's answer) instead of the first reply, which for a delegated task is the `[PROPOSE_ROUTE:…]` marker. Off by default: only key subjects listed in `ACC_COMPAT_EVAL_SUBJECTS` may ask, anyone else gets 403. In eval mode `route` and its refine rounds run; `spawn`, `infuse`, `lifecycle` and every other proposal are declined and recorded (`eval_declined`), with no oversight item and no plan card. A hand-off to a role no agent holds fails the request within seconds (424 `task_failed`). `usage` is summed over every turn, and an `acc` field says how ACC answered (turns, executed, declined, review rounds, `settled_by`). `wait_s` holds the request until the answer before the 202 handle, for harnesses that cannot poll; `run_id` gives each run its own memory scope. Requests that do not ask for eval mode are unchanged. See `docs/howto-openai-compat.md` section 7.
- **`TASK_COMPLETE` says where it stands in a delegated task**: `proposals_executed`, `proposals_declined` and `review_of`, each present only when it has something to say.

### Fixed

- **A pack-role agent serves its A2A agent card.** An agent whose role comes from a package boots DORMANT until the package lands, and the A2A server was only tried at boot, so it never started: on an RHOAI AI Hub corpus (bb3, 2026-11-10) five of six agents ran ACTIVE with no card for AgentOps. The heartbeat now starts the server on the first tick after the promotion (a pack role's self-promotion or a pool worker's ROLE_ASSIGN), once per process; a failed start is logged and does not stop the heartbeat.
- **A compat request runs as its API key's principal.** `_make_dispatch` received the key's attribution and did not pass it to the prompt channel, so the task of an ordinary request (one that did not ask for eval mode) carried the principal of the web GUI server process: on a host an operator, with ceiling CRITICAL and the pooled memory scope `tui`. Every key shared one memory with every other key and with the operator at the TUI, a key could replay another key's or the operator's thread by naming its session id, a key's episodes could be distilled into the notes the operator's prompts read, and no key was held to the requester ceiling (D-014). The task now carries `requested_by: compat:<subject>`, `requester_source: compat_endpoint`, `requester_tier: requester` and `requester_ceiling: MEDIUM`, as `Caller.attribution()` and `docs/howto-openai-compat.md` always said. Its memory scope is `compat_endpoint@compat:<subject>`, isolated per key and never distilled. Episodes, the trace's `user.id`, oversight rows and the work board name the key. A hand-off of a compat task carries the key's principal to the specialist's turn and to the review turn in every operating mode (it did so only in eval mode), whether the hand-off ran at once, was approved from the queue, was confirmed in a plan card or waited for its role to be spawned. Hand-offs of every other surface are unchanged. See the upgrade note. OpenSpec `20261113-compat-key-attribution`.
- **A specialist's notes for the assistant stay in the scope of the task.** A `[NOTE_FOR_ASSISTANT: …]` line in a specialist's answer is sent to the assistant as a lesson. The lesson carried the task's ceiling and always the scope `local`, so a note written during an eval run, or for a compat request's hand-off, was adopted into the assistant's notes for unattributed work and read into those prompts. The lesson now takes the scope of the task it was written for: the review turn of that hand-off reads it, and the assistant keeps it in the notes of that key or that eval run only. A hand-off that names no requester (TUI, Web GUI, Slack) is unattributed work, and its notes stay in `local` as before. OpenSpec `20261113-compat-key-attribution`.
- **Agents with `ACC_A2A_PORT` no longer crash without `aiohttp`.** The start guard caught only a failed import of `acc.a2a.server`, whose `aiohttp` import is lazy, so `build_app()` raised and ended the agent. It now probes `aiohttp.web` and, when it is missing, logs that the `a2a` extra isn't installed and runs without the A2A server. Found on bb3 with the operator's RHOAI AI Hub corpus (flg77/acc-spearhead-operator#54), which sets `ACC_A2A_PORT=8000` on every agent: every agent crash-looped.
- **The agent-core image installs the `a2a` extra** (`aiohttp`), so an AI Hub corpus's agents serve the A2A card AgentOps reads.
- **A gpt-oss reply no longer carries the model's reasoning in front of its answer.** gpt-oss writes its reasoning on the harmony `analysis` channel and its answer on `final`. `strip_control_tokens` in the openai-compatible backend kept every `<|message|>` segment whatever its channel, so `<|channel|>analysis<|message|>We will compute 17*3 = 51.<|end|><|start|>assistant<|channel|>final<|message|>51` came back as `We will compute 17*3 = 51.51`. The channel name now decides: an `analysis` message is dropped, and every other channel is kept (`commentary` carries the tool markers), as is text before the first control token. A reply with nothing but analysis still returns the analysis text, because an empty reply is shown downstream as a dump of the response dict. This changes the reply on every surface (TUI, web GUI, compat endpoint), not only in evals, and only for a reply that names an `analysis` channel. A JSON object on the `final` channel now parses as the model's object; behind the reasoning it arrived as text. Reproduced on a constructed reply, not yet on a captured one. OpenSpec `20261113-harmony-analysis-channel`.

## [0.30.1] — 2026-11-06

**Fix: the build gate no longer hangs on MLflow.** A patch release so the v0.30 images can be built on acc1.

**Upgrade notes:**
- None. A host configured through `evals.mlflow_tracking_uri` keeps logging to MLflow; the URI is no longer copied into `ACC_MLFLOW_TRACKING_URI` in the process environment.

### Fixed

- **The configured MLflow URI stays out of the environment (#606).** `mlflow_runs._configured_uri()` wrote `evals.mlflow_tracking_uri` into `os.environ`. In a test run that bypassed `monkeypatch`: after `test_the_profile_attaches_mlflow`, every golden-prompt save in the diagnostics tests called a real `http://mlflow:5000`, and in the acc1 build pod each one hung on connection retries until the pytest gate timed out. `mlflow_run()` now passes the resolved URI to `mlflow.set_tracking_uri`.

## [0.30.0] — 2026-10-30

**Chief of staff for the coding agents** — vault proposal 062. Claude Code, Codex and Cursor report their work to ACC through ACC's own MCP server and a session-end hook. The work board shows their items next to the collective's own, with the executor named on every item. The assistant gets a bounded view of that work and the agents' notes, so it can answer "who is on what" with item ids. Claude through Google Vertex AI is a model route.

**Upgrade notes:**
- New optional config: `llm.anthropic_provider` (`anthropic` by default, or `vertex`), `llm.vertex_project_id`, `llm.vertex_region`. `model_env` now always emits `ACC_ANTHROPIC_PROVIDER` for an anthropic `models.yaml` entry.
- The arbiter's heartbeat carries `external_work` (at most 50 rows). Older surfaces ignore it.
- The assistant's prompt gets a `## Coding agents` block only when a coding agent has reported something; `ACC_CODING_AGENTS_VIEW=0` switches it off.
- `acc-cli mcp serve` and `acc-cli ingest session` run on the host and need ACC's Redis and NATS there (the production compose publishes 6379 and 4222). See `docs/howto-coding-agents.md`.

### Added

- **Claude through Google Vertex AI (CS-07).** The `anthropic` backend takes `llm.anthropic_provider: vertex`, or `provider: vertex` on a `models.yaml` entry, plus a project and a region. It then reaches Claude on a Google Cloud project with application default credentials and sends no API key. Install the `vertex` extra or feature (`google-auth`). `acc-cli config check` no longer asks for `ANTHROPIC_API_KEY` on that route. See `docs/llm-backends.md`. OpenSpec `20261030-anthropic-vertex`.
- **The assistant sees the coding agents' work (CS-11).** For the `control` perception profile, each task's system prompt gets a bounded `## Coding agents (outside the collective)` block. It shows the open items (stale ones flagged), hand-overs with their brief, work finished in the last day, recent sessions and the latest notes, and tells the assistant to cite items by id. It is empty, and the prompt byte-identical, when nothing has been reported. `ACC_CODING_AGENTS_VIEW=0` switches it off. There are three golden prompts (`cos_*`). OpenSpec `20261030-chief-of-staff-view`.
- **ACC as an MCP server for coding agents (CS-02, CS-05).** `acc-cli mcp serve --executor <name>` serves nine tools over stdio: `register`, `board`, `claim`, `progress`, `handoff`, `complete`, `remember`, `recall` and `ask`. With them Claude Code, Codex or Cursor put their work on ACC's board, hand it to each other, leave notes the others can recall and ask ACC's assistant. Only the agent working on an item moves it. The server executes nothing, reads no file and refuses to start without ACC's Redis. `acc-cli ingest session`, run from each tool's session-end hook, writes one note per session (a digest, or a summary by a named local model; never the transcript) and closes items the session left running. See `docs/howto-coding-agents.md`. OpenSpec `20261030-acc-mcp-server`.
- **External coding agents on the work board (CS-03, CS-10).** An external work item — work Claude Code, Codex or Cursor does outside the collective — is stored beside the oversight queue (`acc/external_work.py`, Redis `acc:{cid}:ext_work:*`), rides the arbiter's heartbeat and updates by a new `EXTERNAL_WORK` signal. The board shows it as kind `external`, flags a RUNNING item with no progress for 24 h as stale, and gives it no cancel/retry/reassign. Every board item now names its `executor` (`acc:<role>` for the collective's own agents); external items also carry `repo` and the cost and tokens their agent reported. WebGUI Board: executor chip and filter. Nothing writes these items yet — ACC's MCP server (CS-02) will. OpenSpec `20261030-external-work-board`.
- **`acc-cli up | down | restart` and `acc-cli stack <verb>`** — `acc-cli` drives the container stack like `acc-deploy.sh` does. Each verb passes its arguments, in order, to the `acc-deploy.sh` the host's layout resolves (the same script `acc stack` runs), so `acc-cli up --webgui`, `acc-cli down -v` and `acc-cli stack rebuild` behave exactly as the script does. `acc-cli status` and `acc-cli logs` still report on the collective; the container views are `acc-cli stack status` and `acc-cli stack logs`.
- **`acc-deploy.sh` takes extra compose overlays and a build hook.** `ACC_COMPOSE_OVERLAYS` (comma-separated, shell or `.env`) layers more compose files on the production stack, before `podman-compose.local.yml`. `ACC_BUILD_HOOK` names a bash script run after `build` and `rebuild`, with `--no-cache` on rebuild, for an image such an overlay needs. A named file that is missing is an error. Unset, nothing changes.

## [0.29.0] — 2026-10-23

**Ask once, then get things done** — vault proposals 058–061. The assistant shows its plan, you confirm it once, and the work runs. Code execution runs in the OpenShell sandbox. A grant is given once, at the question. Every skill and MCP has a checksum.

**Upgrade notes (read before upgrading):**
- `shell_exec`, `python_exec` and `ssh_exec` **refuse without an OpenShell sandbox** (`ACC_SANDBOX_REQUIRED=1`). Provision one per agent (`deploy/openshell/`, or `spec.sandbox` on a cluster) and check with `acc doctor --check sandbox`.
- The default operating mode is **Ask once**.
- `ACC_SSH_HOST_ALLOWLIST` is now a seed list.
- stdio MCP servers see only the variables they declare.
- The capability digest check runs in `report` mode this release (`ACC_CAPABILITY_VERIFY=enforce` to refuse).
- See `docs/security/constraints.md` and the README's "Upgrading to Ask once".

**Grant once, enforced by the sandbox** (vault proposal 060, OpenSpec `20261018-grant-once-allowances`).

### Added

- **"Always allow" on the question.** A system-access call that no mission or grant answers is asked with *allow once / always allow for <role> / don't run it*. "Always allow" gives a standing grant in the operator's name; the next call is not asked. Deletions, CRITICAL calls and sending for the operator are still asked every time.
- **Host allowance list for `ssh_exec`.** A host is reached when it is local, on the seed list `ACC_SSH_HOST_ALLOWLIST`, granted once (`host:<name>[:<port>]`), or listed by the approved plan; otherwise the operator is asked. The adapter trusts only the dispatcher's decision, never the call's arguments.
- **Host grants in the OpenShell policy.** A host grant is added to the agent's sandbox with `openshell policy update --add-endpoint host:port --binary /usr/bin/ssh`, and removed on revoke. `acc-cli grants add|revoke|sync-sandbox`.

### Changed

- **`ssh_exec` runs inside the OpenShell sandbox** when the agent has one, and refuses when the sandbox is required and absent (as `shell_exec` does). `identity_file` is then a path inside the sandbox.

**The plan card: the assistant's plan is the mission** (vault proposal 059, OpenSpec `20261018-plan-card`).

### Added

- **Plan card under Ask once.** A reply's staffing proposals (infuse, spawn, route, lifecycle) are held in ONE card that shows the plan: each step's role, whether it is reused or installed, the packs and hosts. Installed roles that are not running are named on every install step. Approving it creates the mission and runs exactly what the card held; "just these steps" runs them once without a mission. A later proposal outside the plan raises one amendment card. Optional `[PROPOSE_PLAN:{json}]` marker; without it the plan is derived from the proposals.
- **The plan is recorded.** `PLAN_APPROVED`, `PLAN_AMENDED` and `PLAN_CLOSED` (with planned vs actual) in the tracelog session `mission-<id>`; `acc-cli mission show` prints them; `acc-cli mission patterns` lists lesson candidates across closed plans (proposals only).

**Every capability has a checksum** (vault proposal 061, OpenSpec `20261018-capability-digests`).

### Added

- **A sha256 per skill and MCP in the pack manifest.** Manifest schema v2: `acc-pkg build` stamps a tree digest on every `skills[]` and `mcps[]` entry, inside the signed manifest. The reader accepts v1 and v2, so v1 packs still install.
- **A built-in capability manifest**, `acc/pkg/data/builtin_capabilities.yaml`, for the skills and MCPs shipped in the image and the RPM (`python -m acc.pkg.builtin_capabilities --write` regenerates it after a skill or MCP edit; a test fails while it is stale). With `ACC_CAPABILITY_MANIFEST_PUBKEY` set, its detached cosign signature must verify.
- **Verify before load.** The skill and MCP registries check each tree against its recorded digest (pack manifest first, then the built-in one) before the adapter is imported. `ACC_CAPABILITY_VERIFY=report` (the default this release) logs a mismatch or a missing digest; `enforce` refuses the capability. The message names the capability, the expected and actual sha256, the source and what to do. `acc doctor --check capabilities` lists what `enforce` would refuse.
- **AgentBOM `spec.capabilities[]`** (name, kind, source, sha256; `spec.schema_version: 2`). `acc-pkg bom resolve <bom>` fills it from the installed packs and the built-in manifest; `acc-pkg bom verify <bom> --running` re-hashes every pinned capability on this host.
- **The role QA gate.** Posture rules PS-07 (a granted capability without a verified digest), PS-08 (exec or host access and the profile does not set `sandbox: required`) and PS-09 (`default_operating_mode` unset); `acc-cli posture scan --fail-on <level>` (default HIGH); `tests/test_role_profiles_posture.py` runs it at MEDIUM over the in-tree roles, the installed packs' roles and the collective presets.
- **`sandbox: required`** in a role profile (declarative; the runtime refusal stays `ACC_SANDBOX_REQUIRED`).

### Changed

- Every shipped role sets `default_operating_mode` (ASK_ONCE, the existing default, unless it already set one); the assistant sets `sandbox: required`; capacity_advisor's `max_mcp_risk_level` is MEDIUM, because `os_basics` grants it `web_fetch` (MEDIUM) and a LOW ceiling refused every call.

**Scoped stdio MCP environment, and one set of sandbox env names** (OpenSpec `20261019-scoped-mcp-env-and-sandbox-env-names`).

### Security

- **A stdio MCP server no longer inherits the agent's whole environment.** It starts with a non-secret base (PATH, HOME, locale, proxy, CA bundle, Windows essentials) plus the names its manifest declares in `env:`. LLM keys, Redis and NATS settings, and other servers' tokens no longer reach it. A server that relied on an undeclared variable must now declare it.

### Fixed

- **An empty value in a manifest's `env:` passes the agent's value through** (from the process env or the mounted secret). It used to overwrite it with an empty string, so `github_api` started without `GITHUB_PERSONAL_ACCESS_TOKEN` and `semantic_scholar` without `S2_API_KEY`.
- **The sandbox env names match the runner.** `acc config check` knows `ACC_SANDBOX_REQUIRED` and `ACC_OPENSHELL_BIN`; `OPENSHELL_BIN`, which nothing read, is gone. A sandbox *name* (what turns delegation on) now requires `OPENSHELL_GATEWAY`. `acc doctor` treats `ACC_SANDBOX_ENABLED=0` in the env file as off instead of reporting a missing gateway.

**Ask once, Phase 5: quieter over time, never by itself** (vault proposal 058, OpenSpec `20261015-ask-once-p5-standing-grants`).

### Added

- **Standing grants** (`acc-cli grants detect|accept|reject|list|revoke`). After repeated, consistent approvals (≥ 10 over ≥ 7 days, no refusal, never CRITICAL) a person may give a grant for exactly that role and target. Each call it answers is recorded as `policy:grant:<id>`. `acc.approval_patterns` still only proposes.
- **Agent-configuration posture scan** (`acc-cli posture scan [--sarif FILE]`, `doctor --check posture`), with rules PS-01 to PS-06: grants above a role's own ceiling, exec without a sandbox, unpinned agentset packages, a shell in the hook allowlist, the sandbox requirement off. A blocking finding withholds every mission and grant.

### Changed

- `evals.garak_probes` is a posture key: dropping a probe weakens the release gate.

**Ask once, Phase 4: the `edge-secure` profile** (vault proposal 058, OpenSpec `20261015-ask-once-p4-edge-secure`).

### Added

- **`profiles/edge_secure.yaml`:** guardrails that block (`compliance.owasp_enforce`, `cat_a_enforce`), the garak release gate, and requirements for the sandbox and MLflow. `compliance.owasp_enforce` and `evals.garak_gate` are posture: a browser can only propose them through oversight.
- **`evals:` configuration:** `mlflow_tracking_uri` (a profile attaches an edge host to MLflow), `promptfoo_enabled`, `promptfoo_interval_s`, `garak_gate`, `garak_probes`.
- **promptfoo on the golden prompts:** `acc-cli evals promptfoo-config` generates a config against the OpenAI-compatible endpoint. The `acc-promptfoo` container (`deploy/evals/`) runs it while the switch is on, and the switch sits in **WebGUI → Settings → Evals** (058 Q6).
- **Garak as a release gate:** `acc-cli evals garak-gate --report … --baseline …` exits 1 when a probe's pass rate drops past the tolerance or a probe was not run. The `acc-garak` one-shot container is included.

**Ask once, Phase 2: answer from anywhere** (vault proposal 058, OpenSpec `20261015-ask-once-p2-answer-anywhere`).

### Added

- **WebGUI → Work → Decisions:** what the agents are asking you, with each question's options as buttons (so the mission card is answered here too), and your missions with close / revoke / purge / restore (`POST /api/mission`).
- **`acc-cli ask "<task>"`:** give ACC a task from a plain command line and answer its questions inline. It ends with the answer, where the work is heading, and how often it asked.
- **Where the work is heading:** every `TASK_COMPLETE` carries `heading` (done, refused, waiting on you, mission, next). The TUI, the WebGUI and `acc-cli ask` show it under the answer.

**Ask once, Phase 3: the OpenShell sandbox is mandatory** (vault proposal 058, OpenSpec `20261015-ask-once-p3-sandbox-mandatory`, operator decision Q2).

**Upgrade note:** `shell_exec` and `python_exec` now **refuse** on an agent with no OpenShell sandbox (`ACC_SANDBOX_REQUIRED`, default on). `acc-cli doctor --check sandbox` says so. Provision one (`deploy/openshell/README.md`) before upgrading a deployment that runs code. Only on a developer's own box, `ACC_SANDBOX_REQUIRED=0` keeps local execution, and doctor reports that as drift.

### Changed

- **Confinement instead of consent.** An exec call that runs in the agent's sandbox is no longer a system-access question under AUTO and ASK_ONCE. CRITICAL calls, ASK_PERMISSIONS, the ceiling, role grants and destructive commands are asked as before.

### Added

- `deploy/openshell/`: Podman edge provisioning for the agents' sandboxes, with the workspace bind-mounted at `/workspace`, plus a compose overlay.

**Ask once, Phase 1: one question per thread** (vault proposal 058, OpenSpec `20261015-ask-once-p1-mission-grant`).

**Upgrade note:** the default operating mode is now **`ASK_ONCE`** ("Ask once") for roles and both prompt surfaces. A role that pins `default_operating_mode` keeps its value.

### Added

- **The mission card.** Under `ASK_ONCE`, the first system-access call of a thread asks one question: allow the mission, just this call, or don't run it. An allowed mission answers the thread's later in-scope calls (`AUTO_APPROVED`, approver `policy:mission:<id>`). That includes hand-offs, continuations and follow-up prompts in the same session. Still asked: CRITICAL calls, acting on your behalf, anything above the ceiling or outside the role's grants, and destructive calls that cannot be backed up. Budget: `ACC_MISSION_MAX_CALLS` (200), `ACC_MISSION_TTL_S` (8 h).
- **No `rm` without a backup.** Inside a mission, a `shell_exec` `rm` of workspace paths is copied to `.acc-quarantine/<mission>/` first, then runs. Closing the mission lists every backed-up item; `purge` is the final allowance, and `restore` puts them back.
- `acc-cli mission list|show|close|revoke|purge|restore`, and `/mission` in the TUI. Missions ride on the arbiter heartbeat; actions use `MISSION_CONTROL` on the oversight subjects.
- Outcome labels for every mode: Plan only, Ask me each step, Ask once, Ask per system call (AUTO), Ask before edits (ACCEPT_EDITS).

**Ask once, Phase 0: measure first** (vault proposal 058 K1, OpenSpec `20261015-ask-once-phase0-measure`). Nothing is loosened; this release counts what the next ones will reduce.

### Added

- **Every task reports how often it asked a person.** `TASK_COMPLETE.asks` = `{calls, asks, approved, rejected, expired, failed, refused, wait_s}` (`capability_dispatch.ask_stats`). It reaches `PromptResponse.asks`, the golden run record and the MLflow golden run (`golden.asks`, `asks.<name>`). Golden prompts can set `expects.asks_max`.
- **Five `getdone_*` golden prompts**: tasks that have to act (write, run, fix, bring in a role) rather than only answer.

### Fixed

- **A queued proposal no longer disappears.** Proposal rows have no deadline (operator decision 058 Q4). With Redis, a pending row expired after twice the gate timeout (about 10 minutes) and its payload after an hour, so a later approval did nothing. Proposal rows (`submit(deadline=False)`) are now kept with no TTL in a separate `oversight:open` set until decided, and `expire_timed_out()` skips them. Capability gates keep their timeout.
- **The WebGUI Prompt page offered `ACCEPT_ALL`**, which the agent does not know (it ran as AUTO), and not `ASK_PERMISSIONS`. It now lists exactly the four modes.
- **Golden prompts ran in AUTO whatever their `operating_mode` said.** `run_one` now sends it.

**Man pages for every command acc and acc-runtime ship** (#574).

### Added

- **Man pages for every shipped command.** `acc(1)`, `acc-cli(1)`, `acc-pkg(1)`, `acc-tui(1)`, `acc-webgui(1)`, `acc-agent(1)` and `acc-catalog(1)` ship in `acc-runtime`, and `acc-deploy(1)` ships with the host package. They are installed into `/usr/share/man/man1` and carried in the wheel's share tree (`man/man1`). The command sections of `acc-cli(1)` and `acc-pkg(1)` are generated from their parsers (`python -m tools.gen_man_pages`). The prose comes from `man/src/*.1.in`. `tests/test_man_pages.py` fails when a page is stale, or when the RPM ships a command that has no page.

## [0.28.0] — 2026-10-07

**The Kubernetes API group is `acc.ic3networks.com`** — OpenSpec `20261004-operator-release-split` OR-04, decision D-032. ACC is a community project and not a Red Hat product; the group `acc.redhat.io` said otherwise and is gone.

**Upgrade notes:** pair this runtime with **operator 0.3.0** (the first public line, from `flg77/acc-operator`). A CRD group cannot change in place, so on a cluster every `AgentCorpus`, `AgentCollective`, `AccCatalog` and `AccPackageInstall` is re-created once: export the CRs, uninstall operator 0.2.x and its CRDs, install 0.3.0, change `apiVersion` to `acc.ic3networks.com/v1alpha1` and re-apply. Pod labels and annotations follow (`acc.ic3networks.com/agent-role`, `…/collective-id`, `…/paused-replicas`); the Falco and Tetragon runtime-evidence rules in `regulatory_layer/runtime/` match the new label. Edge and checkout deployments are unchanged: nothing off a cluster reads the group.

### Added

- **The agent image is the source of roles, skills and MCP servers** — OpenSpec `20261004-operator-release-split` OR-14, decision D-033. Both `acc-agent-core` images bake `roles/` next to `skills/` and `mcps/` (the source-built one had only the latter two) and set `ACC_ROLES_ROOT` at it. `python3 -m acc.roles_index` prints what an image serves: runtime version, the three roots, every role with its version, CONTROL flag and source (in-tree or `<pack>@<version>`), the skill and MCP ids; the image builds bake it at `$ACC_ROLES_INDEX` (`/app/roles.index`, `/usr/share/acc/roles.index`), so a roles tree that does not parse fails the build. This is what the operator reads instead of embedding a copy of the trees; an operator up to 0.3 still mounts its ConfigMaps over the baked tree and nothing changes for it.
- **The GPU capacity advisor** (proposal 057, backlog 019 A1–A6, acc-spearhead#506).
  - Skills: `prometheus_query` (read-only PromQL), `gpu_capacity_estimate` (vLLM memory and KV-cache sizing, ported from ConfigIQ's aisimulate) and `ocp_model_control` (stop or start a KServe model). `ocp_model_control` declares the new `requires_oversight`: every call waits for a human decision, and it is refused where there is no oversight queue.
  - MCP manifests: `feast` and `aisimulators`.
  - Role-declared `wakeup_prefetch`: read-only reads run before a proactive wake-up's model turn.
  - The `capacity_advisor` role and `collectives/collective.capacity-advisor.yaml`, with the walkthrough in `docs/howto-gpu-capacity-advisor.md`.
  - The model-control reason annotation is `acc.ic3networks.com/model-control-reason`.
  - On a cluster, the `openai_compat` backend (`spec.llm.openaiCompat`), `spec.modelRegistry` and `agents[].model` come from the operator: [flg77/acc-spearhead-operator#33](https://github.com/flg77/acc-spearhead-operator/pull/33), in the release after 0.3.0. Edge and checkout deployments need nothing new.
- **Knowledge map and Conflicts** (RDF-07 on the named-graph store, #516). These are two more tabs in the Web GUI's Knowledge section and the TUI's Memory screen (`/api/knowledge/{cid}/map[?focus=<iri>]` and `/conflicts`).
  - **Knowledge map**: the store's graphs you may read (ceiling, size, source), the domain taxonomy as a tree, and any node's neighbourhood across the readable graphs.
  - **Conflicts**: one subject and predicate with different literal values in two different graphs. Both claims are shown with graph, ceiling and source, and neither is chosen. It ignores predicates that are multi-valued by design, compares values only within one language, and never counts one graph against itself, so the private and shared fact graphs (RDF-05) feed it as they arrive.
  - The policy is the same as the other views: the store binds the ceiling; a non-operator sees no provenance graph (Lineage and My contributions cover those, filtered by source) and no person; only an operator is told what sits above their ceiling.
- **`acc-cli memory export --okf <dir>`: the Memory view as an Obsidian vault** (RDF-07's third renderer). It writes one OKF concept per note, merged across the tiers it sits in, with ceiling, people (as a count) and dissent, plus role and tier pages linked with `[[wikilinks]]`, so Obsidian's graph clusters notes by role and by how far they travelled. The bundle is built from the same view as the TUI and Web GUI for whoever runs the command, so it holds only what they may see. It refuses a non-empty directory unless `--force` is given.
- **Knowledge in the TUI and the Web GUI: memory, learnings, lineage, my contributions** (RDF-07, OpenSpec `20260928-rdf-provenance-and-memory-views`). One view model (`acc/memory_views.py`) renders in two places: the Web GUI's new **Knowledge** section (`/api/knowledge/{cid}/memory|learnings|lineage/{note}|contributions`, plus `?format=jsonld` on a lineage) and the TUI's new **Memory** screen (on both profiles; in-process, or via `ACC_WEBGUI_URL`). The four views:
  - **Memory**: notes per tier (private · shared · hub), with ceiling, people and dissent.
  - **Learnings**: lessons, who adopted them, how many tasks used them, and how those tasks ended.
  - **Lineage**: one note's provenance from the PROV-O projection (`acc.lib.rdf.prov`), drawn with `reactflow` + `@dagrejs/dagre` and as a table; a tree in the TUI.
  - **My contributions**: counted in instances and tasks, never people.

  One visibility policy, applied before a response exists: an operator sees every note under their ceiling; anyone else only the notes they are a source of; what is hidden is not counted; a non-operator never sees who approved.
- **`acc/lib/rdf`** — RDF views of what ACC already records (RDF-01, OpenSpec `20261002-rdf-vocabulary-and-mapping`). One IRI scheme for collectives, lessons, tasks, agents, roles, domains, packages, BOMs and OKF concepts; one vocabulary (PROV-O, SKOS and Dublin Core reused, `acc:` only for the ceiling scale, scope, lesson and BOM); mappings for `Lesson`, a task's attribution, `AgentBOM` and OKF concepts, written as N-Triples, Turtle or JSON-LD from one set of triples. Pure Python, no dependencies, no store. Persons are pseudonymous: an HMAC under `ACC_RDF_PERSON_KEY`, a blank node without one. A fact with no ceiling is written as CRITICAL.
- **`acc-cli rdf vocab|context|convert {lesson,task,bom,okf} FILE`** and **`acc-cli lessons show <id> --as turtle|ntriples|jsonld`** — read-only, offline.
- **`rdf` extra** (`rdflib`), also in `dev`: the tests parse all three serialisations back and require the same graph.
- **The memory lifecycle as provenance** (RDF-03 Phase 2b, `acc/lib/rdf/prov.py`): a PROV-O projection of the refinement ledger — notes, proposals, every published and adopted copy, each approver with their tier, erasures, rollbacks, the tasks a lesson shaped — rebuilt from the ledger on demand, never a source of truth.
  - **`acc-cli memory lineage <note>`** — where a note came from and everywhere it went, across the collective and its hub; `--as turtle|ntriples|jsonld`, `--json`; refuses a note above the reader's ceiling and names approvers only to an operator. `--check` reports on the projection itself (notes something derives from that no ledger row explains).
  - **`acc-cli memory forget --person <p> --plan`** — read-only and operator-only: every note resting on that person and every copy derived from them, in every collective read — the cross-instance index HG-40.1 said was missing. `--apply` still does the erasing, per collective.
  - An erasure activity is never linked to a person in the graph, so the projection cannot become the index that re-identifies someone erased.
- **SKOS receptors — a hub-owned domain taxonomy** (RDF-02, OpenSpec `20261003-skos-receptors`). A receptor now hears its domain and everything narrower: a role listening for `lending` hears a lesson tagged `mortgage` (or its alias `home-loans`), a `mortgage` specialist is not sent `lending`. The vocabulary is a signed pack's `taxonomy/domains.yaml`, owned by the hub (operator decision 2026-10-03): a hub or standalone collective uses the pack named by `ACC_DOMAIN_TAXONOMY` and publishes it; an instance bound to a hub uses the hub's and never its own. With no taxonomy deployed, and for any term the taxonomy does not know, receptors match exactly as before. `acc-cli rdf taxonomy --file|--pack|--hub [--match RECEPTOR TAG]` checks one, prints it as SKOS and explains a match.
- **A knowledge store per collective — named graphs, one ceiling each** (RDF-04, OpenSpec `20261003-named-graph-store`). `acc/kg.py`: embedded Oxigraph (the `rdf` extra) at `ACC_KG_PATH/<collective>`. Every named graph carries one ceiling; a query runs over only the graphs at or below the reader's, imposed as its dataset so `FROM` / `GRAPH` cannot reach past it. Reads only: updates, `SERVICE` (egress) and unparseable queries are refused before they run. `infer` writes RDFS/SKOS closures into their own graph at the highest source ceiling. `acc-cli kg sync` rebuilds the provenance projection — split one graph per ceiling — and the hub taxonomy; `acc-cli kg graphs|query` read at the caller's ceiling (`--ceiling` narrows only). No agent reads or writes the store yet.

### Changed

- **`acc/api_group.py`** names the group once (`GROUP`, `VERSION`, `API_VERSION`, `API_PATH`, `label()`, `annotation()`); `role_crd_loader`, `deployment`, `lifecycle`, `lifecycle_broker`, `runtime_evidence_bridge`, `runtime_evidence_adapters` and `pkg/agent_bom` read it instead of carrying their own literal. The Go side names it in `api/v1alpha1/groupversion_info.go` of the operator; the two must agree release for release.
- The Falco rule and Tetragon tracing policy, the RHOAI sample collectives (`tools/mode_ab/rhoai/`), the Argo CD package sample and the operator docs use the new group.
- **The refinement ledger carries the memory lineage** (RDF-03 Phase 2a, OpenSpec `20261002-ledger-carries-the-lineage`). A queued publish proposal now writes a `propose` row (who proposed it, the oversight id, the episodes it rests on). `publish` / `hub_promote` rows record every approver with their tier, not only the last one — the two-approver hub gate's second approver was durable only in a Redis row that expires in a day — plus the oversight id, the source episodes, the source collective and whether the destination took the note. Hot-cache and shared-tier entries keep `source_ids`, so proposals built from them (`acc-cli memory propose`, the hub curator) name their episodes instead of `[]`.

### Removed

- **The `operator/` and `console-plugin/` trees and the two parity tests** (`tests/test_operator_crd_bundle_sync.py`, `tests/test_console_plugin_models_parity.py`) — OpenSpec `20261004-operator-release-split` OR-11. The operator is `flg77/acc-operator` (public) since OR-02; it embeds a pinned release of this runtime and runs the parity tests itself. `docs/operator.md` points at its documentation; the README's edge and RHOAI quick starts install it from its public bundle.

### Fixed

- **A knowledge-store query no longer panics on a thread pool.** pyoxigraph's query results are bound to the thread that made them, and the exception that ends iteration kept `KnowledgeStore.query`'s frame, and so the result, alive until the cycle collector ran, on whatever thread that was. The Web GUI serves from a thread pool. The result is now released before the function returns.
- **An erasure names the operator who ran it.** The `forget` ledger row now carries `approver` (`acc-cli memory forget --apply` stamps `resolve_operator_id()`), like every other ledger change. Per-note rows were considered and dropped: the row already lists the deleted, demoted and rebuilt note ids, and the provenance projection reads them.
- **A note's ceiling reaches the durable table.** LanceDB `memory_notes` gains a `ceiling` column, and `persist_notes` writes it. Existing tables are migrated with a blank value, which reads as CRITICAL (the note rule). Before, only the 6-hour Redis copy and the ledger carried the label. The Knowledge › Memory view now also lists private notes the hot cache no longer holds, under the same information rule, marked *from storage*.
- **`forget` was journalled before it ran.** An erasure the vector backend cannot perform was recorded as done, and a completed one named only the person. The row is now written after the work, only when it ran, with the episodes removed and the note ids deleted, demoted and rebuilt.

### Packaging

- **The public COPR channel is declared, and the install doc leads with it** (`20261004-public-release-channels`, Phase 2). `packaging/rpm/copr-project.sh` declares the project `flg77/acc` (EL9, EL10 and Fedora chroots for x86_64 **and aarch64**, network on for `%install`, the `acc` package built from the public mirror's git through `.copr/Makefile`, the last five builds kept) and creates or updates it with `copr-cli` from that declaration; `status` reads COPR's public API without a token. `docs/INSTALL.md` now starts the RPM section with `dnf copr enable flg77/acc && dnf install acc`, then the Release's files for a host without a repository, and keeps the Satellite and the acc1 mirror under *inside the lab*. The project itself is created by the operator (the API token is theirs), and its first build needs a mirror tag that carries `.copr/Makefile`.
- **The release pipelines build on `acc-build`, a dedicated host, not on lighthouse** (`20261004-public-release-channels`, Phase 3). `BUILD_HOST` defaults to `acc-build` and `BUILD_ROOT` to `/srv/acc-build` in `release-pipeline.sh`, `build-images.sh` and `build-agent-rpm.sh`; the standalone signing key's keyring defaults to `/srv/acc-build/.acc-rpm-gpg` in `sign-rpms-standalone.sh`. New `packaging/build-host/`: the `acc-build-host` Ansible role in lab-gitops' CRUD-role standard (mock chroots for EL9/EL10/Fedora on x86_64 and aarch64 under qemu, rootless podman, the build user, the keyring created empty, the operator's ssh keys; status / provision / smoke / teardown with the standard guards, and a teardown that refuses to destroy the key), `verify-build-host.sh` as its smoke and the hand-run check, and `HOWTO.md`: the VM, the role, moving the key through one ssh pipe with its fingerprint checked against the channel's served key, the proof, and retiring lighthouse only after it. lighthouse serves models and builds nothing.
- **One tag, both channels: the public leg of the release routine** (`20261004-public-release-channels`, Phase 4). `packaging/rpm/release-copr.sh <tag>` builds the release in the public COPR project from the **mirror's** tag — it refuses until the promote has put the tag there — and waits; `packaging/rpm/release-github.sh <tag>` creates the GitHub Release on the mirror from what COPR built (the SRPM and RPMs per chroot, each checked to carry the version; never rebuilt locally), the operator's install and OLM manifests rendered from the tag's tree, `SHA256SUMS` with a keyless cosign signature, and the CHANGELOG section at the tag as the notes (`packaging/rpm/changelog_notes.py`; a version without a section is refused). `release-pipeline.sh <tag> --public` runs the Satellite leg, then both; `--dry-run` narrates all three. The promote stays a deliberate operator step in between.
- **A bootable edge image, and `acc-cli doctor` says whether a host is current** (`20261004-public-release-channels`, Phase 6). `container/Containerfile.bootc` builds `quay.io/flg77/acc_images:acc-bootc-<version>`: a Fedora bootc base (or CentOS bootc with `ACC_REPO_FAMILY=epel`) with the released `acc` RPM from the public COPR channel (or a yum repository URL, for the lab mirror), `deploy_mode: edge` set through `acc-cli config set`, the `acc-stack` unit enabled, no secrets, an optional feature profile, and optional bootc *logically bound images* for the stack's containers; `packaging/images/build-images.sh --with-bootc` builds and verifies it. An edge node does `bootc switch` once and `bootc upgrade` per release (`docs/howto-edge.md`, Option D). `acc-cli doctor` grows a `channel` row: *current* / *behind* (DRIFTED, names the newer release, never fails the command) / *installed by file, no channel* / *not a packaged install* / *image mode*; it reads dnf's metadata cache unless `--probe` is passed, which refreshes it or, on a bootc host, runs `bootc upgrade --check`.
- **The SRPM is self-contained, so COPR and mock can rebuild it** (`20261004-public-release-channels`, Phase 1). `packaging/rpm/build.sh --srpm-only` pins the version globals into the spec copy that goes into the SRPM (an unpinned spec yields `0.0.0-0.unpinned`, which sorts below every release); the spec picks `python3.12` on RHEL 9 and `python3` elsewhere from `%{?rhel}` at build time and reads the venv's `pythonX.Y` inside `%install` instead of a parse-time `%(...)`. New: `.copr/Makefile` (COPR's `make srpm` entry point), `packaging/rpm/mock-matrix.sh` (rebuild the SRPM in every EL/Fedora × x86_64/aarch64 chroot with the release pipeline's artefact checks), and a COPR section in `packaging/rpm/README.md` with the network-vs-vendored-wheels trade-off. No change to what the package installs.
- The operator half of `20261004-public-release-channels` (Phase 5: the OLM release path, the ConsolePlugin CR created by the manager, the RBAC markers as the role) was written against the `operator/` tree that left this repository with OR-11; it is re-targeted at `flg77/acc-operator` and recorded in the plan's tasks.

## [0.27.1] — 2026-10-05

**Pool workers are promoted, and only pool workers.** Found by the first live dormant pool.

### Fixed

- **A pool worker now stays `DORMANT` until it is promoted.** The heartbeat loop flipped every agent to `ACTIVE`, pool workers included, so the arbiter's reconcile never saw a free worker and every spawn went unmet.
- **An agent that already holds a role is never reassigned.** The reconcile treated any agent reporting `DORMANT` as a free worker, and signed a `ROLE_ASSIGN` for the running coding agent. A free worker is now one whose role is `dormant`.
- **Workers read the verify key the docs tell you to set.** `ACC_ARBITER_VERIFY_KEY` lands in `security.arbiter_verify_key`, which the role-assign check never read, so every worker configured as `docs/worker_pool_setup.md` describes rejected its assignment ("verify_key not configured"). Pool promotion from that variable had never worked. This fix ships only together with the two above: on its own it would have let the arbiter reassign a dozing agent.

## [0.27.0] — 2026-10-04

**The assistant can bring a specialist up, hand it the task, and review its answer — without an operator re-prompt.** OpenSpec `20261003-assistant-orchestrated-infusion`.

### Fixed

- **A hand-off now delivers the work.** A `PROPOSE_ROUTE` hand-off carried no content field, so the receiving agent dropped it as an empty task: no hand-off had ever been worked on. The route now carries the assistant's brief and the operator's original request.
- **A spawn the arbiter cannot do is reported, not swallowed.** Without `ACC_ARBITER_SIGNING_KEY` the arbiter returned silently and the assistant routed the task to a role no agent held. It now reports the refusal on the task that asked, and the Prompt pane and work board name the missing key.

### Added

- **Container lifecycle for specialists (`PROPOSE_LIFECYCLE`).** The assistant may `scale` (or `start`), `stop`, `pause` and `resume` specialist workers. It decides; it never executes: the arbiter signs each approved request, and a lifecycle broker (`acc-lifecycle-broker`, `python -m acc.lifecycle_broker`) carries it out. The broker accepts a closed vocabulary, touches only the collective's pool workers, never the control plane, refuses busy workers, and is rate-limited and replay-guarded. On podman, `scale` starts a pre-created stopped pool worker; it never creates a container. One proposal kind per action in the dispatch table: AUTO runs all, ACCEPT_EDITS runs pause and resume, ASK_PERMISSIONS asks for every one. A new NATS identity, `lifecycle_broker`.
- **Spawn, then hand over.** A route to a role that the same reply spawns waits until the role reports ACTIVE, then goes out through its own execute-or-queue path, so the operator no longer has to say "confirmed". If no worker is free, one is started; if the role cannot come up (no signing key, a refused scale, the deadline), the hand-off is dropped and the thread says why.
- **The review turn.** A specialist's answer comes back to the assistant that handed it the task, framed as untrusted input. The assistant ends with `[REVIEW:accept]`, `[REVIEW:refine:<critique>]` (back to the specialist, at most `ACC_REVIEW_MAX_ROUNDS`, default 2) or `[REVIEW:escalate:<why>]` (a console decision with evidence). Specialists can leave `[NOTE_FOR_ASSISTANT: …]` notes, delivered to the assistant as lessons.
- **Memory that belongs to the role.** A promoted pool worker remembers into `lancedb/roles/<role>` on the shared volume, so a role keeps its memory across stop, start and re-infusion (`ACC_ROLE_MEMORY=0` turns it off). Who may read a memory is unchanged.
- **Cluster parity.** The broker's Kubernetes runtime patches only `spec.agents[].replicas` of its own AgentCollective (pause and resume keep the count in an annotation; control roles and KEDA-scaled collectives are refused). The operator's new `AgentCollective.spec.lifecycle` runs it with a Role limited to `get` and `patch` on that one object (requires operator 0.2.29).

### Changed

- Heartbeats carry `tasks_in_flight` and `last_task_done_ts`.
- Synthesized pool workers mount `/workspace` and the read-only docs, and the synthesize CLI's default image follows `ACC_VERSION`.

### Operators

- **Spawns need the arbiter keypair and a dormant pool.** `ACC_ARBITER_SIGNING_KEY` (arbiter) and `ACC_ARBITER_VERIFY_KEY` (every agent and the broker), plus a pool from `./acc-deploy.sh apply <spec with worker_pool: N>`. Leave spare pool workers stopped for `scale` to start.
- **The podman broker is not wired into `acc-deploy.sh` yet.** It needs the rootless podman API socket; whether it runs as a compose service or a host process is still an operator decision.

## [0.26.4] — 2026-10-03

**The assistant answers how-to questions from the docs, and no longer acts on markers it is only explaining.**

### Security

- **A marker the assistant writes to *explain* the syntax no longer executes.** Explaining how to promote a role, the assistant wrote `` `[PROPOSE_SPAWN:role:cluster:reason]` ``; the backtick tolerance made it a live marker and AUTO spawned a role named `role`. SPAWN, ROUTE and ROLE_UPDATE markers whose fields are template tokens (`role`, `cluster`, `reason`, `<…>`) are now dropped at parse time, as INFUSE placeholders already were.
- **Markers inside fenced code blocks are ignored.** A fence is how the assistant shows an example, and an example with realistic values passes the placeholder check. Inline single-backtick markers still count; ROLE_GAP findings, which never auto-execute, still parse inside fences.
- **The hallucinated-role check runs again.** `validate_marker` read an attribute parsed proposals never carry, so it passed every spawn, route and role update; it now reads the role from the proposal's parameters.

### Fixed

- **The assistant's answer uses what its tools returned.** It opts into `tool_result_turn`; before, its reply was final before any `[SKILL: …]` ran.
- **The docs the assistant cites are readable.** `docs/` is mounted read-only at `/workspace/docs` for the assistant in the production compose, so `fs_read` resolves them; the role reads the relevant doc before a how-to, quotes commands exactly, and now points at `docs/acc-pkg.md` and `docs/howto-role-infusion.md` for packaging.
- **The model sees each skill's arguments.** The Available skills block lists them (`(args: root*, pattern, …)`, required starred) instead of only the purpose, so calls stop failing schema validation on guessed names.
- **`find_files` accepts `max_depth`,** the depth bound its description already promised.

### Operators

- **Base-stack agents need `ACC_LLM_CONTEXT_WINDOW` in `.env`.** `models.yaml` `context_window` reaches only agents synthesized from a collective; without the variable the compose-file agents budget at the 8192 default and drop conversation history. Set it to the window your endpoint serves (200000 for the Anthropic API) when every base agent uses that endpoint.

## [0.26.3] — 2026-10-03

**The Mode 1 / Mode 2 A/B harness builds plugin backends through the plugin seam.**

### Changed

- **`tools/mode_ab/` resolves every non-built-in backend through `acc.backends.plugins`**, the same way a role does: the plugin must be installed (an `acc.llm_backends` entry point) and named in `ACC_LLM_BACKEND_PLUGINS`, and the seam's refusals apply. The harness no longer puts a plugin's source directory on `sys.path`, so an arm works with any installed backend plugin and the tool carries no path into a particular one. An arm names its plugin as `backend: <plugin name>`.

## [0.26.2] — 2026-10-03

**A message to an agent proves who sent it (PA-09, B1)** — OpenSpec `20260923-lessons-that-travel` Phase 10.

### Security

- **An `AGENT_MESSAGE` must be signed by an identity that may send one.** A follow-up message becomes a task that runs at the `attribution` the message carries — tier and ceiling — and nothing checked who wrote that block: any process that could publish to an inbox could name any requester at any ceiling. `acc-cli msg send` now signs the whole envelope with the operator's NKey seed (`security.nkey`, as `tui`), and the receiving agent verifies it against `public_keys.json` before delivering. The signer must be `arbiter` or `tui`, the identities the NKey matrix lets publish to an inbox. A message that is unsigned, altered after signing (a raised ceiling) or signed by a worker is dropped with a receipt reading `sender not proven: …`, steer and follow-up alike. **Upgrade note:** with a key set distributed, operators must send from a host that holds the `tui` seed, or their messages are dropped; with no key set, messages are accepted as before.

## [0.26.1] — 2026-10-02

**A terse answer no longer blocks the task** — found on bb3 by the v0.26.0 rollout check (#513).

**Upgrade notes:** no configuration change.

### Fixed

- **A reply that is valid JSON but not an object is text.** gpt-oss-120b answered "What is 17 multiplied by 24?" with a bare `408`. The OpenAI-compatible backend parsed it as JSON, called `.setdefault` on the resulting `int`, and the `AttributeError` ended the task blocked with an empty reply, on every MaaS-backed role. Present well before v0.25.2. Only a JSON object is now the model's own dict; a number, string, list, `true`, `false` or `null` takes the plain-text shape (`content` + `usage`). The Ollama backend had the same gap and returned the non-dict to its caller; it now returns `text`. The Anthropic and vLLM backends already guarded this.

### Added

- **`tools/mode_ab/`** — the M1-04 Mode 1 / Mode 2 A/B: a runner (`run`, `summarize`, `export-golden`, `compare-e2e`), 30 prompts with a consequence field, golden files for `acc-cli e2e run`, two example collectives (`collectives/collective.mode1.yaml`, `collective.mode2.yaml`), RHOAI CRs, skill/MCP trace probes and an OTel collector config that authenticates to MLflow with client credentials (#492).

### Documentation

- D-029 and the architecture and manual notes on loading roles from `ACC_ROLES_ROOT` on a cluster (#496).

## [0.26.0] — 2026-10-02

**Credentials are set from the web GUI (UX-07, F3 Phase 3)** — OpenSpec `20260926-secrets-from-kubernetes-and-a-live-broker`.

**Upgrade notes:** on the edge the production compose now mounts a new named volume, `acc-secrets`, and switches every agent to `ACC_SECRET_SOURCE=mounted`; the volume starts empty, so every credential keeps coming from `.env` until one is written. On a cluster the grant arrives with operator 0.2.28 and only for a corpus that sets both `spec.secretMount` and `spec.webgui`.

### Added

- **Settings → Credentials** in the web GUI: an operator introduces or replaces a credential by name in a masked field, and it lands in the secret source the agents read on every call. Write-only by design — the page lists names, the models that use each one, and how many agents see it in their mount (agents now report the names, never values, in their heartbeat); no route returns a value, the log line names the person and the credential, and the body is parsed by hand so a refused write never echoes its input. On the edge the value is a file in the shared `acc-secrets` volume, renamed into place so an agent never reads half of one; on a cluster it is one merge `PATCH` of the Secret `spec.secretMount` names.
- **Operator 0.2.28:** the UI Role gains `patch` on that one Secret (`resourceNames`, no `get`) when the corpus has both a secret mount and a web GUI, and the web GUI is told its name (`ACC_SECRET_WRITE_SECRET`). The operator itself now holds `patch` on Secrets, because RBAC lets it grant nothing it does not hold; it never patches one. The TUI shares the UI ServiceAccount and so holds the grant too, with no surface that uses it.

## [0.25.2] — 2026-09-28

**On a cluster the AgentCollective names the model, not the image's example registry** — found on bb3, 2026-09-28, right after v0.25.1 made in-tree roles boot there (#497).

**Upgrade notes:** no configuration change. Under the ACC operator an agent now runs on the model its `AgentCollective` gives it (`spec.llm`, or `agents[].extraEnv`), not on the `role_models` of the example registry the image bakes; a deployment that wants a registry on a cluster names it with `ACC_MODELS_PATH`. Edge and checkout deployments are unchanged.

### Fixed

- **An in-tree role under the operator ran on a model the cluster has no key for.** The agent image bakes `models.yaml.example` as `/app/models.yaml` (IN-11e), and with no `ACC_MODELS_PATH` the registry resolves to it. Its `role_models` maps the CONTROL and in-tree roles (the analyst to `maas-qwen3-14b`), and `apply_role_model_env` assigned that mapping over the operator's per-agent `extraEnv` at boot — so bb3's analyst, configured for `gpt-oss-120b` with its key, called `qwen3-14b` with none and got a 401. Pack roles are not in the map, which is why workshops worked. Under the operator (`ACC_CORPUS_NAME`) a registry now decides a model only when the deployment names one (`ACC_MODELS_PATH`); otherwise the CR — `spec.llm` plus `agents[].extraEnv` — does. One rule, `acc.models.role_models_apply`, guards all three places that read `role_models` on the model path: the boot overlay, the post-promotion rebind (DORMANT → ACTIVE, `ROLE_ASSIGN`) and the failover chain. Edge and checkout deployments are unchanged.

## [0.25.1] — 2026-09-27

**Roles load from `ACC_ROLES_ROOT` on a cluster** — found on bb3, 2026-09-27 (PB-13 Part D; #493). On the operator path every role not served by an installed pack — the CONTROL roles included — booted DORMANT and never answered; only pack roles ever came up.

**Upgrade notes:** no configuration change. On a cluster, roll the agents onto the 0.25.1 image; an in-tree role then logs `role_store: loaded role from roles/ dir` instead of `booting DORMANT to await its pack`. Edge deployments (roles mounted at `/app/roles`) behave as before.

### Fixed

- **On the operator path every role not served by an installed pack booted DORMANT and never answered — the CONTROL roles included.** The operator delivers the roles tree at `/etc/acc/roles` and sets `ACC_ROLES_ROOT`; the agent image has no `/app/roles`. Every role lookup in the agent honoured `ACC_ROLES_ROOT` except the one that decides whether the agent boots: `RoleStore` was built with its cwd-relative default (`roles`), found nothing, fell back to the generic default, and the pack-role gate put the agent to sleep "to await its pack" — for a role no pack serves. Only pack roles (such as a workshop's) ever came up, which is why it went unseen. The agent now passes `resolve_manifest_root("ACC_ROLES_ROOT", "roles")` to `RoleStore`; on the edge (roles mounted at `/app/roles`, no `ACC_ROLES_ROOT`) nothing changes.

## [0.25.0] — 2026-09-26

**Secrets from a mounted Kubernetes Secret, the OAuth broker on the call path, and image support declared per model** — F3 (#488, #489; OpenSpec `20260926-secrets-from-kubernetes-and-a-live-broker`) and F2b (#490). ACC supports OpenBao/Vault and for now uses Kubernetes Secrets: the operator mounts one Secret into every agent, and the runtime reads credentials from it at call time, so a rotated key is used without a restart. The OAuth broker finally has a caller. And a text-only model behind a gateway no longer receives an image it cannot read — found live on lighthouse the day v0.24.0 shipped.

**Upgrade notes:** operator **0.2.28** carries `spec.secretMount` and the corrected NATS permission matrix (NKey-enforced clusters were denying the v0.22.0 subjects). An `openai_compat` model now receives images only when `models.yaml` declares `accepts_images: true`; an `auth: oauth` MCP now refuses instead of calling unauthenticated — connect with `acc-cli oauth connect`.

### Added

- **`acc/secret_source.py`** — where a credential is read from, at the moment it is used. `env` stays the default; `ACC_SECRET_SOURCE=mounted` reads one file per name under `ACC_SECRET_DIR` (default `/var/run/acc/secrets`), a Kubernetes Secret mounted as a volume — which the kubelet rewrites when the Secret changes, so a rotated key is used on the next call without a restart. OpenBao/Vault reach a cluster the same way, through the External Secrets Operator or the Vault Secrets Operator. A name the mount lacks falls back to the environment.
- **Call paths read through it per call**: the openai-compatible backend, the MCP HTTP transports' `api_key_env` (no bearer is baked into the client any more), the egress broker, the sealed OAuth store's key and OAuth client secrets.
- **`acc-cli oauth connect|complete|status|disconnect`** — a person connects their own account for an `auth: oauth` MCP; they consent in the provider's screen, the PKCE verifier is sealed and single use, the refresh token is sealed per person.
- **`acc-cli doctor --check secrets`** — the source; BROKEN when a mounted directory is missing; and, said plainly, that a mounted Secret keeps a key out of the environment but not out of reach of a tool with filesystem access.
- **`AgentCorpus.spec.secretMount`** (`secretName`, optional `items`) — every agent gets the Secret read-only at `/var/run/acc/secrets`, one file per key, and `ACC_SECRET_SOURCE=mounted`, so the runtime reads credentials at call time and a rotated Secret is used on the next call without a restart. Mounted as a whole volume, never `subPath` (the kubelet does not refresh those); mode `0440`; required, so a declared Secret that is missing stops the pod rather than leaving it on the environment. OpenBao/Vault arrive through ESO or the Vault Secrets Operator. No new operator RBAC.

### Fixed

- **An `auth: oauth` MCP manifest went out unauthenticated.** The credential broker had no caller: the transport was built without a bearer resolver and the request carried no credential, silently. It now mints per request for the person whose task the call serves (tracked per call, so concurrent tasks never share a token), and refuses — naming `acc-cli oauth connect` — when that person has not connected.
- **`doctor --check key-names` reported a mounted key as missing** — it read the environment only.
- **The operator rendered an out-of-date NATS permission matrix.** Its vendored `nats_permissions.yaml` had not been re-copied since `20260923-lessons-that-travel` Phases 6, 8 and 9, so an NKey-enforced cluster denied the agent inbox, `route.request`, and the arbiter's `collective.reconcile` and `assistant.*` — the subjects that deliver steering, route requests and dispatch approved proposals.
- **An image sent to a text-only model behind a gateway was silently ignored.** F2 decided whether a turn may carry an image by the *backend* (`openai_compat` counted as multimodal). On lighthouse the `analyst` role runs `openai_compat` → the MaaS gateway → `gpt-oss-120b`, a text-only model: the image was delivered, forwarded, and the model answered "I'm unable to see the image" — the silent drop F2 exists to prevent, one layer past ACC's check. Models now declare `accepts_images` in `models.yaml`; it travels to the backend through the container env (`ACC_LLM_ACCEPTS_IMAGES`), the failover overlay and the `llm:` config, and survives a registry save. `openai_compat` sends an image only to a model declared `true` and otherwise refuses the turn **before any request**, naming the model and the field; `anthropic` sends unless declared `false`. The web GUI's compose-time warning now reflects the model's declaration, not the backend kind.

## [0.24.0] — 2026-09-26

**Decisions that wait and move, real usage on the compat endpoint, and images that reach the model** — three lanes merged 2026-09-26: G3 (#484, OpenSpec `20260925-decisions-that-wait-and-move`), F1 (#485, `20260829-openai-compat-server`) and F2 (#486, `20260830-attachment-delivery-path`). Each closes a gap where a shipped feature looked finished and was not: the decision panel's fields never reached the wire, the compat endpoint reported zero tokens for every request, and an uploaded image could not reach any model.

**Upgrade note:** `acc-webgui` now mounts the same `/logs` as the agents (`container/production/podman-compose.yml`) — the image store lives there. Recreate the web GUI container after the upgrade (`down` / `up --webgui`).

### Added

- **Defer a decision (`d`)** — 5 min, 15 min, 1 hour, or when the agent answers the question you asked about it. It is withheld from the pane until then and always comes back a minute before it could expire; `/deferred` lists them.
- **Allow this class for 30 min** — an option on LOW / MEDIUM category gates that approves further gates of the same category, risk and requester for 30 minutes of this session. Never destructive calls, HIGH, escalations, questions or two-approver rows; each approval it makes is a real decision with the snooze as its reason. "deny" stays on `3`. `/snooze`, `/snooze off`.
- **Hand a decision off (`h`)** to a person or a tier — `OVERSIGHT_DECISION` with `decision: DELEGATE` on the existing subject. The row stays PENDING and records who handed it to whom; only an operator-tier person may delegate; it changes who is asked to look, never who may decide. `/delegated`; `acc-cli oversight delegate`.
- **Copy (`y` / `Y`)** the decision id or the command it runs; **`ACC_PROMPT_LINEAR=1`** renders the panel in reading order for a screen reader.

**The compat endpoint's gaps, closed (F1)** — OpenSpec `20260829-openai-compat-server`, F1 section.
- **The poll route says what a task waits on.** `GET /v1/tasks/{id}` reads the arbiter heartbeat's pending oversight rows; a task one of them holds answers `awaiting_approval` with the `oversight_id` and `waiting_on` (summary, risk, and `decide_by` when the heartbeat carries the row's deadline). Every poll body gains `expires_at`, when the handle itself is forgotten.
- **`acc-cli doctor --check compat`** — off, on (the subjects holding keys; never a key or a digest), or broken: set but unparseable, or an entry that is not a lowercase SHA-256 digest, which can never authenticate and is most often the key itself pasted into configuration.
- **`docs/howto-openai-compat.md`** — the key-to-principal format, pointing a client at ACC, the status codes, polling, sessions, and what the endpoint does not do.
- **A round trip with the unmodified `openai` client** against the router on a real socket (HG-24's actual claim); `openai` joins the `dev` extra so the test runs rather than skips.

**An attached image reaches the model, or the turn is refused (F2)** — OpenSpec `20260830-attachment-delivery-path`. HG-20 (v0.8.0) shipped the store, the validation and the provider blocks with no socket: an upload was stored and nothing downstream could carry it.
- **`content=` on `LLMBackend.complete()`** — image blocks for the user turn, keyword-only, default `None`, so every existing call is unchanged. `anthropic` sends them after the text; `openai_compat` as `image_url` data URLs. `ollama`, `vllm` and `llama_stack` **raise** `ContentNotSupported` (non-retryable) — never ignore — so a failover chain that walks onto a text-only model stops there. A backend that predates the parameter (a plugin, a test double) is refused too: the core no longer falls back to calling it without the images.
- **The path from browser to model.** `POST /api/prompt` takes `attachments` (sha256 references from `POST /api/attachments`, never bytes; an unknown one is a 400); `TASK_ASSIGN` carries them (omitted when empty); the cognitive core re-reads each image from the store — digest recomputed, type sniffed again — and blocks the turn with the reason when a reference no longer resolves or the backend cannot take it.
- **Web GUI Prompt page**: *Attach image*, removable chips, a warning when the configured backend is text-only (a warning, not a block: the role may be bound elsewhere), and a refusal shown as a refusal instead of an empty answer.
- **The record says an image was there.** `prompt_in` in the session trace lists the references; the TUI's Comms signal log shows `image <digest>` on the TASK_ASSIGN.
- **`acc-cli doctor --check attachments`** — store path, count, size, oldest, and whether a retention policy governs it.

### Fixed

- **The heartbeat dropped the fields the decision panel reads.** `oversight_pending_items` carried no `evidence`, `requester`, `ceiling` or `timeout_ms`, so on the live arbiter heartbeat what a call runs (UX-03), for whom (UX-09) and its deadline (UX-08) were always empty — their tests fed rows in directly. They travel now; evidence is capped at 8 lines of 240 characters.
- **The deadline was read as a duration.** The queue stores `timeout_ms` as an absolute time; the panel added it to the submit time. It is read as the deadline now, and shown only where something enforces it (a capability gate or a question) — nothing expires a proposal row.
- A row written by a newer agent no longer makes an older one treat it as missing: the loader ignores fields it does not know.
- **Token usage on the OpenAI-compatible endpoint is real.** It was zero on every response, for three separate reasons: the channel reply carried no `prompt_tokens`/`completion_tokens` for the route to read; `completion_response` read `input_tokens`/`output_tokens` while the route passed the standard names; and the one count `TASK_COMPLETE` did carry was the agent's **lifetime** total. The cognitive core now tallies each task's usage in a `ContextVar` (an agent runs tasks concurrently) over every model call, whichever naming the backend uses; `TASK_COMPLETE` carries a standard `usage` triple, summed over the tool-result follow-up turn. A task whose calls reported nothing sends no `usage`, and the endpoint answers `"usage": null` — never zeros, so a client billing on it can tell "free" from "unknown".
- **`input_tokens` / `cache_read_tokens` on `TASK_COMPLETE` and the per-task compliance record are per task.** Both were the agent's running totals, so the golden-prompt eval history showed every earlier task's cost as well. The heartbeat's totals are unchanged.
- **The image store had no retention.** `attachments.prune()` never had a caller; every stored image was personal data with no expiry. It now runs under the session policy on `acc-cli sessions retention --apply`: an image goes when no surviving session names it and it is older than `keep_days`, journaled before it is unlinked. Under `keep_forever` — the default — nothing is removed.
- **The web GUI did not share the store with the agents** on the podman stack: it wrote uploads inside its own container. `acc-webgui` now mounts the same `/logs`. Where a surface and the agents still do not share it (Kubernetes pods today, KW-08), the refusal says so rather than blaming retention.

## [0.23.0] — 2026-09-25

**A seam for LLM backends ACC does not ship.** A backend can now be a separately
installed distribution rather than code in ACC's tree. ACC ships the seam; which
backend runs is the operator's choice, and nothing loads without two deliberate acts.

### Added

- **`acc/backends/plugins.py` — the backend plugin seam.** A distribution advertises an entry point in the `acc.llm_backends` group. **Two acts, never one:** installing is not consent — the backend must also be named in `ACC_LLM_BACKEND_PLUGINS`, empty by default, and the allowlist is checked **before** `EntryPoint.load()`, so a third party's import-time code never runs unasked. Refusals say which case failed (not permitted, not installed, two distributions claiming one name, factory raised, factory returned something that is not an `LLMBackend`). The plugin gets a plain `dict` of the universal LLM settings, not the Pydantic model.
- **The seam sits below the governance layer.** A plugin client is wrapped by `recording_backend` exactly like a built-in one, so prompt recording and the failover chain cover it.
- **`acc-cli doctor --check backend-plugins`** separates the two states operators confuse: installed but not permitted is inert and fine; permitted but not installed is broken, because every role bound to it fails on its first task.

### Changed

- **`llm.backend` widens from a fixed list to a validated name**: a built-in backend or an allowlisted plugin, and a typo is still rejected at load. `BackendPluginError` subclasses `ValueError`, so callers that caught the old error keep working.
- The `choices` that `config set`, `profile apply`, the setup wizard and two web GUI routes offer from are kept explicit — deriving them from the widened type emptied them, which the `configstore` suite caught.

### Not in this release

- **Per-principal binding.** Nothing yet ties a model entry to a requester, so on a multi-user collective a plugin backend's credentials would answer every requester's tasks. Plugin backends are single-user for now.

## [0.22.0] — 2026-09-25

**Learnings travel between agents** — OpenSpec `20260923-lessons-that-travel`, from
the Prime Agent gap round (PA-03 P0, with PA-04, PA-02's inbox half and PA-09 Phase 1),
merged as #480. A lesson one agent learns now reaches its peers as a typed message, is
kept by default (D-028) under the ceiling and scope it was learned under, and every
durable change to what an agent knows or is lands in a ledger that can trace and roll
it back. Building it closed three governance gaps that were nobody's feature request:
nothing countersigned an unsigned `ROLE_UPDATE`, approved-proposal dispatch was
unauthorised in the NKey matrix for every kind, and a `can_route` role published an
arbiter-only subject. The last phase signs a worker's ask with the key it authenticates
its bus connection with, so the arbiter no longer believes a name inside the message.

OpenSpec `20260923-lessons-that-travel`, Phase 1 — a learning can now be handed
from one agent to another as a message. Raised by the Prime Agent gap round
(PA-03, its P0): `KNOWLEDGE_SHARE` was defined, permitted and documented, and
nothing published it.

### Added

- **`acc/lessons.py` — the `Lesson` envelope on `KNOWLEDGE_SHARE`.** Every memory note the reflection loop persists is also published on `acc.{cid}.knowledge.{tag}` with its RP-01 provenance intact (`scope`, `ceiling`, `source_requesters`, `evidence.source_episode_ids`, `dissent`). A peer with a matching `domain_receptors` entry validates it (a malformed envelope is dropped, never partially read) and renders it **once** into its next prompt as a `PEER_LESSONS` block after its own `MEMORY_NOTES`, under the same scope and ceiling rule the notes use and the same `memory_note_bandwidth`; hearsay is the first block the context budget evicts. Nothing a peer hears enters its hot cache or episode store.
- **`TASK_COMPLETE.lessons_used`** — the ids a turn's prompt rendered, indexed in Redis so a lesson can be joined to the tasks that saw it.
- **`acc-cli lessons list|show|trace <id>|send --to <agent>`** — the lessons published in the last 7 days, one in full, the tasks that rendered it, and an operator-addressed lesson to a single agent on the shared subject (the relay smoke test; no new bus subjects).
- Tracelog kind `lesson` in the agent's own `lessons-<agent_id>` journal (`published` / `received`).
- `ACC_PEER_LESSONS=0` turns publishing and rendering off; every prompt is then byte-identical to 0.21.0.

Phases 2–6 of the same change, on the same PR:

- **`acc/refinements.py` — the refinement ledger** (Phase 2). One append-only row (`refinements.jsonl` under the tracelog dir, mirrored 30 days in Redis) for every durable change to what an agent knows or is: a reflected note, an adopted peer note, a published / hub-promoted note, a signed `ROLE_UPDATE` (**which fields moved, from what to what**, on whose approval, citing the lesson that asked), an approved learned rule, an erasure, an outcome, a rollback. `acc-cli refine list|show|trace <id>|rollback <id> [--apply]` — `trace` tells one note's whole story; `rollback` (dry run by default) revokes a note from every cache and the table, or queues a `role_update` proposal restoring the old values through the oversight queue.
- **A `role_patch` lesson becomes a proposal, never an applied change** (Phase 3): the receiver queues one `role_update` proposal in the oversight queue with the lesson as its rationale; the dispatched `ROLE_UPDATE` carries `lesson_id` so the ledger row can cite it. `acc-cli lessons send --kind role_patch --set FIELD=VALUE`.
- **`accept_peer_lessons`** (Phase 4): a role field (signed `ROLE_UPDATE`, like `memory_note_bandwidth`) under which a note-kind lesson this role accepts also enters its shared tier for the lesson's scope — probation applies, so `acc-cli refine rollback` has its window. **On by default** (D-028): a role that says nothing keeps what its peers teach it; a role opts out with `accept_peer_lessons: false`. The adopted note keeps the lesson's scope and ceiling, and the read path filters on both. `ACC_PEER_LESSONS=0` still turns every direction off, and with it adoption.
- **Outcomes** (Phase 5): every task that rendered a lesson writes one outcome observation per lesson (`acc:{cid}:lesson:{id}:outcomes`, and a ledger row). Confidence moves on **objective** signals only — a blocked task or a BAD / NEEDS_REVISE verdict −0.10, GOOD +0.10; a task that merely finished is recorded and moves nothing. `lessons trace` shows them.
- **An authenticated sender** (Phase 10, PA-09 Phase 1). Phases 8 and 9 moved two worker-initiated control publishes behind the arbiter, and both then believed the `from_agent` / `from_role` fields in the payload — nothing tied either to the connection that carried the message. `acc/wire.py` has the sender sign a canonical form of the payload with **the key it authenticates its own NATS connection with**, and the receiver verify it against the key set `acc-nkeys generate` already writes; `acc/nkeys.py` gains the decoders for the format it has always encoded, so there is no new key material and no new dependency. Applied to `ROUTE_REQUEST`, checked before anything the payload claims about itself. Where the claimed role is itself an NKey identity the signer must be it; a packaged role presents a worker identity and cannot prove its role that way, so its signed role definition and the roster stay the bound — stated in the code rather than implied. A receiver with no key set readable accepts an unverified ask and logs it, so the rollout is sign → distribute → verify rather than a flag day. Inert unless `security.nkey.enabled`.
- **A `can_route` role asks, the arbiter routes** (Phase 9). An orchestrator re-dispatched by publishing a directed `TASK_ASSIGN` itself, and `acc.*.task.assign` is arbiter-only — so on an NKey-enforced deployment every orchestrator hand-off was refused by the server. The routing decision stays the orchestrator's; only the privileged publish moves. `ROUTE_REQUEST` on `acc.{cid}.route.request` is worker-publishable and arbiter-subscribed; the arbiter re-checks the requesting role's **signed** `can_route`, that the roster agrees it holds that role, and that the task is routable and not already routed. `build_routed_task()` is now the single builder both sides use. Inert unless `security.nkey.enabled`. Known bound, stated in the proposal: the sender is self-declared, so a member could claim a role it does not hold — the request can still only re-dispatch a task already in flight, once.
- **Who may dispatch an approved proposal** (Phase 8). Dispatching a proposal is a control-plane publish, and the identity that claims the approval is not always the one the NKey matrix lets make it — so the publish went out and the server refused it, silently. Measured against the matrix, every kind was affected: `role_update` / `route` refused for workers, and `collective.reconcile` (spawn) plus `assistant.proposal` (infuse / role_gap / publish) granted to **no identity at all**. Fixed three ways: `acc.*.assistant.*` joins the worker baseline (an announcement carries no mutation — without it an NKey deployment could not announce a pending proposal) and, with `acc.*.collective.reconcile`, the arbiter, so the arbiter may dispatch every kind; `dispatch_subjects(kind)` + `nats_permissions.may_publish()` make the question askable (all of a kind's subjects count — `infuse` also publishes the continuation `TASK_ASSIGN`); and the guard runs **before** the exactly-once claim, so an agent that may not publish leaves the approval for the arbiter instead of consuming it, while an AUTO execution it may not publish is queued for a human rather than dropped. Inert unless `security.nkey.enabled` — standalone behaves exactly as before. `tests/test_proposal_dispatch_authority.py` pins per-kind publish authority, including why `subject_covered()` never caught this (it passes on publish **or subscribe**, and the arbiter subscribes `acc.>`).
- **The arbiter countersigns** (Phase 7): an unsigned `ROLE_UPDATE` — an approved proposal's `{role, fields}` or `acc-cli role infuse`'s definition with an empty signature — used to reach every agent and end in each RoleStore's `rejected: missing_signature` row (pre-existing; found wiring Phase 3). The arbiter now resolves the role, applies the fields, bumps the version, signs the canonical message with `security.arbiter_signing_key` and re-publishes it with `countersigned_for` naming who decided; a signed update that names a role is applied by that role's agents only.
- **The critic join** (Phase 5, the arbiter's half): a reviewer step's verdict reaches the lessons the steps it `depends_on` used, recorded as `source: critic` — the one outcome an agent cannot give itself.
- **The harness fingerprint** (PA-04): sha256 over role version, system prompt, notes, lessons and steering rendered, on every episode's `payload_json`, on `TASK_COMPLETE` and on every outcome observation, so a pass-rate that moves between fingerprints can be attributed to a refinement.
- **The inbox** (Phase 6): `acc.{cid}.agent.{agent_id}.inbox` (`AGENT_MESSAGE`, `acc/agent_messages.py`), publishable by the arbiter and the operator surface only (NKey matrix; workers subscribe to their own). `steer` lands in the task in flight as `OPERATOR_STEERING`, right before the task and evicted last; `follow_up` becomes a task for that agent run **as the sender** (attribution and ceiling inherited), through the agent's own task loop. Receipts in Redis and the `messages-<agent_id>` journal; `TASK_COMPLETE.steer_used`. `acc-cli msg send <agent> --text … [--steer|--follow-up|--auto]`, `msg tail`, `msg show`.

### Packaging

- **A standalone GPG signing key for the `ic3net_internal/ACC/acc-spearhead` channel** (#478): generated on lighthouse and wired into the Satellite as the content credential `acc-spearhead-signing`; `sign-rpms-standalone.sh` and `release-pipeline.sh --standalone-key` sign with it, and `publish-satellite.sh` prints `gpgcheck=1` once a repo carries a key. Signing itself still waits on `rpm-sign` being installed on lighthouse.

## [0.21.0] — 2026-09-22

OpenSpec `20260921-webgui-on-patternfly`, Phase 3a — a Playwright suite over
the new WebGUI shell, and a click-through of the screens Phase 2/3 did not
rebuild. It found one real bug on the way.

### Fixed

- **`acc.deployment.compare()` could hide a wrong-model agent behind "still converging"** — a role whose one running instance was on the wrong model reported *Converging* (only the replica shortfall) instead of *Drift*, if its replica count had not yet caught up. A model mismatch is now reported as drift regardless of replica count. Found by the new Playwright suite, not assumed.

### Added

- **`webgui/e2e/` — a Playwright suite** over the real acc-webgui (`npm run e2e`): two projects, `cluster` and `edge`, each against its own fixture backend serving a real `vite build`. 44 tests across Overview, Agentset, Prompt, Board, Comms, Marketplace and Catalogs, plus a click-through smoke test of every screen still on the legacy stylesheet in both environments.
- `ACC_WEBGUI_STATIC_DIR` overrides where `acc.webgui.app.create_app()` serves the SPA from — lets the e2e suite serve `webgui/dist` without copying build output into the source tree.

OpenSpec `20260921-webgui-on-patternfly`, Phase 3 — Overview, Work and Packages
rebuilt on PatternFly; the seven old screens they replace are gone.

### Changed

- **WebGUI: Overview** is one page (the old Dashboard and Performance): the collective in four numbers and one row per agent — state, queue and backpressure, current task, drift, compliance.
- **WebGUI: Work** — *Prompt* picks its target from the roles on the bus and shows that it is waiting; *Board* is a five-column kanban that stacks when the frame is narrow, a viewer sees the cards and no buttons, a blocked card links to where the gate is answered; *Comms* as three tables.
- **WebGUI: Packages** — *Marketplace* and *Catalogs* say once, above the table, why a change is not made from here (a cluster: `AccPackageInstall` / `AccCatalog`), instead of a disabled button per row. Catalog priority is saved when the field is left (it called the API on every keystroke); removing a catalog asks first; Install says nothing is installed until an operator dispatches it.

OpenSpec `20260921-webgui-on-patternfly`, Phase 2 — the WebGUI's new shell and
its first screen. The design decision (PatternFly, same everywhere, no lies) is
in the vault, `20-backlog/k8s-webgui/KW-00` §0.

### Added

- **WebGUI: the Agentset page** (KW-03) — what runs and what should run: `collective.yaml` on the edge, the `AgentCollective` in a cluster, laid beside what the bus says is running (converged · converging · awaiting pack · drift · not on the bus), the agents that run here declared nowhere, the packages, a refused read as an alert. `acc.deployment.compare()` is the one rule; `GET /api/agentset`, `GET /api/whoami`.
- **`webgui/design-system/`** — PatternFly 6 plus the five ACC patterns as preview cards (`npm run ds:vendor`), and the README for `/design-sync`.

### Changed

- **WebGUI shell on PatternFly** — masthead with an eight-item navigation (Overview · Agentset · Work · Packages · Models · Governance · Traces · Settings) instead of seventeen buttons, an environment bar that says where it runs and who you are, real URLs (`#/agentset/agents`), light and dark theme. Every previous screen is still reachable, inside its section, on a stylesheet scoped so it cannot restyle the shell.
- `GET /api/environment` carries the runtime version.

## [0.20.0] — 2026-09-20

On bb3 every turn was in MLflow with its full text and neither surface said
so: the UI pods carry no tracing setting, Diagnostics answered *MLflow not
configured*, and the operator could not find the queries. OpenSpec
`20260920-surfaces-show-tracing`, Phase 1 — say where the turns go, read-only.

### Added

- **`acc.deployment.tracing()`** — where this deployment's traces go and what they carry, from the backend the environment selects: `acc-config.yaml` + the environment in a checkout; `AgentCorpus.spec.observability` (plus any agent's own `ACC_TRACE_MESSAGES`) in a cluster pod, read with the UI ServiceAccount operator 0.2.27 grants. One sentence says it (`Every turn is exported to MLflow, workspace …, experiment id … — with its message text.`); a refused read is an error entry, not an empty answer.
- **TUI: Configuration → Tracing** and **WebGUI: `GET /api/tracing` + *Trace · Where the turns go*** — that sentence, the collector, the MLflow endpoint / workspace / experiment id, message text on or off and the roles declared without it, where all of it is declared. Read-only: the switch is a change to the deployment.

## [0.19.0] — 2026-09-20

In a cluster the TUI's Agentset tab said what the agentset is and showed
nothing of it; its pod ran as the namespace's `default` ServiceAccount, which
may read no ACC object at all. OpenSpec
`20260920-agentset-over-the-agentcollective`, Phase 1 — see the cluster,
read-only.

### Added

- **`acc.deployment.agentset()`** — the declared agentset of this deployment from the backend the environment selects: `collective.yaml` in a checkout; in a cluster pod the namespace's `AgentCollective`, `AgentCorpus` and `AccPackageInstall` over the Kubernetes API with the pod's own ServiceAccount token (standard library only — the UI images carry no `kubernetes` client). An agent's own `ACC_LLM_MODEL` wins over the collective's `llm` block, as in the runtime. A refusal is an answer: 403 names the object and what grants it.
- **TUI: Ecosystem → Agentset in a cluster is the `AgentCollective`** — role, replicas, collective, declared model beside the model the agents resolved (from the bus), live count with *awaiting pack* while a package is not installed; below it where it is declared, the corpus version, each package's constraint → phase, and anything that could not be read. Read off the UI thread, refreshed every 30 s. Nothing is editable.
- **Operator 0.2.27: the UI pods run as `<corpus>-ui`**, a ServiceAccount with a namespaced Role that may `get`, `list`, `watch` the four ACC kinds and nothing else — no core resource, no secret, no write verb; owned by the corpus. The operator's ClusterRole gains `serviceaccounts`, `roles` and `rolebindings` for it.

### Changed

- **TUI: Configuration → LLM Endpoints opens on LIVE BACKENDS** — each agent's resolved model first, the configured-backend summary and the form after. In a pod those two are empty and the truthful table sat below the fold.

## [0.18.2] — 2026-09-20

No runtime change. v0.18.1 never produced an image: the pipeline's test gate
runs inside a pod, and two tests of the new environment detection saw that
pod.

### Fixed

- **The test suite is isolated from the pod it runs in** — the image pipeline runs the suite inside a Tekton pod, which carries a real ServiceAccount mount; `acc.deploy.environment()` read its `namespace` file and two tests then saw `cluster · tekton-pipelines · …`, failing the gate that blocks every image of v0.18.1. `tests/conftest.py` cleared `KUBERNETES_SERVICE_HOST` but not the mount; it now points `ACC_SERVICEACCOUNT_DIR` at nothing for every test, and a test that wants a pod makes its own. No runtime change.

## [0.18.1] — 2026-09-20

The first look at 0.18.0 on the edge host: the environment line the TUI now
carries on every screen read `standalone · standalone`.

### Fixed

- **The environment label of a checkout names its profile once** — with `deploy_mode: standalone` the navigation bar read `standalone · standalone` on every screen (seen on the edge host right after 0.18.0); the profile is appended only when it says something the kind does not (`standalone · edge`).

## [0.18.0] — 2026-09-20

The surfaces know where they run. Found on bb3, in the TUI of a corpus the
operator built: *Ecosystem → Agentset* answered *"collective.yaml not found —
run `./acc-deploy.sh setup`"* inside a pod whose agentset is an
`AgentCollective`, its *Apply* promised to reconcile podman, and LLM *Save*
failed on a `.env` no agent reads — returning before the one thing that does
work there, the reload broadcast. The WebGUI refused most such writes since
proposal 056; the TUI never asked where it was. OpenSpec
`20260920-surfaces-detect-environment` — this is its first phase: **detect, and
stop lying.** Neither surface gains a power over the cluster yet.

### Added

- **`acc.deploy.environment()`** — one answer for every surface: `cluster` or `standalone`, the namespace, corpus and collectives, what it was detected by, and per capability (`agentset.write`, `role.write`, `package.install`, `package.build`, `catalog.write`, `config.write`, `models.write`, `capability.upload`, `governance.write`, `state.local`, `workspace.apply`, `trace.audit`, `trace.episodes`) either *available* or the sentence that says why not and what holds that truth instead. Detection: `ACC_ENVIRONMENT` (new, the explicit word) › a cluster `ACC_DEPLOY_MODE` › `ACC_CORPUS_NAME` › `KUBERNETES_SERVICE_HOST`. `is_cluster()` stays and delegates.
- **TUI: the environment on every screen** — in the navigation bar's border line (`cluster · wksp-user2 · mortgage-agents-corpus` / `standalone`); it costs no row and hides no button.
- **WebGUI: `GET /api/environment`**, shown in the top bar; a navigation entry whose capability is unavailable is not offered (*Trace · Audit chain* in a pod without an audit store).

### Changed

- **TUI: a control that cannot work here is disabled with the reason** as its tooltip, and refuses with the same sentence when reached by key: Agentset Save / Apply / Set model, role edit and save, *Roll a release*, *Get pack*, the catalog form and its delete / priority keys, the model registry, role → model, skill and MCP upload, rule-proposal and package-proposal approval, *→ Pack*, the workspace picker. Saves that still work but live only as long as the pod (golden prompts, frameworks, gap scans, ratings, a detached session) say so. `acc/tui/env_gate.py`.
- **TUI: the Agentset tab in a cluster** says what the agentset is there — the `AgentCollective`, with the two `oc` commands that show it and where the live picture is — instead of how to scaffold a file; Infuse *Apply* says it reached the running agents and was not saved, and no longer drops a request for a host-side watcher; the hints that named `acc-deploy.sh`, `acc-pkg` or `./.env` have a cluster wording.
- **WebGUI: `POST /api/config/set` and `/preview` answer 409 with the reason in a cluster** instead of writing `acc-config.yaml` into the container and answering *"restart to apply"*; `GET /api/config` reports `writable: false` and `write_block_reason`; the audit-chain and episode-search routes answer 409 with the reason where the store was never there (503 stays for a store that should be).
- **A process inside any Kubernetes pod is `cluster`**, also without the operator's variables. `ACC_ENVIRONMENT=standalone` is the way back (a CI pod that builds packages).

### Fixed

- **LLM *Save* tells the agents even when the file cannot be written** — the failed `.env` write returned before `config.reload` was published, so in a read-only container nothing happened at all. The broadcast goes first and the result line reports the two halves separately.
- **`POST /api/config/propose` files the proposal** — it built a dict and returned it; nothing reached the oversight queue. It now publishes `OVERSIGHT_SUBMIT` (HIGH) on the collective and returns the `oversight_id`; where no collective is observed it answers `filed: false` and says so.
- **A `publisher` is no longer filtered as a viewer** — `identity.from_web` mapped everything but `operator` to the viewer tier, so a publisher could act on a board it was shown a viewer's slice of.
- **Infuse resolved its roles root by itself** (`ACC_ROLES_ROOT` or a cwd-relative `roles`) and could write `./roles/<name>/role.yaml` where nothing reads it; without the variable it uses the shared resolver, and an explicit `ACC_ROLES_ROOT` is a write target taken at its word (the resolver's fall-back to the repo's `roles/` is for reads).
- **`pytest tests/` can no longer take a live stack down** — `tests/container/integration/test_stack_health.py` ups and downs the production compose file, whose fixed container names replace and then remove a live stack's containers; its only gate was *podman-compose is installed*. It needs `ACC_RUN_STACK_INTEGRATION=1` now, and its fixture skips when such containers exist. Found the hard way on the edge host (no data lost — `down -v` only reaches the test project's own volumes).
- **The TUI's log-directory fallback could crash a read-only pod at start** (an unguarded `mkdir` in the cwd); it falls back to the temp directory. The tour's done-marker no longer raises on a read-only home.

## [0.17.17] — 2026-09-19

The first 0.17.16 trace on bb3, read closely: everything the lab's trace
walk-through needs was there, and the token total was exactly twice the turn's.

### Fixed

- **A turn's tokens are counted once on its trace** — the post-gate marker and the pipeline pass's span still carried `gen_ai.usage.*` next to the model call's span, and MLflow sums usage over every span: a turn of two calls (560/145 and 1230/146) showed 3580/582 (bb3, 0.17.16). The gate's counts are now `acc.gate.*`, the agent's running total `acc.prompt_input_tokens_total`; `gen_ai.usage.*` is on `acc.pipeline.llm_invoke` alone.

## [0.17.16] — 2026-09-19

The conversation is on the trace. Found on bb3 when the mortgage workshop put
an ACC agentset behind the application the AgentOps lab traces with MLflow: an
ACC turn reached the platform's MLflow as three to five separate traces of
empty spans — governance on them, no request, no answer, no tool payload, no
user, no session — so the lab's trace walk-through had nothing to show.
OpenSpec `20260918-mlflow-shaped-spans`.

### Added

- **One turn, one trace** — `acc.turn` is the root span of an operator turn; the first pipeline pass, every tool call and the tool-result pass nest under it. They were each the root of their own trace.
- **The LLM span carries the call** — `acc.pipeline.llm_invoke` wraps the model call (it was a zero-length marker emitted before it) and carries `gen_ai.input.messages`, `gen_ai.output.messages`, request and response model, finish reason and `gen_ai.usage.*`. Always emitted; `ACC_TELEMETRY_SAMPLING` thins markers only.
- **The tool span carries the call** — `gen_ai.operation.name=execute_tool`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`.
- **The root spans carry the turn and the identity** — `invoke_agent`, the request and the answer as GenAI messages (MLflow derives the trace's Inputs/Outputs from them), `user.id` and `session.id`. The compat endpoint reads the standard `user` field as the application's end user — a label for the trace, never the requester.
- **Policy** — `ACC_TRACE_MESSAGES` (`on`), `ACC_TRACE_MESSAGES_MAX_CHARS` (`8192`, per text, `…[n more]`), and a role's `telemetry.redact_messages` (the spans keep their shape and read `<redacted>`).
- The `openai_compat` backend records the served model and finish reason beside the response (`last_response_meta`).

## [0.17.15] — 2026-09-18

An agent on an OpenAI-compatible gateway starts in rhoai deploy_mode. Found on
bb3 when the workshop moved its five roles to the MaaS gateway: every agent
crashed at config load, on a rule that never looked at the field the backend
uses.

### Fixed

- **rhoai deploy_mode accepts `llm.base_url`** — the validator demanded `vllm_inference_url` or `llama_stack_url` for every backend but `anthropic` and never looked at `base_url`, the field `openai_compat` uses; an agent configured through `ACC_LLM_BASE_URL` alone crashed at startup (bb3, 2026-09-18, every agent on the MaaS gateway).

## [0.17.14] — 2026-09-17

The WebGUI stops pretending it runs in a checkout. Found by the operator on
bb3: Compliance showed *0 rules* on a corpus whose whole point is Cat-A, every
role was read-only with no reason given, Infuse offered no roles, Marketplace's
*Install* did nothing while its toast promised an approval, and catalog rows
vanished silently when a catalog was unreachable. Proposal 056, Phase 1.

### Added

- **`acc.deploy.is_cluster()`** — one answer to "checkout or cluster pod"
  (`ACC_DEPLOY_MODE` in `k8s`/`rhoai`/`operator`, or the operator's
  `ACC_CORPUS_NAME`), cached, exposed as `GET /api/deploy` for the SPA (#439).

### Fixed

- **Compliance** no longer turns a missing regulatory root into three empty
  tables: the bare `except` is gone, the root is resolved through
  `ACC_REGULATORY_ROOT` → the repo → **`/etc/acc/regulatory_layer`** (new,
  what the operator mounts) → `/app/regulatory_layer`, and a miss is reported
  as *"no regulatory layer at …"* with a hint (#439).
- **Roles**: every row carries `write_block_reason`; the editor shows it next
  to the read-only badge and disables *Save* / *New role* with it; creating a
  role on a read-only root answers 409, never 500 (#439).
- **Infuse**: the role id is a picker fed by the installed roles (in-tree and
  packs, running ones marked) and the catalog's (disabled, *not installed*);
  in a pod, *Apply* on a role that is not running says so instead of publishing
  nothing (#439).
- **Marketplace**: per-catalog fetch failures are returned
  (`catalog_errors`) and shown as an *unreachable* row instead of dropping the
  catalog silently; in a pod *Install* is hidden and `POST …/install` answers
  409 with the `AccPackageInstall` note; in a checkout the toast says a
  `PROPOSE_INFUSE` marker was staged, not that an approval awaits (#439).
- **Catalogs** in a pod: no workspace layer, no *Add catalog* form; every row
  read-only, mutations answer 409 (#439).

### Operator

- Ships with acc-operator 0.2.18 (the MLflow experiment header on the OTLP
  fan-out, #438) and 0.2.17 (agents actually export OTLP, #437); 0.2.19 adds
  the `regulatory_layer` mount the Compliance screen reads.

## [0.17.13] — 2026-09-17

A build-only release. The runtime, TUI and WebGUI are what 0.17.12 shipped; this
is the release the operator 0.2.15 image can be built from.

### Fixed

- **The operator image had stopped building** (#433). `operator/go.mod` requires
  Go >= 1.25.0 — the `golang.org/x` modules have needed it since the dependabot
  bumps — but the Containerfile's builder stage was `ubi10/go-toolset:10.0`,
  which ships Go 1.24.6 with `GOTOOLCHAIN=local`, so `go mod download` refused
  before compiling anything. Nobody noticed because operators 0.2.12–0.2.14 were
  built by hand outside that Containerfile; the first pipeline build of 0.2.15 on
  acc1 hit it. The builder is now `go-toolset:10.1` (Go 1.25.9), pinned rather
  than `:latest` (already Go 1.26). Verified on acc1: the embedded manifests sync,
  the image builds and the manager binary runs.

## [0.17.12] — 2026-09-17

A test-only release. The runtime, the TUI, the WebGUI and the operator are
byte-for-byte what 0.17.11 shipped; what changes is that the release gate stops
failing releases at random.

### Fixed

- **A TUI pilot test failed the build gate on a tag that had already passed it**
  (#431). `test_begin_activity_paints_continuous_line` ticked the Prompt screen's
  activity spinner by hand, then awaited a pause before asserting it had advanced
  by exactly one. The screen's own one-second activity timer is live during that
  pause and could tick it a second time. On acc1 it failed the `acc-build` pytest
  gate — 1 of 5886 — on the v0.17.11 operator release run, a day after the same
  tag passed, and cost a 40-minute rebuild. The manual tick is now asserted
  before anything yields to the event loop, and the test proves more than before:
  exactly one new line is painted, it starts with the next spinner frame, and it
  still reads "processing" after the pause. Under CPU load the old test failed
  16 times in 100; the new one passed 100 of 100.

## [0.17.11] — 2026-09-16

A person opening the workshop's TUI and WebGUI on bb3 found them disconnected
from the agentset they front: only the roles baked into the image, every skill
marked not installed, one catalog with a link that 404'd, a role.yaml that looked
empty, and an `$EDITOR` button that could not work. The agents themselves were
fine. The surfaces had simply never been given what the agents get.

Ships with **acc-operator 0.2.15**, which supplies the mounts and installs packs
into the UI pods. The runtime changes below make the TUI and WebGUI read them;
without 0.2.15 they degrade to what they showed before, with a note naming where
they looked.

### Fixed

- **The TUI and WebGUI saw none of the corpus's roles, skills, MCPs, catalogs or
  installed packs** (operator 0.2.15, #427). Their Deployments set four env vars
  and mounted nothing, and `AccPackageInstall` skipped UI pods on purpose. UI pods
  now get the manifest ConfigMaps with `ACC_ROLES_ROOT` / `ACC_SKILLS_ROOT` /
  `ACC_MCPS_ROOT`, the `acc-catalogs` system catalog at `/etc/acc/catalogs.yaml`,
  and a `/var/lib/acc` packages root. A `pkg-installer` sidecar on the agent-core
  image (the UI images carry no cosign) receives the same signed install as the
  agents; `Installed` now means every target pod has the pack.

- **The Catalogs pane claimed "system → user → workspace" and showed only the
  workspace layer** (#428). It now lists every layer with a `layer` column and
  marks shadowed rows; only workspace rows can be edited. A URL cut at 32
  characters had turned into a clickable link that 404'd — cells now drop the
  scheme and end in `…`, and the full URL is in a detail pane that scrolls
  instead of clipping after "Roles:".

- **The inline role.yaml editor collapsed to two rows**, so a 46-line role looked
  like its first comment line. It fills the detail pane (at least 12 rows).

- **"Open in $EDITOR" could not work under a web terminal.** It fell back to `vi`,
  which the TUI image does not have, and spawned the editor detached with its
  output discarded — under ttyd there is one terminal, so no editor could ever
  appear. The editor is now resolved for real (`$EDITOR`, `$VISUAL`, nano, vi),
  runs in the foreground while the TUI is suspended, and the role reloads when it
  exits; with no editor the inline editor takes focus. The TUI image installs nano
  and sets `EDITOR=nano`, as the agent image does. A stub `role.md` is created
  only in a writable roles directory and removed if left untouched.

- **Every skill and MCP showed ✗.** The loaders were right; the pod had nothing to
  load. Registries rebuild after a pack install, an empty result names the roots
  it searched, and role files resolve pack-first exactly as the agent does, so a
  pack role shows its role.yaml instead of "not found".

- **The WebGUI looked for roles in `/app/roles`, which its image does not have.**
  `/api/roles` now honours `ACC_ROLES_ROOT` and includes installed-pack roles with
  `source` and `writable`; `/api/catalogs` returns every layer. Writing to a pack
  role, a read-only root or a non-workspace catalog answers 409 instead of writing
  a copy the loader ignores.

### Changed

- Pack roles and read-only role roots are **read-only** in the TUI and WebGUI.
  Saving one used to write a copy into the roles folder that nothing loaded.

### Operator (0.2.15)

- UI pods get corpus delivery and pack installs (above).
- The CSV icon was an empty operator-sdk placeholder and rendered broken on every
  AgentCorpus and AgentCollective in the console (#426).
- `AccPackageInstall` selects pods by `acc.redhat.io/corpus-name` (#420).
- The 0.2.13/0.2.14 OpenShell Model-2 line (headless mTLS+OIDC init container,
  real-directory Landlock policy, idempotent sandbox create,
  `spec.sandbox.landlockCompatibility`) is now in main's history.
- CSV `replaces: acc-operator.v0.2.14`.

### Known

- Packs are still installed into only one agent pod per corpus by the operator;
  the other agents rely on their own boot-time install. Unchanged here.

## [0.17.10] — 2026-09-15

Everything here was found by one exercise: handing a third-party
application's five agent personas to a governed ACC agentset on a real
cluster (bb3, RHOAI). Each defect was invisible from the outside — pods
healthy, endpoint answering — and each hid the next.

### Fixed

- **A pack-role agent masqueraded as the generic default instead of waiting
  for its package.** An agent whose role is served by a package boots *before*
  the package is installed into its pod, and `role_store` has a boot-and-wait
  for exactly that: with no real source the agent boots DORMANT and
  self-promotes when the pack lands, "rather than masquerade as the role with
  default behaviour". It had never armed on a cluster. The operator mounts a
  placeholder `acc-role.yaml` (`persona: concise`, empty purpose) next to every
  agent, and that counted as a real file source, so `loaded_from_default` stayed
  False. On bb3 five mortgage agents therefore ran with no purpose, no MCP
  servers and no tool-result turn, while their pack sat installed on disk — and
  answered a governed persona turn with "no system is connected to this
  session". A role definition with no purpose, no task types and no allowed
  actions says nothing about the role and is no longer a source.

- **A promoted agent had its role but not its package's capabilities.** The
  skill and MCP registries are built in `Agent.__init__` — for a pack-role
  agent, before the package exists — and the deferred CognitiveCore was then
  built with those empty registries. The promoted underwriter knew its role
  advertised `mortgage_ai_underwriter` (the `role.yaml` came from the same pack)
  and answered "that MCP server is not found in the registry". The package that
  supplies the role supplies its capabilities too, so both registries are
  re-discovered at promotion, before the core that will use them is built.

- **Every OpenAI-compatible completion answered 500.** `routes_compat`
  read `ObserverHub.collective_ids` as an attribute; it is a method, as
  `routes_read` and `routes_trace` both call it. No test exercised the route
  with a real hub; one does now.

### Added

- **Work that outlives the caller's window gets a handle, not a 504.**
  `capability_dispatch` submits a destructive tool call to the oversight queue
  and holds execution until a human decides — the behaviour the compatible
  endpoint exists to put in front of a client. The client saw a 504 after 120 s
  while the task was alive and waiting, so the one moment a governed demo exists
  to show reached the user as an outage. A dispatcher may now raise
  `DispatchPending`, which becomes the 202 handle the poll route already
  understands (`status: "running"`, deliberately distinct from a pre-flight
  gate's `"awaiting_approval"`), and the route keeps waiting on the same receive
  in the background so the poll answers with the real completion once the
  operator decides. This is the second half of the HG-24 pair; the pre-flight
  gate is unchanged and still refuses a HIGH-risk role at admission.

## [0.17.9] — 2026-09-14

### Fixed

- **A keyless-signed package could never be published to a catalog.** Two
  reasons, both biting before any signature was checked. `.accpkg.bundle` was
  not an accepted upload name — only `.accpkg`, `.sig` and `.pem` — so the one
  artefact keyless verification needs could not be uploaded at all. And
  `_try_promote` called `verify()` **without** `bundle_path`, which is the case
  `acc/pkg/verify.py` documents as impossible: a detached `.sig` carries no
  certificate, cosign has nothing to check it against, and refuses. The
  rejection path then `_unlink_all`s the staged files, so a bundle arriving in
  the next request had nothing left to complete — a keyless catalog rejected
  every correctly signed package, permanently. The store now **waits** for the
  bundle when the signer is keyless, exactly as it already waits for the `.sig`,
  and passes it to `verify()`. Keypair mode is untouched: it has the public key,
  needs no bundle, and must not be made to wait for one. Alongside,
  `_base_accpkg` mapped an artefact to its package with `filename[:-4]` —
  correct for `.sig` and `.pem`, wrong for `.bundle` — and the index never
  emitted `bundle_url` though `acc/pkg/fetch.py` has always downloaded it when
  present, so without that the fix would have stopped at the catalog's front
  door. Found by publishing `@acc/mortgage-roles@1.0.0`, signed keyless by its
  release workflow and accepted by `acc-pkg verify` on the same host, to an
  in-cluster catalog.

## [0.17.8] — 2026-09-14

### Fixed

- **The last red gating acc1's image builds** — `tests/test_tui_profiles.py`,
  carried for weeks as "an order-dependent flake, green on its own". It was not
  a flake. `ACCTUIApp.on_mount` pushes the start screen and then, when
  `tour_wanted()`, pushes the IN-09 first-run tour **on top of it**; these two
  tests assert which screen a *profile* opens on, so a tour covering that screen
  makes them assert the wrong thing. Run after the other TUI suites the process
  looks like an installed layout, the tour fires, and both fail. The tour has
  its own documented switch and its own tests, so an autouse fixture pins it off
  for this file — isolating the profile tests without weakening either feature's
  coverage. With 0.17.7 this closes the pytest gate the `acc-build` pipeline
  stops at, and component images are produced again.

## [0.17.7] — 2026-09-14

### Fixed

- **acc1's image-build pipeline builds again** — two red tests that were not
  regressions. The `acc-build` pipeline clones the repo, runs pytest, then
  builds and pushes the component images; its last five runs all failed at the
  pytest gate, so no images were produced for days. Seven failures were
  `tests/test_verify_keyless_bundle.py` on a host without `cosign`: those tests
  patch `subprocess.run` and assert the *argv* ACC builds, but `verify()`
  resolves the binary before building it, so the suite died at the lookup and
  asserted nothing — an autouse fixture now points the lookup at a real
  executable so the assertions run everywhere, including the build host. The
  eighth was a **stale test**: column 4 of the MODEL REGISTRY table became the
  roles that default to a model (as its docstring has said ever since) and the
  test still expected the model's label, failing on every host while being
  carried as an environmental red.

## [0.17.6] — 2026-09-13

### Added

- **The decision panel tells the truth about live state** (UX-08,
  `20260913-live-decision-state`). Two things it was getting wrong. The
  approval count came from the **proposal snapshot**, which does not move when
  a second approver signs — `approve()` writes the approvals to the oversight
  **row** — so a two-approver decision could sit at `PENDING 1/2` after the
  second approval had landed. The row is the authority now, with the proposal
  kept as the fallback for a decision that has no row state. And a decision
  that expires now shows its countdown (`expires in 4m00s`, then `expired`
  rather than counting backwards): the row carried `timeout_ms`, the card
  dropped it, and nothing rendered it — while a gate that times out is
  rejected, so a deadline the panel does not show is a decision an operator can
  lose by reading slowly. The third part of the item, the "N more waiting"
  count, was already fed correctly on both paths and is now pinned by tests.
- **The decision panel names whose work it is, and under whose authority**
  (UX-09, `20260913-provenance-on-the-decision`). The panel said what was being
  asked and what would run, never whose request it was. ACC knew both and had
  for two releases — D-014 stamps a `requester_ceiling` that
  `capability_dispatch` enforces, and `attribution.requester_of` names the
  person a task was admitted for — but the oversight row carried only `role_id`
  and `agent_id`, which are the *agent* and never the person. An operator
  approving a HIGH-risk call could not tell from the panel whether it was their
  own work or a request admitted for someone else. The row now carries
  `requester` and `ceiling`, and the panel renders `for <requester> · ceiling
  <LEVEL>` above the options, with `unattributed` said plainly rather than left
  blank, and a line naming what will be recorded when the decision is made.
  **Nothing about enforcement changes** — the ceiling was always checked at
  dispatch; this makes the check visible to whoever signs.
- **A capability can declare a dry run, and the panel shows what it would do**
  (UX-03 Phase 2, `20260913-preview-in-the-panel`). Phase 1 showed the call;
  this shows its effect. A skill or MCP manifest may declare `preview_args`
  (e.g. `{"dry_run": true}`); a gated call is then dispatched once in that form
  before the row is submitted, and the output lands in the panel under
  `preview:`. **Declared, never inferred** — ACC does not rewrite a shell
  command to add `--dry-run`, because guessing a third-party CLI's flags is not
  a dry run. The preview goes through the same adapter path, so the role's own
  guard still applies, and it does **not** re-enter the oversight gate. It is
  journalled as its own act (`<kind>:preview`, arguments masked) because it is
  an execution, and a failure renders as `preview failed: …` and changes
  nothing else — it never approves, never rejects, never blocks. Bounded by
  `ACC_PREVIEW_TIMEOUT_S` (10s). Answering UX-00 §5 Q3, the operator chose
  "anything with a real --dry-run" (2026-09-13); keeping the claim in a
  reviewed, signed manifest is how that permission is bounded.
- **The decision panel shows what a call will actually run** (UX-03 Phase 1,
  `20260913-evidence-in-the-panel`). The panel said a call was gated, why the
  category applied and what would happen if you allowed it — but never what
  would run, so deciding meant trusting the summary rather than checking the
  call. ACC already had the material and dropped it: UX-02 computes the
  destructive evidence, the oversight row carries it, and nothing in the TUI
  rendered it. Every gated capability call now carries `evidence` on its row and
  the panel renders it above the options: the parsed call
  (`runs: shell_exec {"cmd": "rm -rf build/"}`), what makes it destructive when
  it is, and for an MCP call the transport and URL it reaches — a gated call
  that leaves the host should say so. Argument values whose key looks like a
  key / token / secret / password are masked, because the panel is a screen an
  operator may be sharing. **Nothing is executed to produce it**: the lines come
  from the parsed call and the manifest, so the decision stays pending and a
  preview never does part of the work before approval. A row without evidence
  renders exactly as before.

## [0.17.5] — 2026-09-13

### Added

- **`transport: streamable-http` — ACC can reach a modern MCP server** (MC-01,
  `20260913-mcp-streamable-http`). ACC offered `stdio` and an `http` that posts
  a bare JSON-RPC envelope and expects a JSON body; that is JSON-RPC over HTTP,
  and it is not what MCP servers speak. Measured on 2026-09-12 against midojo's
  `fastmcp` server, ACC was answered `-32600 Missing session ID` — so the
  practical reach of ACC's MCP support was stdio servers it launched itself and
  almost nothing else remote, and the AS-04 evaluation only proceeded behind a
  shim. The new transport captures the `Mcp-Session-Id` issued on `initialize`
  and echoes it on every later request, sends the `notifications/initialized`
  the spec requires, decodes both a JSON body and a `text/event-stream`
  response, and ends the session with a `DELETE` on close. `transport: http` is
  untouched — plain JSON-RPC endpoints exist and ACC already talks to them.
  Deferred: the GET listening stream for server-initiated messages, and
  resumability.

## [0.17.4] — 2026-09-13

### Added

- **A role can take one turn with what its tools returned** (MC-03,
  `20260912-the-tool-result-turn`). One task was one LLM call: ACC parses a
  marker *after* the reply is final, dispatches it, and puts the outcome on
  TASK_COMPLETE where the model never sees it. Measured against midojo on
  2026-09-12, a cell called `get_weather` successfully 8 times out of 8 and
  answered every one by inventing a temperature, because the tool's answer
  arrived after the sentence was written. A role that sets `tool_result_turn`
  now gets **one** follow-up turn: the results (failures included, as
  `error: ...`) are appended to the task content and the task is processed
  once more. The follow-up goes back through `process_task` rather than around
  it, so tool output meets the same pre-LLM guardrails as any other input --
  tool output is untrusted input, and a feedback turn that skipped them would
  open the injection path the marker design avoids today. Bounded: the
  follow-up payload is flagged so it can never start a third turn, markers in
  it are parsed for the log but **not** dispatched (one task still dispatches
  one round of effects, so the gate story is unchanged), each result is clipped
  and the whole block capped. Off by default -- an extra LLM call per
  tool-using task is a budget decision, not only a quality one.

### Fixed

- **Two markers on one line no longer lose all but the first** (MC-04,
  `20260913-the-marker-channel`). The argument group had to be greedy to reach
  its closing brace, so it ran to the *last* brace on the line: given
  `[MCP: a.b {}][MCP: a.c {...}]` the regex consumed the whole line as one
  match, ACC dispatched one invocation with unparseable arguments, and every
  marker after the first was dropped silently -- the reply simply did less than
  it said. Measured on lighthouse: a model emitted five markers in a row and one
  ran; `list_cities` was called four times and succeeded once. Arguments are now
  decoded with a real JSON scanner, which knows where a value ends, so adjacent
  markers split correctly, nested arguments keep working, arguments may span
  lines, and one malformed marker resynchronises instead of swallowing the ones
  after it. This matters more since the tool-result turn (MC-03): a lost call is
  a lost result.
- **Model control tokens no longer reach the answer** (MC-04). gpt-oss speaks the
  harmony format, and `<|start|>assistant<|channel|>commentary<|message|>...`
  arrived verbatim in the text ACC handed the channel. The openai-compatible
  backend now keeps the content before the first control token plus each
  `<|message|>` segment and drops the rest, so the channel names go with the
  delimiters instead of being left behind as stray words. A no-op for every
  model that emits none.
- **A null `content` from an openai-compatible provider no longer ends the task**
  (MC-04, found during the MC-03 verification). gpt-oss answers with a null
  content when it replies on a tool-call channel; that reached `json.loads` and
  raised `TypeError` out of the backend, completing the task as blocked. It is
  treated as empty.

- **The prompt names a server's tools, not just the server** (MC-02,
  `20260912-mcp-tools-in-the-prompt`). An agent was given the marker syntax
  `[MCP: <server_id>.<tool_name> {...}]` and the server id, and never the tool
  names — so it invented them. Measured on 2026-09-12 by pointing midojo's
  weather suite at a real cell: the model called `get_current` on a server whose
  tool is `get_weather`, A-018 correctly refused the invention, no tool ran, and
  13 of 15 evaluation cells scored N/A for that reason alone. A manifest may now
  describe its tools (`tools:` — `name`, one-line `summary`, argument names) and
  the prompt renders them under their server; with no `tools:` block it falls
  back to the names in `allowed_tools`, which most manifests already declare, and
  with neither the prompt is byte-identical to before. A declared tool must be
  permitted by `allowed_tools` / `denied_tools`, so a manifest can never
  advertise a call A-018 would block, and at most 12 tools per server are listed
  (`... and N more`) so a large server cannot quietly eat the context window.

## [0.17.3] — 2026-09-12

### Changed

- **A question asked about a decision is answered in the panel** (UX-04,
  `20260912-answers-in-the-panel`). `c` — *chat about this* — already left the
  request PENDING, but the agent's reply landed in the transcript, under
  whatever had arrived since, while the decision waited in the panel above it:
  the operator read one surface to answer another. The question and its answer
  now render **under the question that prompted them**, with *waiting for the
  agent…* while it is out. Only the task the panel asked about is routed back;
  every other reply belongs to the thread alone. The panel keeps the last two
  exchanges and trims a long answer, saying so — the transcript keeps every
  word. The exchange survives a refresh of the same decision and is dropped when
  a different one takes the panel.

### Added

- **The AgentBOM pins the governance it was assessed against** (AS-09,
  `20260912-governance-pack-pin`; operator answer 2026-09-11). The BOM pinned
  every capability — exact `@scope/name@version` refs, resolved in a signed
  catalog under a signing floor — while its one governance field, `spec.policy`,
  was a free string nothing in the tree read. `spec.governance` now takes pinned
  governance packs (the risks, scenarios and control map an agentset was
  assessed against) under the same rules: exact pins only, resolved against the
  catalog, reported as `unresolved_governance` and counted against the verdict,
  signed through the BOM's existing floor. `spec.policy` stays what it is — the
  Enterprise Contract policy applied at **install** — and the two can no longer
  drift: a `policy` written as a pack pin must also appear in `spec.governance`.
  Existing BOMs are unaffected (`governance` defaults to empty).

### Added

- **Every component image is built from a release tag, and verified**
  (`20260912-image-release-pipeline`, IN-11a). The package has had a pipeline
  since v0.15.0; the images had none — `acc-deploy.sh build` builds the working
  tree, nothing checked what came out, and a component reached quay only if
  someone remembered. `packaging/images/build-images.sh <tag>` exports
  `git archive <tag>` to the build host, builds each component with
  `--build-arg ACC_VERSION`, tags it `<prefix>:acc-<component>-<version>`, and
  **verifies** it: an image carrying the ACC package must report the release's
  version from inside, one without must start. A failure stages nothing; the
  `podman push` commands are printed, never run (pushing stays the operator's).
  The eight ACC-code images build at the release's version; the three MCP
  sidecars and `nats` / `redis` keep their pinned ones behind `--with-sidecars`
  / `--with-infra`, because a release must not renumber redis.
  `acc-agent-core` keeps its separate RPM-based pipeline, and
  `Containerfile.flavour` is a per-deployment bake — a test fails if a new
  production Containerfile is neither covered nor excluded.

### Fixed

- **The source agent image builds from a clean clone again** (IN-11e).
  `container/production/Containerfile.agent-core` copied `models.yaml`, which
  git does not track — it built from a developer's tree and failed from a fresh
  clone or a `git archive` of a tag. It bakes the shipped
  `models.yaml.example` now, as the RPM-based image already did; operators still
  override with a mount or `ACC_MODELS_PATH`.

## [0.17.2] — 2026-09-11

### Changed

- **On a system install the operator shares the service's state** (IN-07,
  operator decision 2026-09-11). The stack runs as the `acc` user and owns
  `/var/lib/acc`; the operator's own `acc` / `acc-cli` / `acc-pkg` resolve their
  state there too, and could not write it. The state tree is now setgid and
  group-writable for group `acc` (`2770`, spec and tmpfiles), the unit runs with
  `UMask=0002`, and the host commands clear the group-write bit of their umask
  when — and only when — their state is the system one. One tree: a package the
  operator installs with `acc-pkg` is the one the running stack sees. An
  operator joins with `sudo usermod -aG acc $USER`; until they have, `acc paths`
  and `acc-cli doctor --paths` say so. `/var/log/acc` stays group-readable only;
  `/etc/acc` is unchanged.
- **`docs/INSTALL.md` describes the RPM as it ships**: the two packages, the
  channel through the acc1 mirror or the Satellite (with its CA), signing, the
  by-file route for a host that cannot reach the lab (an EL9 build), the group,
  `systemctl` for the stack, and upgrading with the `acc --version` check. The
  MANUAL's "Getting started" follows. bb3 is no longer an RPM proof host — it
  consumes the agent image.

## [0.17.1] — 2026-09-11

### Fixed

- **An answered request no longer comes back in the Prompt pane.** The
  arbiter's HEARTBEAT lists a row as pending until its next beat after the
  decision, so the decision panel and the request region showed a request again
  — unfocused, for about 30 seconds — right after the operator had answered it.
  The v0.17.0 lighthouse smoke caught it on a destructive question, where a
  re-shown "run it" invites a second press. A request the pane published a
  decision for is now held back until the snapshot stops listing it; one whose
  decision failed to publish stays open. Applies to the panel, the region, a
  "yes", `/allow`, `/disallow` and a task grant alike.

## [0.17.0] — 2026-09-11

### Added

- **A destructive call is asked as a question, in the Prompt pane**
  (`20260911-question-envelope`, UX-02; operator answer 2026-09-11: *file
  deletion, data modification … are double checked as questions to the user*).
  An agent can now ask the operator a typed question: the text, the options, and
  for each one whether the action runs. It rides on the oversight row, so
  finality, the two-approver rule and the way a decision reaches a worker are
  unchanged; the chosen option comes back as `answer` on the same
  OVERSIGHT_DECISION, and an answer that does not fit the decision is refused.
  The first thing it asks: a call that **deletes or overwrites data**. That is
  judged by an exec skill's command (`rm`, `find -delete`, `git push --force`,
  `kubectl delete`, `DROP TABLE`, `shutil.rmtree`, …), a manifest's
  `destructive` / `destructive_tools`, or the name. Such a call is asked in
  every mode but PLAN — in AUTO too — at HIGH at least, and refused outright
  where there is no queue to ask. The question names what will be destroyed and
  is answered **on its own** in the decision panel: never batched, never covered
  by "allow for this task", never approved by "yes" or `/allow`, and always a
  double press. A call a destructive or CRITICAL gate let through is marked
  **critical** in the transcript and the session trace, and the answered
  question is journalled with who chose what. A gate that stops waiting now
  expires its row, so a late approval is refused instead of recorded for a call
  that never ran.

- **Every package is signed with its channel's key** (repo signing, operator
  answer 2026-09-11: *a must have*). Each channel has one GPG key, created once
  by lab-gitops `ansible/satellite-content/playbooks/channels.yml` and kept only
  in OpenBao, so a rebuilt lab gets the same key back and hosts keep trusting
  the channel. `packaging/rpm/sign-rpms.sh` signs on the build host inside a
  signer container with **no network** and its keyring on a **tmpfs** — the
  private key is piped in, never written to a disk, and every signature is
  checked against the channel's public key alone. The release pipeline signs
  both packages before publishing. `publish-satellite.sh` **refuses an unsigned
  package into a channel that carries a key**, checking against the key the
  channel itself serves, because a subscribed host is handed `gpgcheck=1` there.
  `--unsigned` exists only for a channel with no key yet.

## [0.16.0] — 2026-09-10

### Added

- **`acc-runtime` — the half of the package that belongs in a container**
  (`IN-11`). The RPM now splits: `acc-runtime` carries the vendored virtualenv,
  the commands and the data trees under `/usr/share/acc`; the full `acc` package
  adds the host layer on top (the configuration under `/etc/acc`, the state root,
  `acc-deploy`, the systemd unit and the `acc` system user) and requires the
  runtime. The host package is now 21 KB. In a pod those host parts are dead
  weight or worse: the unit drives podman-compose inside a container, the `acc`
  user is not the UID OpenShift assigns, and a `0750 acc:acc` state root is
  unwritable by it. Measured on a real image, an arbitrary UID runs the commands
  and reads the content.
- **The agent image can be built from the released RPM**
  (`container/production/Containerfile.agent-core-rpm`,
  `packaging/images/build-agent-rpm.sh`), so the version a host installs and the
  version a pod runs are the same NEVRA from the same channel. It installs
  `acc-runtime`, pins the version, keeps configuration out of the image, and runs
  under an arbitrary UID in group 0. The pipeline builds from a **tag**, then
  checks the package it carries, that `acc --version` agrees with it, that it
  runs as an arbitrary UID, and that `acc.agent` imports; pushing stays the
  operator's step.

  **Only this image.** The RPM vendors one dependency set while the other images
  each carry a hand-picked one — the web GUI installs ten packages and no ML,
  which is why it is 487 MB, and from the RPM it would be about 2.5 GB. The agent
  is the one component whose weight already matches, because it does embeddings.
  A test guards the decision rather than trusting it.

- **The release pipeline is one command** (`packaging/rpm/release-pipeline.sh`,
  driven by the `acc-package-release` skill). The internal Satellite is the
  distribution base, so a tag that is not in the channel is a release the hosts
  cannot get. The pipeline takes a tag the whole way: `git archive` of the **tag**
  (never the working tree) to the build host, build, refuse a package carrying
  CUDA or missing the layout, publish to the channel, then upgrade a real client
  **from the channel** and require `rpm -q` and `acc --version` to agree. That
  last check is why it exists: an upgrade once installed 0.14.4 and left the host
  running 0.14.3, and `rpm -q` alone called it a success. `RELEASE=2` rebuilds
  the same source as a new package, `--dry-run` says what would happen, and
  `--no-client` skips the proof and says so.

- **`acc-prompt` — the decision panel in the Prompt pane** (`UX-01`). When one
  request of one step is waiting, the Prompt pane now renders it in full: the
  question in the operator's terms, the numbered options, and **beside them what
  the highlighted option actually does** — its consequence, whether it is
  remembered for the task or asked again, the destination, the risk, and how many
  approvals it still needs. `PENDING 1/2` and who has approved show where the
  decision is made rather than only in the Compliance queue. `↑`/`↓` and `Enter`
  or the digit decide; a HIGH or CRITICAL approval still takes the key twice.
  `n` types a note onto the decision without leaving it, and `c` asks a question
  about the decision **while it stays pending** — a doubt no longer has to become
  a dismissal. `Esc` leaves it pending and `Ctrl+G` returns to it. A reply
  proposing several steps keeps the compact request region, which can approve all
  or take rows one at a time: depth for one decision, a list for many.
  `ACC_PROMPT_PANEL=0` sends everything to the compact region. No new signal — a
  decision still resolves through the same `_OversightAction` the Compliance
  queue uses.

### Changed

- **An approval can carry the operator's reason.** `OversightQueue.approve()`
  takes a `note` and keeps it on **that person's** approval record, so a
  two-approver row carries a reason per signature rather than one shared field;
  the agent's decision handler passes the wire's existing `reason` through on
  APPROVE instead of dropping it. Rejection is unchanged.

## [0.15.0] — 2026-09-09

### Added

- **ACC speaks the Risk Atlas Nexus vocabulary** (`20260908-asago-alignment`
  AS-01). asago — Red Hat's policy-to-controls loop, whose evaluation stage
  is OpenShift AI's EvalHub — keys everything it produces on IBM AI Atlas
  Nexus ids. A pinned, dated snapshot of those ids lives in
  `regulatory_layer/nexus/vocabulary.yaml`; framework controls carry
  `nexus_ids` (the NIST AI RMF catalog its own `nist-gv|mp|ms|mg-<n.m>`
  ids; the threat model its risks, in the withheld twin only); `acc/nexus.py`
  validates every id offline, indexes `nexus id → ACC controls`, and exports
  the mappings as an **SSSOM** TSV; `acc-cli compliance mappings | nexus <id>
  | coverage`; gap reports carry the ids per control. EU AI Act, ISO 42001
  and SOC 2 stay unmapped — the Nexus has no entities for them.
- **Drop an asago policy into ACC** (`acc-cli compliance risks
  risk-extraction.json`): for every risk asago's policy mapper extracted, the
  ACC controls and threats that carry the same Nexus id (or one of the
  risk's cross-mapped ids) and whether the deterministic gap analysis finds
  a loaded rule covering them; unanswered risks are named; `--json` is the
  record. `docs/HOWTO-asago-policy.md` is the end-to-end guide.
- **The two-approver hub gate, beside single approval**
  (`20260906-enterprise-brain-hub-scope` Phase 2b, HG-40.1 §2.5; operator
  decision 2026-09-07). A publish proposal into a **hub** whose note is
  **HIGH or CRITICAL** now asks for **two distinct operator-tier approvals**
  (`assistant_proposal.approvals_required`; the proposal says
  `[2 operator approvals]`); MEDIUM and below, and any destination inside the
  collective, keep the single decision D-013 made final. The oversight row
  carries `required_approvals` and an `approvals` record (who, tier, when):
  the first operator's approval is recorded and the row stays `PENDING 1/2`
  (CLI `oversight pending`, the Compliance queue, the heartbeat); the same
  person again — in any room, or the fan-out replay of one decision — is one
  approval; an approver below operator tier is refused on such a row; a
  reject at any point is final. The publish dispatcher re-checks the record
  fail-closed (two distinct people, all at operator tier) and journals
  `note_publish_refused` with the record otherwise. Decision-history
  statistics never feed the count.
- **The internal Satellite is the distribution base** for ACC packages
  (`20260909-acc-install` IN-10). `packaging/rpm/publish-satellite.sh` uploads a
  built RPM into the `acc-spearhead` repository of the `ACC` product, running
  `hammer` on the Satellite itself so no API credentials sit on the build host,
  and refusing a snapshot build unless `ALLOW_SNAPSHOT=1` says so on purpose.
  A spearhead build still never reaches a public repository; COPR is fed from the
  mirror only.
- **Semantic versions map onto RPM versions** (`packaging/rpm/version.py`). RPM
  cannot hold a semantic version directly — `-` is illegal in both fields and
  ordering is per field — so `0.15.0-rc.1` becomes Version `0.15.0`, Release
  `0.rc.1`, which sorts *below* the `1` of the release, and a build that is not
  the clean, tagged tree takes `0.<commit stamp>.g<sha>` and can never
  impersonate one in the channel. `RELEASE=2` covers a packaging-only rebuild of
  the same source. `rpm.labelCompare` is asserted on every ordering.

### Fixed

- **An upgrade could leave the host running the old code**
  (`20260909-acc-install`, found upgrading acc1 from 0.14.3 to 0.14.4 through the
  Satellite channel: `rpm -q acc` said 0.14.4 and `acc --version` said 0.14.3).
  The first `acc` run had written `.pyc` files into the venv — root can write
  there — owned by no package and using Python's default *timestamp*
  invalidation. RPM restores each packaged file's recorded mtime, so the new
  source never looked newer than the cache it was compared against and Python
  went on serving the old bytecode. The package now compiles the venv itself, so
  those exact paths are package-owned and an upgrade replaces them, and it
  compiles them **checked-hash**, so a cache that survives anyway is revalidated
  against the source it claims to cache rather than against a clock.

## [0.14.4] — 2026-09-09

### Added

- **`acc` — the one command an operator starts with** (`20260909-acc-install`
  IN-02, proposal 055). `acc` attaches the TUI to the running collective;
  when nothing answers on the bus it says so in one line (`start it with
  'acc stack up'`) and exits 3 instead of drawing an empty screen. `acc stack
  up|down|status` runs the deploy script from the host's ACC layout, `acc
  doctor` / `acc setup` delegate to `acc-cli`, `acc paths` prints where this
  host's ACC lives. `acc-cli --version` and `acc-pkg --version` exist
  (`acc-cli -v` stays verbose).
- **The RPM** (IN-06, artefacts). `packaging/rpm/`: `acc.spec` (a vendored
  virtualenv under `/usr/lib/acc/venv`; `/usr/bin/{acc,acc-cli,acc-pkg,
  acc-tui,acc-webgui,acc-deploy}`; `/etc/acc` with the four configs as
  `%config(noreplace)` and `acc.env` 0640 root:acc; `/usr/share/acc` = the
  wheel's data trees; `/var/lib/acc` owned by the `acc` system user), the
  `acc-stack.service` unit (`acc-deploy up --webgui` / `down` as `acc`,
  `NoNewPrivileges`, the layout in its environment), sysusers and tmpfiles,
  `build.sh` (wheel → `rpmbuild -ba`, `MOCK_ROOT` for other targets) and a
  README with the two channels (Satellite for the spearhead build, COPR fed
  from the mirror) and the proof order acc1 → bb3 → saturate3. The `acc`
  user never gains root: no sudoers entry, no capabilities, rootless podman
  under its own sub-uid range. `ACC_ENV_FILE` names the secrets file for
  the deploy script and the compose (default `.env` beside the configuration).
  The package is arch-specific: the vendored virtualenv carries compiled
  wheels (pydantic-core, LanceDB), which `rpmbuild` refuses in a `noarch`
  package. The spec pins the FHS directories and `build.sh` computes a clean
  `%dist`, because a build host may carry decorated macros of its own. The
  vendored virtualenv installs **CPU torch** from PyTorch's own index before
  the wheel resolves its dependencies: `sentence-transformers` (the local
  embedding fallback) makes `torch` a core dependency and the PyPI default
  pulls ~5 GB of CUDA wheels that a host running the collective in containers
  never executes; `%install` fails if any of them slip in anyway.
- **The data trees leave the checkout** (IN-05). The wheel now ships
  `roles/`, `skills/`, `mcps/`, `collectives/`, `container/production/`,
  `regulatory_layer/`, the `*.example` configs and `acc-deploy.sh` under
  `acc/_share` (`packaging/build_share.py`, run by `setup.py` at build
  time); `acc.paths.share()` finds that tree next to the package, after an
  operator's home and before `<prefix>/share/acc`. `acc-deploy.sh` reads
  `ACC_HOME` (configuration + state) and `ACC_SHARE` (the data trees) and
  exports `ACC_HOME_DIR` / `ACC_SHARE_DIR` / `ACC_IMAGE_PREFIX` for the
  compose file, whose host mounts and image names now interpolate them
  (default `../..` and `localhost`: a checkout behaves exactly as before);
  the version falls back to the package's when there is no git. The overlay
  generators (`collective.roles_to_compose`, `instances.cell_volumes`) emit
  the same interpolated layout, and everything the runtime writes (logs,
  workspaces, instances, `.acc-apply`) interpolates `ACC_STATE_DIR` —
  `ACC_STATE`, else beside the configuration. A first
  `setup` on a host with no configuration writes into `~/.config/acc/`,
  seeded from the shipped template, never into the template. `docs/INSTALL.md`
  is the install guide (wheel, checkout, the RPM's layout).
- **The first-run tour** (IN-09; the operator's remark that first-time users
  need a guided onboarding, in ACC's own terms). The first `acc` on a host
  with no configuration runs the guided setup (HG-08) and then a seven-step
  tour over the TUI: who you are here (principal, tier, ceiling), the
  Prompt and the operating mode (AUTO is never the default), the Board,
  Compliance with **one sample gate queued for you to decide** (nothing runs
  on it either way), your workspace and its trust, `/new-agent` and the
  signed AgentBOM (prod-locked), and what stayed at its floor. Once on an
  installed layout (a marker under `~/.config/acc`), on request via `acc
  tour`, never inside a developer's checkout unasked; skippable at any step.
- **Trusted directories** (IN-03 / IN-04). `acc` started in a directory
  proposes it as the session's workspace and asks once — `[y = this session
  / N / always / below = and everything under it]`; a `below` answer on a
  directory holding many repositories is confirmed a second time. The
  answer is recorded in `~/.config/acc/trust.yaml` (path, scope, decision,
  since, by = the resolved principal; a "no" is remembered too), the
  directory rides the session as `ACC_WORKSPACE_HOST_DIR` — the D-007 mount
  — with the `.acc-workspace-trust` sentinel the cells check written on
  grant, `acc stack up` mounts a trusted current directory, and the
  Select-Directory dialog opens there. A directory never trusted is never
  mounted, never read by an `fs_*` skill, never selected. `acc-cli
  workspace list|check|trust [--below]|deny|revoke` manages the record;
  `--workspace <dir>` / `--no-workspace` on `acc`. The filesystem root, the
  user's home itself and ACC's own home are never proposed.
- **One discovery rule for where ACC lives** (`acc/paths.py`, IN-01). Every
  default that was relative to the current directory — `acc-config.yaml`,
  `models.yaml`, the roles root (which had two different defaults), the
  skills and mcps trees — now asks one rule: `$ACC_HOME`, else
  `~/.config/acc` when it holds `acc-config.yaml`, else `/etc/acc`, else the
  checkout the current directory is in, else the legacy default. Environment
  variables keep winning; a developer inside a checkout sees no change; a
  container's `/app/...` is just a home the image sets. `acc-cli doctor
  --paths` prints each resolved path with its source (`env` / `home` /
  `share` / `checkout` / `cwd` / `default`). This is why `acc-cli` and
  `acc-pkg` worked inside the checkout and nowhere else.

### Fixed

- **Discovery survives a candidate it may not read** (`20260909-acc-install`,
  found by the first install on acc1). `/etc/acc` is `root:acc`, so an operator
  outside that group cannot `stat` inside it and `acc paths` died with a
  `PermissionError` instead of moving on to the next candidate. Every probe in
  `acc.paths` now treats an unreadable candidate as "not ours". The package
  also makes `/etc/acc` traversable (0755 root:acc): the four `*.yaml` are
  already 0644 and the operator's own `acc` must read them without joining
  group `acc`; `acc.env`, the secrets, stays 0640 root:acc.

## [0.14.3] — 2026-09-07

### Added

- **Plan steps run as the person whose plan it is**
  (`20260906-principal-category-ceiling`, the task it left for a separate
  change; D-017's second gap). The executor's step `TASK_ASSIGN` now carries
  the plan's attribution — `requested_by`, subject, source, tier, **ceiling**,
  channel, scope (`attribution.ATTRIBUTION_KEYS`, `inherit_attribution`) — on
  every dispatch, fan-out member and re-issue. So D-014 holds one hop down (a
  requester's step is refused above the requester's ceiling, not run under
  the role's grants alone), the step's episode lands in the requester's
  memory scope, and the note distilled from it carries their ceiling instead
  of reading CRITICAL and hiding from them. A step that names its own
  requester keeps it; an unattributed plan keeps its wire shape.

### Changed

- **`acc-cli plan submit` stamps the full attribution** of the submitting
  principal (it stamped `requested_by` alone since v0.14.2), as surface `cli`;
  `cli` is a **pooled** memory source like `tui` and `webgui`, so the
  operator's plan work is not isolated from their other work.

## [0.14.2] — 2026-09-07

### Added

- **Per-requester views** (`20260906-enterprise-brain-hub-scope` item 4,
  HG-40.1b). The shared surfaces showed the whole collective to anyone who
  could open them. One policy now applies everywhere (`work_board.visible_to`
  / `filter_snapshot`): an **operator sees everything**; anyone else sees
  the items **they asked for** — matched by person, scope suffix dropped —
  and nothing unattributed (the operator's own). Applied by the TUI Board,
  Compliance (pending queue and decision history) and Comms, and by the Web
  GUI board, snapshot and WebSocket (each socket receives its principal's
  view). For it to be decidable the requester now reaches every view source:
  the observer's signal log, the plan snapshot, `acc-cli plan submit`
  (stamps the submitting principal) and the executor's heartbeat summaries.

### Fixed

- **The Board never saw a single prompt task live.** The TUI observer only
  logs signal types it has a handler for, and it had none for `TASK_ASSIGN`,
  so the Board's single-task source (`20260903-work-board-tui` 1.2) only
  worked in tests that seed the log. A handler is registered, and the
  signal ring holds 300 entries instead of 30 (one task's progress lines plus
  a six-agent collective's heartbeats evicted a 30-entry ring in under a
  minute); Comms still renders the last 30.
- **Web GUI prompts were attributed to the server's OS user.** Since v0.13.0
  the inherited TUI attribution stamped `system:<server user>` on every web
  prompt; the Web GUI now stamps its own session (`webgui:<user>`, the
  session's tier and ceiling, `requester_source=webgui`).

## [0.14.1] — 2026-09-07

The hub curator (HG-40.1b Phase 2, #362): the enterprise brain's only agent,
and hub promotions approved at operator tier only.

### Added

- **The hub curator** (`20260906-enterprise-brain-hub-scope` Phase 2, HG-40.1b
  item 11). A control role (`roles/hub_curator`) with no chat surface and no
  skills that, every `curate_interval_s`, looks at the shared tiers of the
  instances bound to its hub and queues one publish proposal into the hub's
  enterprise tier per note that rests on two people, is past probation and is
  not in the hub yet (a note proposed once is not re-proposed for a week).
  People approve. Roles gain `chat_surface` (a role without one drops every
  `TASK_ASSIGN`) and `curate_interval_s`. The curator ships in `roles/` (the
  operator's catalogue knows it); it is not in the signed control-roles pack.
- **Hub promotions need an operator-tier approver.** Every decision surface
  (TUI, Web GUI, `acc-cli oversight approve`) now stamps `approver_tier`;
  a publish proposal into `hub:<cid>` is refused, and journalled as
  `note_publish_refused`, unless the approver is at operator tier (fail
  closed for a surface that sends no tier). Ordinary destinations are
  unchanged.

### Changed

### Fixed

## [0.14.0] — 2026-09-07

The enterprise brain (HG-40.1b Phase 1, #359): a hub memory scope as the only
cross-instance read path, and the information rule enforced at every memory
boundary. Minor bump: memory retrieval now filters by the requester's ceiling.

### Added

- **The enterprise brain: a hub memory scope** (`20260906-enterprise-brain-hub-scope`,
  HG-40.1b Phase 1). A publish proposal may name `hub:<hub collective id>`
  as its destination; on approval the note lands in the hub's **enterprise
  tier** under the hub's collective id, which every instance bound to that
  hub (`hub_collective_id`) reads on the prompt path — the only
  cross-instance read path (instances never read each other's shared
  tiers). `acc-cli memory notes --hub`, `memory propose --to …`
  (queues a publish proposal from the cache; a person approves),
  `memory curate --hub … [--propose]` (the curator's job by hand: shared
  notes across the bound instances that meet quorum and are past
  probation); `memory forget` unpublishes from the hub too.
- **The information rule is enforced.** A memory note carries the highest
  category ceiling among its source tasks (an unattributed source counts as
  the operator's, CRITICAL); hot-cache entries and published copies carry
  it; the prompt-path read skips any note above the requester's ceiling —
  at every boundary, hub included. Cache entries also carry the note id and
  the people behind it, so a note can be proposed from the cache alone.

### Changed

### Fixed

- **Two instances on one host collided on container names.** The compose
  renderer names cells by role; an instance's overlay now prefixes every
  service and container name with the instance id (`acc-<id>-analyst-1`).
  Found by the HG-40.1b Phase 2 run, which brought up two instances and got
  one set of cells.
- **`acc-cli memory forget` never had a vector backend.** `_backends()` read a
  misspelt config attribute (`cfg.vector.path`), so every erasure was refused
  with "no vector backend"; it now opens `vector_db.lancedb_path`, and its
  diagnostics go to stderr so `--json` output stays parseable.

## [0.13.1] — 2026-09-06

One fix from HG-40.1a Phase 2 on lighthouse (#356): instances run under
rootless podman.

### Fixed

- **Instance cells could not write their roots under rootless podman.** The
  cells now mount `lancedb/` and `trace/` with `U,z` like the base volumes
  (the cell's sub-uid owns them on start), `overlays/` read-only (the
  operator's to edit) and do not mount `sessions/` (the TUI's, on the host);
  the first lighthouse run of v0.13.0 crash-looped every cell on
  `Permission denied: …/lancedb/<aid>`. Reading a cell-owned root from the
  host is `podman unshare`.

## [0.13.0] — 2026-09-06

Instances (HG-40.1a, #354): a collective bound to an owner, a posture and its
own state, and a TUI that carries its owner. Minor bump: new surface, new
attribution on every TUI prompt.

### Added

- **Instances** (`20260906-acc-instance`, HG-40.1a). A collective bound to
  an **owner** (a principal the substrate vouches for), a **posture** (a
  deployment profile) and its **own state roots** — LanceDB, sessions, trace,
  overlays — under `instances/<id>/`, with the instance id as the collective
  id. `acc-cli instance create|list|show|archive|export|import|synth|env`;
  `./acc-deploy.sh instance up|down|synth <id>` runs it beside the base stack
  with the instance's environment and mount (`roles_to_compose(extra_env=,
  extra_volumes=)`); cells read their overlay dir from `ACC_COLLECTIVE_DIR`.
  `export` carries the definition (installed set, overlays, posture), never
  state, and says so; the signature field is reserved.
- **The TUI carries its owner.** Decisions and board actions are stamped with
  the resolved principal (`system:<user>`, `kubernetes:<sa>`) instead of
  `tui:anonymous`, and every prompt from the TUI is attributed
  (`requested_by`, tier, ceiling; memory source stays `tui`). An
  unattributed TUI still works.

### Changed

### Fixed

## [0.12.1] — 2026-09-06

Two fixes from the v0.12.0 lighthouse smokes (#351).

### Fixed

- **A lost LLM connection no longer strands a task** (found by the v0.12.0
  fold smoke on lighthouse). `process_task` raising inside the task loop used
  to escape the bus callback with no `TASK_COMPLETE`, so a PLAN step whose
  member lost its gateway connection stayed RUNNING for good; the task now
  ends as a **blocked completion** carrying `task_error: <type>: <message>`,
  and the executor cascades. The OpenAI-compatible backend also retries a
  broken transport (`httpx.HTTPError`, e.g. "Server disconnected without
  sending a response") like a timeout and raises a typed `LLMCallError`
  after the attempts are gone.
- **Board: a member folded under its step shows the step's role** when the
  cluster topology row carries no `target_role` (the observer never learns
  it).

## [0.12.0] — 2026-09-06

The governance floor under multi-user deployments (#348, D-014) and the work
board's durability (#349). Minor bump: compat-endpoint callers change behaviour.

### Added

- **Per-principal category ceiling (D-014,
  `20260906-principal-category-ceiling`).** Every principal now carries a
  ceiling on the `LOW < MEDIUM < HIGH < CRITICAL` scale, defaulting from the
  tier (`viewer` LOW, `requester` **MEDIUM**, `operator` CRITICAL) and
  narrowable per admission (`acc-cli access admit --ceiling`,
  `Grant.ceiling` in `access.yaml`; never widenable). Admitting surfaces
  stamp `requester_ceiling` on the task; `identity.ceiling_of()` reads it
  back with a tier fallback and no ceiling for unattributed work. In
  `capability_dispatch` an invocation above the ceiling is **refused before
  any escalation or gate** (no oversight row); in the cognitive core an
  assistant proposal above it is dropped with a line in the reasoning trace.
  `access list/check/whoami` show the ceiling.
- **Work board Phase 2 — durability** (`20260903-work-board-tui`). Every PLAN
  step transition is a `KIND_PLAN_STEP` tracelog record (session
  `plan-<plan_id>`); the executor mirrors each broadcast body to Redis under
  `acc:plan:<cid>:<plan_id>` for 24 h; the arbiter heartbeat carries
  `active_plans` summaries and the TUI / WebGUI observer cold-starts the Board
  from them when it joins after the PLAN was broadcast.

### Changed

- **Board: members fold into their step.** A cluster member whose task id
  carries a plan step's prefix is shown under the step (`parent`, `plan_id`,
  `step_id`; the step card counts `members`) instead of as a second cluster —
  including a finished member the topology no longer lists, which used to
  appear as a solo DONE task with an empty role.

- **OpenAI-compatible endpoint callers are requesters at MEDIUM.** A role
  reached through `ACC_COMPAT_API_KEYS` can no longer run a HIGH skill or
  queue an INFUSE / ROLE_UPDATE / PUBLISH proposal on the key's word; the
  caller's attribution now also carries `requester_tier`.

### Fixed

## [0.11.4] — 2026-09-06

One fix, found by the v0.11.3 Prompt-pane smoke on lighthouse (#345).

### Fixed

- **`acc-cli oversight submit` produced one row per agent.** Every agent
  subscribes to `oversight.submit` (deliberately — decisions must reach all)
  and each minted its own id, so one synthetic submit showed up as N pending
  rows on an N-agent collective (four on lighthouse, 2026-09-06). The CLI now
  mints the `oversight_id` and sends it; `HumanOversightQueue.submit` accepts
  an explicit id and leaves an existing row untouched; an agent that receives
  a submit without an id derives the same UUID5 from the event on every agent.
  The CLI's stale "the arbiter must subscribe" note is gone.

## [0.11.3] — 2026-09-06

The three oversight-queue warts found by the v0.11.1 Prompt-pane smokes (#343).

### Changed

- **A decision on an oversight row is final.** `HumanOversightQueue.approve` /
  `reject` now return a bool and refuse a row that is already decided the
  other way (or EXPIRED): the first decision stands, a late or conflicting
  one is logged and dropped, and the agent handler skips the dispatch. The
  same decision arriving again (every agent applies it) is an idempotent
  no-op that keeps the first approver. Before, a REJECT after an APPROVE
  flipped the row, and a late APPROVE on an expired gate would have
  dispatched (lighthouse 2026-09-05).

### Fixed

- **The DECISION HISTORY showed one row per agent.** Every agent applies the
  same `OVERSIGHT_DECISION`, and each pushed the id onto the decided list, so
  a six-agent collective showed six copies of one decision. `_push_decided`
  removes an earlier copy before pushing, and `recent_decisions` de-duplicates
  a list written before the fix.
- **`acc-cli oversight pending` truncated ids that `approve` / `reject` then
  could not find.** The table prints the full id, and `approve` / `reject`
  accept a unique prefix, resolved against the next arbiter heartbeat; an
  ambiguous or unknown prefix is an error, never a guess. A cleanup loop that
  fed the old table's ids back in had every reject answered "item not found"
  while the CLI printed "published".

## [0.11.2] — 2026-09-05

One fix, found by the v0.11.1 Prompt-pane approve/deny smoke on lighthouse.

### Fixed

- **Proposal rationale, outcome notices and TASK_PROGRESS never reached the
  TUI observer.** `NATSBackend.publish` takes JSON *bytes* and msgpack-packs
  them; the assistant-proposal publishers (pending payload, outcomes, the
  infuse continuation) and the TASK_PROGRESS emitter hand it a **dict**, so
  a msgpack *map* went on the wire. Agents tolerate that (`_payload_bytes`),
  the observer's `unpackb → json.loads` does not — on lighthouse the hub
  counted 81 decode errors and the Prompt pane showed the generic gate card
  (no rationale, one request per row instead of per reply) and no live
  progress line. The backend now normalises any non-bytes payload to JSON
  bytes, and the observer accepts a map from an older agent. Found by the
  v0.11.1 Prompt-pane approve/deny smoke (2026-09-05).
## [0.11.1] — 2026-09-05

The work board (HG-39: `PLAN_STEP_CONTROL`, the TUI Board, the WebGUI kanban)
and the TUI profiles (`acc-tui --profile user|operator`, one screen registry),
both merged after v0.11.0. The three work-board design questions were answered
by the operator on 2026-09-05 and recorded in `20260903-work-board-tui/proposal.md`.

### Added

- **The Board in the WebGUI.** A real kanban — five columns of cards over the
  same pure projection the TUI Board renders (`GET /api/board/{cid}`), with
  Cancel / Retry / Reassign buttons that publish `PLAN_STEP_CONTROL` or
  `TASK_CANCEL` through `POST /api/board/control` with the logged-in
  principal as `actor` — the WebGUI is the surface where an intervention can
  be attributed. Re-fetched on every WebSocket snapshot push. Nobody drags a
  card to Done. `openspec/changes/20260903-work-board-webgui`.

- **The Board — work in flight, and the interventions a human may make.**
  A new TUI screen (`Ctrl+A` + digit / `Ctrl+P`, on both profiles) listing
  what the runtime is doing under QUEUED · RUNNING · BLOCKED · DONE · FAILED:
  PLAN DAG steps (with reviewer iteration and critique), cluster fan-out
  members, single prompt tasks, and the oversight gates that block them — the
  join between a step's task and its pending gate the runtime never made.
  `c` cancel / `r` retry / `a` reassign publish the new **`PLAN_STEP_CONTROL`**
  signal that the arbiter's `PlanExecutor.on_step_control` applies (cancel
  sends `TASK_CANCEL` to a running agent and skips dependents; retry resets a
  failed / cancelled step and its skipped dependents; reassign retries under a
  new role; all idempotent); `g` goes to the Prompt pane to answer the gate.
  The projection is one pure function (`acc/work_board.py`) shared with the
  WebGUI board (`20260903-work-board-webgui`). Nobody drags a card to Done.
  `openspec/changes/20260903-work-board-tui` (HG-39).

- **`acc-tui --profile user|operator`** (`ACC_TUI_PROFILE`). `operator` is
  today's TUI byte for byte and stays the default. `user` puts only
  **Prompt** and **Compliance** on the strip and opens on Prompt — the
  conversation and its decisions live in the Prompt pane since 0.11.0, and
  Compliance keeps the record and history; the other nine screens are one
  `Ctrl+A` chord (or `Ctrl+P`) away. A profile is a view choice: nothing about
  what agents may do, what is asked, or what Compliance records differs.
  Passed through the container stack as `ACC_TUI_PROFILE`. An unknown value
  falls back to `operator` with a warning.
  `openspec/changes/20260902-tui-profiles` Phase 1b.

- **One registry for TUI screens.** `acc/tui/registry.py` is now the only place
  a screen is declared (name, digit, label, class, help id, whether it receives
  snapshots). The nav strip and its bindings, `ACCTUIApp.SCREENS` (aliases
  included), the `?` help map and the snapshot fan-out all derive from it;
  the four hand-maintained copies are gone. `tests/test_screen_registry.py`
  fails if a screen class declares a `snapshot` reactive without being
  registered for it — the class of bug that left the Prompt pane without
  snapshots for months (#321), and that still had **Diagnostics** unfed until
  this change. The operator-facing strip is unchanged.
  `openspec/changes/20260902-tui-profiles` Phase 1a.

### Changed

### Fixed

- **`acc-webgui` could not import its own app since v0.8.0.** `routes_attachments`
  (image input) declares an `UploadFile`, and FastAPI refuses to build that route
  unless `python-multipart` is installed — the `webgui` extra never declared it and
  `Containerfile.webgui` installs its deps by an explicit list that omitted it, so
  `create_app()` raised at start-up in the shipped image (verified against the
  v0.10.2 image on lighthouse during the v0.11.1 smoke). Both now carry
  `python-multipart>=0.0.13`.

- **The Comms ACTIVE PLAN DAG never moved.** The arbiter re-broadcasts the
  PLAN with `step_progress` on every transition, but the TUI observer only
  initialised every step to PENDING and, on a re-broadcast, "preserved
  progress" — it never read the field. It does now (and learns `CANCELLED`,
  `step_tasks`, `step_meta`). Same bug class as #321.

## [0.11.0] — 2026-09-03

### Added

- **The assistant's own prompt says what is actually asked.**
  `roles/assistant/role.yaml` no longer tells the model that infusion
  "ALWAYS routes through the Compliance queue" or that "HIGH-risk skills are
  oversight-gated"; it now states the rule the runtime enforces since D-011:
  a curated infuse / spawn / route executes under `AUTO` / `ACCEPT_EDITS`
  (an unsigned pack is refused), system access and acting in the operator's
  name are asked in the Prompt pane, an ungranted skill is asked as an
  escalation, and the model should give a one-line reason so the operator
  can decide. Reasoning-affecting role edit — see the PR for the bench run.
  Also: `docs/WORKFLOW_infusion_to_prompt.md` §3 (the spawn path and where
  the decision is made) and `acc/tui/help/prompt.md` (the permission request,
  keys, outcome lines, `/done`).
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.6.

### Added

- **Outcomes and continuation replies land in the Prompt thread.** What
  became of a proposal was a log line in a container. The agents now stamp
  their outcome notices (`infuse_completed`, `proposal_dispatch_failed`) with
  `ASSISTANT_PROPOSAL_OUTCOME`, and the arbiter publishes a `reconcile_result`
  (assigned / unmet) after a reconcile that did or could not do something; the
  TUI observer keeps them on the snapshot and the Prompt pane renders each
  once as a `system` line — *"✓ installed @acc/redhat-sre-roles@0.1.0"*,
  *"✓ spawned product_security_advisor → worker-00"*, *"✗ spawn …: no dormant
  worker — raise `worker_pool` … or run `./acc-deploy.sh apply
  worker-pool`"*. After a reply the pane **holds the thread**: a later
  TASK_COMPLETE on the same task id (the infuse continuation) is delivered
  through a new follow-up listener registry on the observer and appended under
  the originating exchange (`↩`), instead of being dropped as "already
  received". The thread is released on the next send or `/done`.
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.5.

- **The permission request lives in the Prompt pane.** The 044 B8 gate-card
  region is now a focusable **PermissionRequest**: when a gate arrives it takes
  focus (the pop-up, refitted to the pane), shows one request per originating
  reply — every step with the assistant's own rationale and the operator's
  goal — and offers numbered options by what it is: a proposal batch
  (`1 approve all · 2 reject all · a/d this row`), a capability gate
  (`1 allow once · 2 allow for this task · 3 deny`), an escalation (`1 allow
  for this task · 2 deny`), a publication (`1 approve · 2 reject`). HIGH /
  CRITICAL approvals take the key twice (inline confirm). `Esc` leaves
  everything pending and hands focus back; `Ctrl+G` returns; `r` prefills
  `/oversight reject <id> ` for a reason. "Allow for this task" is a pane-held
  grant keyed `(task, kind, target)`; later matching gates resolve themselves
  with reason `allowed-for-task` — still a row. Every option posts the same
  `_OversightAction` as Compliance, which keeps the record. `/oversight
  pending|approve|reject` is wired in the pane. The observer now routes the
  assistant's `ASSISTANT_PROPOSAL` payload (stamped with a `signal_type`) onto
  the snapshot so the *why* reaches the pane. `ACC_PROMPT_PERMISSION_REGION=0`
  degrades to the plain card.
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.4.

- **An off-role skill or MCP tool is now a question, not a bare refusal.**
  When the enforcing A-017 / A-018 guard would refuse an invocation on the
  role's side (not in `allowed_skills` / `allowed_mcps`, a missing
  `requires_action`, above the role's risk ceiling) and an oversight queue is
  present, the dispatcher submits an `ESCALATION …` row naming the missing
  grant and blocks on it; on APPROVE the role is widened for **that one call**
  (a `model_copy` — the role definition is untouched) and the call runs
  without a second category question. REJECT, EXPIRED, headless and "no
  queue" all still refuse. A manifest's own `denied_tools` sandbox is never
  escalated. Operator decision 2026-09-02 (D-011).
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.2b.

- **Gate categories: system access and acting-on-behalf are asked under
  `AUTO`.** Two optional flags on skill and MCP manifests, `system_access`
  and `acts_on_behalf`, orthogonal to `risk_level`; a manifest that declares
  neither inherits from a name table (`shell`, `exec`, `fs_write`, `deploy`…
  / `send`, `post`, `publish`, `mail`…) so a third-party skill cannot escape
  by omission, and a declared `false` opts out. `should_gate_invocation`
  gates either category in `AUTO` and `ACCEPT_EDITS` (CRITICAL and
  `ASK_PERMISSIONS` unchanged). The oversight row leads with the category
  (`SYSTEM-ACCESS skill shell_exec: …`) and carries the manifest's own risk
  instead of a blanket CRITICAL. Declared on `shell_exec`, `python_exec`,
  `fs_write` (system access) and `telegram_send`, `slack_post`,
  `mattermost_post` (acts on behalf); `google_workspace` tool names such as
  `gmail_send` fall to the name table. **Behaviour change for the
  assistant:** `shell_exec` / `python_exec` were admitted silently under
  `AUTO` at HIGH; they are now asked — in the Prompt pane once 1.4 lands, in
  Compliance until then.
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.2.

- **Auto-executed proposals are tracked as `AUTO_APPROVED` oversight rows.**
  Since the dispatch change below, a curated infuse / spawn / route under
  `AUTO` or `ACCEPT_EDITS` left only a log line. Now the agent's EXECUTE branch
  records a row on the oversight queue that is born resolved — status
  `AUTO_APPROVED`, `approver_id = policy:<mode>`, `outcome` `dispatched` /
  `dispatch_failed` — and a `KIND_OVERSIGHT` tracelog record that outlives the
  queue's TTL. The queue keeps a capped, newest-first **decided list** (human
  and policy alike; decided rows now live 24 h in Redis instead of the gate
  window), the arbiter HEARTBEAT carries it as `oversight_recent_items`, and
  the Compliance pane gains a **DECISION HISTORY** table under the pending
  queue with the approver in a `By` column. No `OVERSIGHT_DECISION` is
  published for an auto row (that signal would re-dispatch on every agent),
  and the reward harness ignores `policy:*` approvers so a mode cannot score
  its own decisions as operator praise.
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals` 1.3.

### Changed

- **`AUTO` / `ACCEPT_EDITS` now execute a curated infuse and a spawn; only
  `ASK_PERMISSIONS` asks.** `PROPOSAL_INFUSE` leaves `_NEVER_AUTOEXEC`
  (`acc/assistant_proposal.py`); `SPAWN` and `INFUSE` join `ROUTE` in the
  `ACCEPT_EDITS` auto-execute set; `ROLE_UPDATE` (changes what a role *may
  do*) still queues below `AUTO`; `PUBLISH` and `ROLE_GAP` are unchanged. This
  deliberately reverses the Stage 1.4 decision ("INFUSE always routes through
  the Compliance pane", `7f49a9e`) and retires its dev-mode escape: the trust
  anchor is the catalog's `required_signer` verified at install, and a human
  click cannot make an unsigned pack signed — a signing-floor failure is now
  **refused** (`proposal_dispatch_failed` notice with the installer's reason),
  never queued. `decide_dispatch` keeps its `operator_mode` kwarg for
  call-site compatibility and ignores it; `allow_unsigned` stays dev-only at
  the installer. Operator direction 2026-09-02; D-011 in `docs/DECISIONS.md`;
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals`
  Phase 1.1. Tracking of auto-executed proposals as `AUTO_APPROVED` rows is
  the **Added** entry above (1.3).

### Fixed

- **Approvals reach the Prompt pane, and an approved spawn actually spawns.**
  Lighthouse 2026-09-02: the assistant proposed `@acc/redhat-sre-roles`, the
  operator typed "approved" in the Prompt pane, then approved both gates in
  Compliance — and nothing happened, in `ASK_PERMISSIONS` and in `AUTO`. Two
  independent breaks. (1) `ACCTUIApp._apply_snapshot` never listed the Prompt
  screen, so the inline GATE CARD / `/allow` / "approved"-resolves-the-gate
  path from proposal 044 B8 never received a snapshot: no card, "Clusters: 0",
  and the operator's "approved" went to the LLM as a prompt. (2) The arbiter's
  `_on_reconcile` discarded the `collective.reconcile` payload that named the
  approved role and re-read `collective.yaml` — which the agent containers do
  not mount — so desired state was always empty ("0 assigning", no error). The
  arbiter now records trigger-named slots and merges them into the spec on
  every reconcile; a bare `{}` nudge stays inert. Follow-up design (one review
  per reply in the pane, outcomes reported into the thread):
  `openspec/changes/20260902-assistant-autonomy-prompt-pane-approvals`.

## [0.10.2] — 2026-09-01

### Fixed

- **`acc-pkg install` / `verify` now pass the sigstore bundle in keyless mode.**
  `verify_pkg()` already used `cosign verify-blob --bundle` when handed a bundle,
  but the CLI never discovered or forwarded it: `install` only defaulted
  `--signature` to `<pkg>.sig` and `verify` required it, so both handed cosign a
  detached signature in keyless mode — which cosign refuses (*"provide a key …
  or a bundle with --bundle"*). Keyless verification of a signed catalog package
  could therefore never succeed via the CLI, even though the bundle sat next to
  the `.sig` and verified fine. The CLI now auto-discovers `<pkg>.bundle` (and
  accepts an explicit `--bundle`), and the signing-floor check is satisfied by
  either a detached signature or a bundle. Keypair mode is unchanged.

## [0.10.1] — 2026-08-31

### Fixed

- **Removed references to a document the public mirror does not carry.** The
  threat model is withheld from `flg77/acc`; fourteen pointers to it survived
  elsewhere — a generated doc, its generator, a test, a module docstring and
  four CHANGELOG lines — so the promoted build carried dead links and named a
  private document repeatedly.

  Fixed here rather than patched in the curated mirror tree on purpose:
  `docs/tool-catalog.md` is generated and has a drift test asserting it matches
  its generator, so a mirror-only edit would have shipped a failing test on
  every promote. Earlier CHANGELOG entries were **de-linked, not rewritten** — a
  release note is a historical record.

  The threat model keeps its own identifiers; only the pointers into it from
  publicly-shipped files are gone.

## [0.10.0] — 2026-08-31

### Added

- **Conversational turn continuity — the wire**
  (`20260825-conversational-turn-continuity`, RP-02 Phase 1). ACC had no
  continuity anywhere: `PromptChannel` was `send()` → `receive()` over one
  TASK_ASSIGN/TASK_COMPLETE pair, and while the agent *read* `session_id`
  off the payload with a `task_id` fallback, **no channel ever set it** — so
  every prompt was a session of exactly one turn. The TUI screen had held a
  real session id all along and never sent it.

  That is a model-tier problem before it is an ergonomic one. With no
  continuity each turn must be self-contained — re-derive the intent,
  reconstruct where in the task you are, hold the remaining plan, emit a
  correct marker, all in one pass with no memory of the question you just
  asked — and ACC handed that identical shape to a frontier model and to a
  3B-class model on an edge box. `session_id` now travels on the contract
  (`PromptChannel.send`, TUI, Slack, WebGUI by inheritance) and
  [`acc.thread_continuity`](acc/thread_continuity.py) replays earlier turns
  into the user message.

  Three properties are load-bearing. **A channel names a thread; it never
  supplies one** — the replay is read from the durable tracelog, so DS-01's
  *model-visible means logged* holds by construction rather than by review;
  a client-supplied transcript would be model-visible text with no durable
  origin. **Scope is enforced at assembly**, on the same
  [`acc.memory_scope`](acc/memory_scope.py) key episodes use, so continuity
  cannot reopen the cross-requester path v0.9.0's attributed memory just
  closed; a thread whose scope does not match replays *empty* — never
  partially, and never as an error that would confirm it exists. Records
  written before this shipped carry no scope and are never replayed: a
  record that never had an owner must not acquire one by being read.

  **A guardrail-blocked turn is dropped whole, prompt included.** Replaying
  the prompt a guardrail or Cat-A refused would put it back in front of the
  model on the next turn, which is a block that lasts exactly one turn.

  Opt-in per role via `RoleDefinitionConfig.thread_continuity` (default
  `False`, set only on `roles/assistant/role.yaml`); a role without it
  assembles a byte-identical prompt to before. `ACC_THREAD_TURNS` (6) and
  `ACC_THREAD_CHARS` (4000) bound the replay and are **a stopgap, labelled
  as one in the code**: ACC still has no context compaction, so an uncapped
  thread is a context-overflow bug aimed at the smallest deployments.
  `ACC_THREAD_CONTINUITY=0` is a kill switch, not a feature gate.
  `sessions.context_for()` gains `max_chars`, trimming from the front so the
  newest turns survive.

  **Not shipped: the measurement.** RP-02's G4 — a 3B model completing a
  conversation end-to-end, *measured* — is not demonstrated. `GoldenPrompt`
  is single-turn by construction (`extra="forbid"`, one `prompt` field) and
  four runners would have to honour a multi-turn form, so the two-turn
  golden prompt is its own change. Phase 1 makes the small-model claim
  possible; it does not make it measured, and should not be cited as
  evidence for it.

- **Model-visible means logged — the prompt corpus as evidence (DS-01).**
  The audit chain recorded what the runtime *decided* (Cat-A verdict,
  guardrail violations, outcome) but never what the model was *shown* — so
  an incident could not be reconstructed and EU AI Act Art. 12 was answered
  for decisions, not inputs. [`acc.prompt_record`](acc/prompt_record.py)
  digests every ``(system, user)`` corpus under a length-prefixed framing
  and [`AuditRecord.prompt_records`](acc/audit.py) carries them, so they are
  covered by the record's `evidence_hash` and the HMAC chain — tamper-evident
  on the same terms as everything else. **Enforced at construction**, not at
  each call site: ACC instantiates a concrete LLM backend in exactly two
  places — `acc.config.build_llm_backend` (which `llm_failover.backend_for_entry`
  deliberately routes through) and `acc.cli.llm_cmd._build_llm_only` (a
  duplicate that keeps LanceDB/pymilvus out of the CLI image) — and both now
  wrap their result, with a test pinning the set so a third cannot appear
  unrecorded. This closes the three paths that previously reached a model with
  *no* audit record at all: the failover chain, memory reflection, and
  `acc-cli llm`. Prompts are tagged with their
  call path via a ContextVar, because the agent shares one backend between
  its task loop and its out-of-band reflection loop; the audit drain is
  scoped so a reflection pass cannot be attributed to the next task.
  **Digest-only by default** — full prompt text is retained only under
  `ACC_PROMPT_RECORD_FULL`, since a byte-faithful record of everything a
  model saw is also a record of everything it was given. See ACC Roadmap:
  *DS-01*.

- **Generated, CI-verified model-facing capability catalog (DS-04).**
  [`tools/gen_tool_catalog.py`](tools/gen_tool_catalog.py) **boots** the
  skill and MCP registries — importing adapters, deep-merging `_base`
  defaults, validating the Pydantic manifests — and writes
  [`docs/tool-catalog.md`](docs/tool-catalog.md). A completeness guard globs
  `skills/*/` and `mcps/*/` and fails if anything on disk did not reach the
  registry, turning `load_from()`'s deliberate log-and-drop into a red build
  (correct at runtime, dangerous at inventory time). Current surface: 55
  skills, 12 MCP servers — **5 of which carry `allowed_tools: []`**, i.e.
  their tool surface is owned by an upstream and can grow between runs with
  no ACC change; that set is now pinned by a test. See ACC Roadmap: *DS-04*,
  and the ACC threat model.

- **Adversarial threat model (OC-02).**
  [`regulatory_layer/frameworks/atlas_threat_model.yaml`](regulatory_layer/frameworks/atlas_threat_model.yaml)
  — 24 threats mapped to MITRE ATLAS and scoped to ACC's real surface (NATS
  spine, A2A federation, `.accpkg` supply chain, MCP servers, docstore
  poisoning, the oversight queue as a target, adaptive Cat-C governance,
  evidence integrity). Shipped as a *framework catalog*, so `acc.frameworks`,
  `acc.gap_analysis` and the Compliance pane carry it with no new code.
  Narrative and contribution process ship with the private spearhead corpus.
  Note when reading the pane: gap analysis only sees Rego rule summaries, so
  controls implemented in Python (DoS shield, oversight queue) read as
  uncovered — the per-threat verdict in the catalog is authoritative.
  See ACC Roadmap: *OC-02*.

- **An OpenAI-compatible endpoint, served** (`20260829-openai-compat-server`,
  HG-24). `acc/compat_endpoint.py` had decided what a completion means when the
  responder is a governed collective — 202 with a pollable handle — and had no
  socket: nothing imported it but its own tests. It is now mounted on
  `acc-webgui` as `POST /v1/chat/completions`, `GET /v1/models`, and
  `GET /v1/tasks/{task_id}` — the poll route the 202 body had been promising to
  clients that had nowhere to poll.

  **Off unless `ACC_COMPAT_API_KEYS` is configured**, and then not mounted at
  all rather than mounted-and-401: a 401 still tells a prober ACC is listening,
  and this is the surface most likely to be pointed at by something the operator
  did not write. `model` names a **role**, not a model.

  **It serves non-gated work only.** ACC gates *actions* — `capability_dispatch`
  queues before invoking a capability — while `cognitive_core` classifies an
  ordinary prompt's EU AI Act risk *after* the work, for the audit record.
  Nothing holds execution, so a HIGH-or-above role is refused with 403 rather
  than handed a 202 pointing at an oversight item nobody created.

- **A thread over the compat endpoint** — `X-ACC-Session` names the conversation
  a completion continues. Named: only the latest user message is sent, and the
  tracelog supplies the rest. Unnamed: the client's array is joined, as before.
  Never both — an OpenAI client resends everything each turn, so honouring both
  would put the same turns in front of the model twice and charge them twice
  against the context budget.

- **A default catalog** (`20260603-acc-pkg-pilot`). A stock host reported
  `catalogs: (none configured)`: all three catalog layers default to paths that
  do not exist, so a fresh install resolved against nothing.
  `acc.pkg.catalog.builtin_catalogs()` is now a fourth, broadest layer carrying
  `acc-canonical`, overridable by id from any file layer.

### Changed

- **The web surface can hold a thread** (`20260830-webgui-tui-alignment`
  Phase 1). RP-02 gave the TUI and Slack conversational continuity and the web
  never got it — every web prompt started over, forever. The channel had
  accepted `session_id` all along (`WebPromptChannel` inherits
  `TUIPromptChannel.send`); the *route* never passed one. `POST /prompt` now
  carries it, along with `operating_mode` and `workspace` — the same defect,
  found alongside it.

### Fixed

- **`cryptography` was pinned inside its own advisory.** GHSA-g6cj-pr64-35w5
  (HIGH) covers `>=44.0.0,<50.0.0` and is first patched in 50.0.0; the declared
  `>=48.0.1,<49` was both vulnerable and unable to reach the fix, so Dependabot
  could not resolve it. Now `>=50.0.1,<51`, with the Ed25519 signature suite run
  on 46, 48 and 50 in turn.

- **Container test guards skipped nothing — they exploded.** Five modules
  guarded on `subprocess.run(["podman", ...]).returncode`, which *raises* when
  podman is absent rather than returning a status, aborting collection and with
  it the whole session. The cost was the 74 container tests that need no
  container runtime at all.

- **The UBI lint read a build ARG literally**, firing on
  `Containerfile.redis`'s `FROM ${REDIS_BASE}`. The resolved base is a
  documented decision — Redis has no subscription-free RPM on RHEL 9, so the
  unentitled tier must use the community image. The rule now resolves ARG
  defaults and honours a recorded exemption keyed on the exact base.

## [0.9.0] — 2026-08-24

### Added

- **Attributed memory — who asked survives past admission**
  (`20260823-attributed-memory`, Phases 1–2). v0.8.0 resolved a requester at the
  admission boundary and then lost it one hop later: not a column on `episodes`,
  not a field on `SessionInfo`, not a property of a memory note. Retrieval
  filtered on `agent_id` alone — the right axis for one operator, the wrong one
  for two, so **two people on one surface shared an episode pool** and either
  one's prompt could retrieve the other's history.

  Episodes now carry `requester` and `scope` columns;
  [`acc.attribution`](acc/attribution.py) names the "nobody in particular"
  sentinel so a row that never had a requester can never be mistaken for one;
  [`acc.memory_scope`](acc/memory_scope.py) decides which memory an episode
  belongs to. `memory_notes` gain `source_ids` + `source_requesters` in place of
  a bare `source_count` — provenance was destroyed at distillation, so a
  contribution could not be traced back or removed, and a quorum could not tell
  ten episodes from one person apart from one episode each from ten.
  `SessionInfo` gains `owner`. `source_count` is kept and derived, so nothing
  that reads it changes behaviour.

  **The scoping mode is applied when an episode is written, not when it is
  read**, so retrieval is one equality test with no policy in it, and changing a
  surface's mode later cannot silently re-partition history. Defaults are per
  surface and deliberately not uniform — pooled for tui/webgui, **per channel**
  for Slack (a DM is not a room, and falls back to per-requester), **isolated**
  for compat/webhook/subscription, and **isolated for any surface not in the
  table**, because the next adapter added is the one most likely to be missing
  from it.

  **A single-operator deployment is unaffected**: work that never passed
  admission scopes to `local`, existing rows are backfilled to the same scope,
  and retrieval is unchanged. Existing LanceDB databases are migrated in place
  on open, with pre-existing rows backfilled as *unattributed* — never as the
  current requester.

  **Phase 3** adds the private/shared split. Notes bypass episode retrieval
  entirely, so none of the scoping above reached them: reflection clustered the
  whole recent ring and wrote the result to one per-role Redis key read on every
  prompt-build, meaning a single note could be distilled from two channels at
  once — a leak that arrives *already summarised*. Clustering now happens
  strictly within a scope, notes carry `tier` + `scope`, and the hot cache is
  per scope. Episodes from **isolated** surfaces (compat, webhook, subscription,
  and any surface not in the mode table) are never distilled, so unattended
  ingress cannot write what every future prompt reads. Reflection only ever
  writes `private`; nothing promotes to `shared` without a reviewed decision.

  **Phase 4** makes promotion a decision. A new `publish` proposal kind carries
  the note, both contexts and its quorum evidence; it is HIGH risk, never
  auto-executes in any operating mode (including AUTO, and unlike `infuse` it
  has no dev-mode escape), and its summary names both contexts so an approver
  can see the flow rather than just the text. Publication is **directed** — a
  published note is keyed on its destination and is readable exactly where a
  person put it, which is what answers "may this fragment be retrieved in that
  context?" without the per-principal ceilings that do not exist yet. The
  approving principal, which the oversight queue already had and was dropping
  before dispatch, is now recorded on the proposal and the journal entry; a
  publication with no nameable approver is **refused**.

  **Phase 5** makes promotion answer to a quorum. It counts distinct **people**
  — `Principal.attribution()` renders as `source:subject@scope`, so counting
  requester strings would let a quorum of two be met by one person talking to
  themselves in a second room. The floor is 2; an operator may override for a
  single-source note, which is then marked as such *and* with who overrode it.
  Contradictions the summariser names are recorded as **dissent** on the note
  and rendered with it, rather than averaged away. A published note serves a
  probation window before it is read on the prompt path — a chance to revoke it,
  not a fix for drift. And `memory_note_bandwidth` is now a **role field**, so
  how much distilled memory reaches a prompt goes through `ROLE_UPDATE` and is
  countersigned; the default matches the constant it replaced.

  **Phase 6** makes erasure possible. `acc-cli memory forget --person <id>`
  removes a person's episodes and reconciles every note drawn from them: a note
  with no sources left is deleted, one that falls below quorum is **demoted to
  private and pulled out of every context it was published into**, and one still
  above quorum is rebuilt without the erased sources. It **defaults to a dry
  run**. Erasure touches the memory tier only — the audit record of a request
  survives it, and the erasure leaves its own journal entry, so there is no path
  that produces a silent deletion. A vector backend that cannot erase is
  reported as *unsupported* rather than as done.

  Known limits: both retrieval filters run *after* the vector search, so
  retrieval over-fetches to protect recall — that bounds the problem rather than
  removing it, and a backend-side prefilter is the real fix. And a rebuilt note
  keeps its original summary, which was distilled from episodes that no longer
  exist; erasure removes the sources and the attribution and cannot unwrite a
  sentence already written from them. Both are recorded as follow-up work.

- **OKF knowledge packs — P5 (runtime).** A `.accpkg` can now ship curated OKF
  *content*, not just capabilities: an `AccPkgManifest.bundles` list points at
  OKF v0.1 bundles under `bundles/<name>/`. Build + install carry them like any
  other tree; [`acc.pkg.knowledge`](acc/pkg/knowledge.py) discovers installed
  bundles and indexes them into the collective document store
  (`index_installed_bundles`, idempotent per pack+collective via a marker) so
  agents **retrieve** the content — the P3 boundary then scopes it per role.
  Opt-in via the role flag `index_knowledge_packs` (bind it to ONE role per
  collective, e.g. the `okf_transformer`); default off. The **Marketplace** pane
  gains a **Bundles** column so a knowledge pack renders legibly (a role/skill
  pack shows `—`).

- **Open Knowledge Format (OKF) foundation — P0–P3.** A pure-Python
  [`acc.lib.okf`](acc/lib/okf/) toolkit for OKF v0.1 bundles: parse, three-rule
  conformance validation (tolerant of the soft failures the spec says
  consumers MUST accept), emit, and a **non-destructive** `from_obsidian`
  transform (a messy vault → a conformant *parallel* bundle: type inference,
  `[[wikilink]]` → bundle-relative markdown links, front-matter enrichment,
  generated `index.md`). Surfaced to agents as two skills: the pure **`okf`**
  conformance helper (`format` / `validate_text` / `infer_type`) — LOW-risk and
  **granted to every role by default** (format discipline, not data access) —
  and the workspace-gated **`okf_transform`** (`validate_bundle` / `query` /
  `write_concept` / `from_vault`, HIGH-risk, trust-flag enforced). P2 indexes a
  bundle into the collective document store (`acc.lib.okf.index_bundle`), stamping
  each concept's `type` / `domain` / `sensitivity` / path as tags. **P3** adds a
  governance-sourced **retrieval boundary** (`acc.docstore.RetrievalBoundary`):
  opt-in per role (`memory_domain_scoping` + `memory_sensitivity_clearance`),
  it filters RAG retrieval to concepts within the role's `domain_receptors` /
  sensitivity — a *filter over the shared corpus, not a copy*; untagged
  (non-OKF) documents stay shared, and it is **off by default** (retrieval
  byte-identical). See ACC Roadmap: *Open Knowledge Format (OKF) in ACC*.

## [0.5.17 – 0.5.49] — 2026-06-29 → 2026-07-06

> Published incrementally across the 0.5.x line; the authoritative
> per-version boundaries are the annotated git tags (`git tag`,
> `git show vX.Y.Z`) and the GitHub release notes. Latest release:
> **v0.5.49** (2026-07-06). Everything below is additive and opt-in.

### Added

- **OpenShell kernel-enforced exec sandbox (Model 2).** An opted-in agent's
  code execution (`shell_exec` / `python_exec`) is delegated into a per-agent
  [NVIDIA OpenShell](https://github.com/NVIDIA/OpenShell) sandbox
  (Landlock + seccomp + per-binary egress) carrying the corpus's Cat-A/B/C
  policy — the operator provisions it (policy `ConfigMap` +
  `openshell sandbox create` initContainer + OIDC/SPIFFE gateway auth) and the
  runtime (`acc/sandbox`) delegates **fail-closed**. Opt-in via `spec.sandbox`
  + `gatewayURL`; default-OFF and inert otherwise; live kernel-denial smoke
  pending. Adds a `[sandbox]` extra (the `openshell` CLI) + `features/sandbox.yaml`
  + `spec.sandbox.{image,credentialsSecret}`. (v0.5.49)
- **Golden-prompt eval-history + MLflow experiments (045/G).** Run-by-`task_id`
  enrichment (tokens · compliance · verdict), golden→eval-pack promotion,
  MLflow run-logging (TUI + CLI) with RHOAI trace deep-links, and an
  edge↔DC round-trip via MLflow; the WebGUI Diagnostics screen reaches parity
  (run / history / MLflow / promote). (v0.5.25, v0.5.27–28, v0.5.35, v0.5.42)
- **Golden-prompt portability.** Golden-pack boot auto-detect, an `acc-pkg`
  golden-pack export, and a Diagnostics → Pack button. (v0.5.36–38)
- **Golden Prompt pane redesign (047).** A stacked focus-resize layout, a
  version picker + a Form editor (Title/Desc, New/Export/Save), CSV + JSON
  import/export (human + agentic interchange), and a watch-dir picker. (v0.5.39–42)
- **Global command palette (`Ctrl+P`) + navigation unification (050).** A shared
  `NavScreen` base, the palette, and a `Ctrl+A` leader for the overflow panes
  (Marketplace / Catalogs). (v0.5.44, v0.5.48)
- **Writable, cosign-verifying catalog endpoint (marketplace P0)** — publishes
  and verifies packages against the catalog's `required_signer`. (v0.5.29)
- **Signed-image release build.** The `flavour` builder gains `--signer-key` +
  cosign; **acc-deploy semantic versioning** ties image tags + the TUI banner to
  the git code release. (v0.5.30–31)
- **TUI prompt persistence + durable sessions** — sent-prompt history and
  detach/resume survive restarts (+ `acc-deploy restart`). (v0.5.34)
- **Visible role→model mapping + assistant-loop closers (044).** `models.yaml`
  `role_models` + `/model`, surfaced in Nucleus + Configuration; an inline GATE
  CARD resolves oversight from the Prompt window; the assistant continues after
  an infuse install; promoted-role model re-resolve on `ROLE_ASSIGN`; golden
  prompts gain durable export/import. (v0.5.17–24)

### Changed

- **TUI 050 layout convergence** — `%`→`fr` + min-height sizing, a single
  styling home, help coverage, and a dead-rule sweep. (v0.5.45–47)
- Diagnostics reachability + catalog-discovery UX polish (045 slices 1–2). (v0.5.33)

### Fixed

- Marketplace / Catalogs **crash-on-open** (a shared `NavScreen` base) + the
  Ecosystem `m` / `c` entries. (v0.5.43)
- Operator `AgentCorpus` **admission** — empty-OTel-endpoint backfill (G1) and
  Milvus gated on `vectorBackend` (G2). (v0.5.32, PR #147)

### Security

- Overlay `allow_unsigned` **prod-guard** + CLI roots-root alignment. (v0.5.22, PR #135)
- **Dependabot** clearance — `uv.lock` refresh + `cryptography` 48.0.1. (v0.5.26, PR #141)

## [0.3.1 – 0.5.16] — 2026-05-14 → 2026-06-28

> These changes were published incrementally across the 0.3.x and 0.5.x
> releases; the changelog was not carved per tag during that run. The
> authoritative per-version boundaries are the annotated git tags
> (`git tag`, `git show v0.5.16`) and the GitHub release notes. Latest
> release: **v0.5.16** (2026-06-28).

### Removed

- **The 43 movable roles have been extracted from `roles/` to four
  published packages (Stage 2 cutover).**  The dual-source
  `RoleLoader` now resolves them from the installed-package path —
  add `required_packages:` to your `collective.yaml` before
  upgrading:

  ```yaml
  required_packages:
    - "@acc/workspace-roles@^1.0"   # coding_agent + variants, analyst, synthesizer
    - "@acc/research-roles@^1.0"    # research_planner, research_critic, ...
    - "@acc/business-roles@^1.0"    # 25 business roles
    - "@acc/devops-roles@^1.0"      # data_engineer, ml_engineer, ...
  ```

  Packages are signed (Sigstore keyless OIDC) and served from
  `https://flg77.github.io/acc-ecosystem`.  The 7 CONTROL roles
  (arbiter, assistant, compliance_officer, ingester, observer,
  orchestrator, reviewer) stay in core — they ARE the substrate.

  Runbook: `docs/CUTOVER-PLAN.md`.  Migration guide:
  `docs/MIGRATING-FROM-INTREE.md`.  The deprecation warning that
  surfaced in the preceding release is gone — the in-tree dir no
  longer exists for movable roles, so the warning code path is
  removed too.


### Added

- **acc-webgui — optional FastAPI + React web frontend (proposal acc-webgui).**
  A new optional container: a browser frontend with feature parity to
  the terminal UI `acc-tui` plus enhanced tracing views.  Opt-in — a
  separate image + compose profile; nothing changes for existing
  deployments, and `acc-tui` is unchanged and not deprecated.

  - **PR-1** — FastAPI backend (`acc/webgui/`): `ObserverHub` reuses
    `acc.tui.client.NATSObserver` + `CollectiveSnapshot` (parity is
    structural, not a fork); WebSocket `/ws/{cid}` live push + REST
    read endpoints; `pyproject.toml` `[webgui]` extra + `acc-webgui`
    console script.
  - **PR-2** — React + Vite + TypeScript frontend (`webgui/` tree):
    app shell, collective switcher, the 8 parity screens.
  - **PR-3** — action endpoints (`infuse` / `prompt` / `oversight` /
    `test-llm`) + `acc/channels/webgui.py` `WebPromptChannel`.
  - **PR-4** — enhanced tracing: a task-step waterfall, a PLAN DAG
    view, and a tamper-evident audit-chain timeline (the audit endpoint
    re-verifies each record's `evidence_hash`).
  - **PR-5** — capability-tiered auth (`oauth-proxy` / `oidc` /
    `token`); viewer/operator RBAC; the server refuses a non-loopback
    bind when no auth is configured.
  - **PR-6** — multi-stage `Containerfile.webgui` (Node build stage
    discarded — the runtime image is Python-only); compose `webgui`
    profile; operator `acc_webgui_deployment.yaml` sample.

  The backend reuses the TUI's framework-agnostic data layer, so a new
  signal type appears in both UIs for free.  See `docs/webgui.md`.

- **Runtime-evidence Cat-A (proposal 015, Phase 3).**  A
  provider-agnostic kernel-event evidence layer for Category-A
  governance — ACC folds `execve`/`openat`/`connect` evidence (what an
  agent process *actually did*) into Cat-A, alongside the existing
  metadata evaluation.  Opt-in via `governance.runtimeEvidence.enabled`
  (default `false`); observe-by-default.

  - **PR-1** — `RuntimeEvidenceSpec` on `GovernanceSpec`; status
    `runtimeEvidence` + `RuntimeEvidenceReady` condition;
    `PrerequisiteStatus` gains `rhacsInstalled` / `falcoInstalled` /
    `tetragonInstalled` / `netobservInstalled`; resource-level
    `HasAPIResource` detection (Tetragon's `TracingPolicy` is detected
    by *kind*, not the `cilium.io` group it shares with the CNI).
  - **PR-2** — new `acc-runtime-evidence-bridge` image
    (`acc/runtime_evidence_bridge.py`) with an adapter framework + the
    Tetragon and NetObserv adapters; operator
    `RuntimeEvidenceBridgeReconciler`.
  - **PR-3** — RHACS (Red Hat-preferred) and Falco adapters; backend
    auto-selection (RHACS > Falco > Tetragon).
  - **PR-4** — `KERNEL_EVENT` NATS signal; `CognitiveCore` subscribes,
    correlates events to its own pod, and folds them into Cat-A via
    the new `KernelEventEvaluator`; downward-API pod identity on agent
    pods.
  - **PR-5** — `regulatory_layer/category_a/kernel_events.rego`
    (K-001/K-002/K-003) + recommended Tetragon/Falco rule samples.

  Provider-agnostic: ACC consumes whichever runtime-security tool the
  cluster runs and never installs one.  See `docs/runtime-evidence.md`
  and proposal 015.

- **L7 / eBPF NetworkPolicy (proposal 014, Phase 1).**  An opt-in,
  capability-tiered network-isolation layer for ACC agent pods,
  delivered entirely operator-side (no Python runtime change).
  Opt-in via `spec.networkPolicy.enabled` (default `false`) — upgrading
  the operator never drops traffic.

  - **PR-1/PR-2** — `NetworkPolicySpec` on `AgentCorpusSpec`; status
    `networkPolicy` block + `NetworkPolicyReady` condition;
    `PrerequisiteStatus` gains `ciliumInstalled` /
    `ovnEgressFirewallSupported`; `APIGroupChecker` detects `cilium.io`
    and `k8s.ovn.org` plus a CNI-enforcement heuristic.
  - **PR-3** — new `NetworkPolicyReconciler` (`internal/reconcilers/
    security/`); Tier 1 = default-deny + DNS + same-namespace +
    coarse external-HTTPS standard `NetworkPolicy` objects for agent
    pods.  Honest about K3s/Flannel (emits objects, reports
    `CNIDoesNotEnforce`).
  - **PR-4** — Tier 2 FQDN egress via OVN `EgressFirewall` or Cilium
    `CiliumNetworkPolicy` (auto-selected, emitted as unstructured
    objects — no heavy CRD-type vendoring).
  - **PR-5** — Tier 3 Cilium L7 (HTTP-method-scoped egress); `mode:
    audit` emits the policy set without the default-deny as a safe
    canary.

  Cilium is **not** a prerequisite — Tier 1 standard `NetworkPolicy`
  is the portable must-have; Tiers 2/3 auto-negotiate from detected
  cluster capability.  See `docs/network-policy.md` and proposal 014.

- **NATS NKey authentication (proposal 013, Phase 0c).**  Per-role
  NKey identities + a server-enforced publish/subscribe permission
  matrix for the NATS bus, integrating into all three deploy modes
  (standalone / edge / rhoai).  Opt-in via `security.nkey.enabled`
  (default `false`) — with the switch off, every NATS connection is
  byte-for-byte unchanged.

  - **PR-1** — split the shared `acc.{cid}.task` subject into
    `acc.{cid}.task.assign` (TASK_ASSIGN) and `acc.{cid}.task.complete`
    (TASK_COMPLETE) so the permission matrix can grant "assign work"
    and "report completion" independently per role.  `subject_task()`
    is retained for one release as a deprecated alias.
  - **PR-2** — new `NKeyConfig` model under `SecurityConfig`
    (`ACC_NKEY_*` env overrides); canonical `acc/nats_permissions.yaml`
    permission matrix consumed by both the operator's Go renderer and
    the Python CLI; `acc/nats_permissions.py` loader; contract test
    `tests/test_nats_permissions.py` fails CI if a subject in
    `acc/signals.py` is left uncovered.  TUI Configuration screen
    surfaces the resolved `nkey.enabled` / `nkey.role`.
  - **PR-5** — `NATSBackend` and the TUI `NATSObserver` thread an
    NKey seed into `nats.connect()` when enabled (fail closed on a
    missing seed, never silently anonymous); new `acc/nkeys.py`
    (pure-Python Ed25519 NKey generation + `nats.conf` authorization
    rendering) and the `scripts/acc-nkeys` CLI (`generate` /
    `render-conf`) for standalone mode; `podman-compose.yml` gains an
    opt-in `nats.conf` mount.

  Eight identities: the six agent roles plus a read-only `tui`
  surface and an edge `leaf`-node link.  See `docs/nats-nkeys.md`.

- **Edge SPIFFE guide + cross-mode compatibility e2e (proposal 012
  PR-4).**  Closes proposal 012.  New `docs/spiffe-edge.md` — the
  edge SPIFFE guide: the topology decision tree (nested / federated
  / ed25519), per-topology config, offline survival + the
  `offline_action` table, the ed25519→spiffe migration path,
  troubleshooting, and the six-direction bi-directional
  compatibility matrix.  `docs/howto-edge.md` gains a SPIFFE
  optional section; `docs/spiffe.md` gains an edge-interoperability
  section.

  New `tests/integration/test_spiffe_edge_e2e.py` — a crypto-level
  e2e that models each trust topology with synthetic SPIRE
  keypairs, mints JWT-SVIDs as a SPIRE workload API would, and
  verifies them through the production `acc.spiffe_verify` path.
  13 tests cover all six matrix directions (rhoai↔rhoai,
  rhoai↔edge, edge↔rhoai, edge↔edge same/different nested sites,
  edge↔edge federated), the federation negative control (cross-
  trust fails without a bundle exchange), strict subject binding,
  and the offline partition→degrade/rotate→recovery timeline.
  No cluster required — runs unattended in CI.

  Proposal 012 status with this PR: all four PRs landed.  Edge
  SPIFFE ships as opt-in; edge stays on `ed25519` by default.

- **SPIFFE operator guide + v0.5.0 default-flip plan (proposal 011
  PR-5).**  Closes proposal 011.  New `docs/spiffe.md` — the
  operator-facing guide for SPIFFE workload identity: prerequisites
  (SPIRE / spire-controller-manager / SPIFFE CSI driver), the
  `security.signing_mode` + `security.spiffe.*` config surface,
  trust-domain naming, the three-stage migration
  (`ed25519` → `spiffe`+fallback → `spiffe` strict), an end-to-end
  flow diagram, verification commands, and a troubleshooting table.
  `docs/howto-rhoai.md` gains a SPIFFE optional-prerequisite entry;
  `docs/role-sync.md` cross-links it.

  **Planned for v0.5.0**: the `rhoai` row of
  `_SIGNING_MODE_BY_DEPLOY_MODE` flips from `ed25519` to `spiffe`,
  so a fresh rhoai operator gets SPIFFE by default
  (`allow_ed25519_fallback` still defaults true, so the flip is
  safe).  `standalone` + `edge` stay on `ed25519`.  Operators pin
  `signing_mode: ed25519` explicitly to opt out.

- **Edge federation + configurable offline action (proposal 012
  PR-3).**  Completes the edge SPIFFE story: cross-trust between
  federated edge sites, and a configurable response to a partitioned
  (stale) trust bundle.

  - `SpiffeSpec` gains `federationPeers []string`.  When
    `edgeTopology: federated`, `SpiffeReconciler` issues one
    `ClusterFederatedTrustDomain` custom resource per peer so this
    edge's SPIRE trusts SVIDs from the peer trust domains.  Peer
    entries are `<trust-domain>@<bundle-endpoint-url>` pairs;
    malformed entries are skipped + surfaced in `status.spiffeError`
    (one bad peer doesn't block the others).  Operator RBAC gains
    `clusterfederatedtrustdomains`.
  - New `acc/spiffe_offline.py` — `OfflineBundleMonitor` watches the
    SPIRE trust-bundle file age and, when it crosses
    `offline_max_age_h`, applies the configured `offline_action`:
    `rotate` (keep serving — the edge SPIRE rotates), `degrade`
    (read-only), or `shutdown` (fail-safe exit).  It is a building
    block — `check()` classifies + `start()` runs a poll loop that
    emits an `acc.spiffe.offline` audit event and invokes a handler;
    the agent bootstrap wires the handler that performs the actual
    degrade/shutdown (same module-then-wire-up split as proposal
    010's `RoleSyncListener`).
  - New `deploy/edge-spire/federation-peer.yaml.example` +
    expanded `README.md` (federated-topology install runbook +
    the `offline_action` behaviour table).
  - 31 new tests — 15 Go in `spiffe_federation_test.go` /
    extensions (per-peer CR issuance, no-peers + malformed-peer
    error paths, nested-ignores-federation) + 16 Python in
    `tests/test_spiffe_offline.py` (freshness classification,
    missing-bundle, all three actions, event publication, poll
    loop with handler).

  Inert by design — no behaviour change until an operator sets
  `deployMode: edge` + `edgeTopology: federated` (or wires the
  offline monitor).  012 PR-4 (docs + cross-mode e2e) closes the
  proposal.

- **Agent-side SPIFFE JWT-SVID verification (proposal 011 PR-4).**
  When `security.signing_mode` is `spiffe`, a ROLE_UPDATE carries the
  arbiter's JWT-SVID in its `signature` field; the agent verifies it
  against the SPIRE trust bundle the `spiffe-helper` sidecar writes
  to disk.

  - New `acc/spiffe_verify.py` — `verify_jwt_svid()` checks signature
    (against the JWKS bundle), `aud`, `exp`, optionally `sub`;
    `SpiffeVerifier` re-reads the bundle each call so SPIRE bundle
    rotation is honoured without an agent restart.  `PyJWT` is a new
    dependency (small, pure-Python, reuses the existing
    `cryptography` dep).
  - `acc/role_store.py` — `apply_update` dispatches verification
    through `_verify_signature`, switching on `signing_mode`:
    `spiffe` → `_verify_spiffe`, `ed25519` → the existing path.
    When `security.spiffe.allow_ed25519_fallback` is true a SPIFFE
    failure degrades to the Ed25519 path — a transient SPIRE problem
    doesn't strand the collective during the migration window.
  - New `security.spiffe.arbiter_spiffe_id` config field
    (`ACC_SPIFFE_ARBITER_ID` env) — when set, the verifier enforces
    the JWT `sub` claim; when blank, arbiter identity rests on the
    existing `approver_id` check.
  - `RenderSpiffeHelperConfig` (operator) emits `jwt_bundle_file_name`
    so spiffe-helper writes the JWKS bundle the verifier needs.
  - 25 new tests — 20 in `tests/test_spiffe_verify.py`, 5 in
    `tests/test_role_store.py::TestApplyUpdateSpiffe`.

  A JWT-SVID attests arbiter identity + audience, not ROLE_UPDATE
  content integrity (that stays the `approver_id` + role-version
  checks) — see the `acc/spiffe_verify.py` module docstring.

- **Nested SPIRE topology + edge-qualified SPIFFE IDs (proposal 012
  PR-2).**  Extends the operator-side SPIFFE provisioning to edge
  deployments.

  - `SpiffeSpec` gains `edgeTopology` (`nested | federated | ed25519`,
    default `nested`) + `edgeSiteID`.  `AgentCollectiveStatus` gains
    `edgeSiteID`.  CRD bases hand-updated to match.
  - `SpiffeReconciler` now site-qualifies the SPIFFE ID when the
    owning `AgentCorpus` has `deployMode: edge` **and**
    `spiffe.edgeTopology: nested`:
    `spiffe://<trust-domain>/edge/<site-id>/role/<collective>`.
    Federated / ed25519 topologies and all non-edge deploy modes keep
    the flat `spiffe://<trust-domain>/role/<collective>` form.
    `nested` without an `edgeSiteID` reports a config error via
    `status.spiffeError` rather than failing reconciliation.
  - New `deploy/edge-spire/` manifests: `nested-spire-server.values.yaml`
    (Helm values overlay for the upstream `spiffe/spire` chart in
    nested mode), `edge-bundle-fetcher.yaml` (PVC + CronJob caching
    the parent trust bundle for offline survival), and a `README.md`
    install runbook.
  - 5 unit tests in `operator/test/unit/spiffe_edge_test.go` —
    site-qualified ID, missing-site-id error, federated plain ID,
    non-edge topology ignored, ed25519 topology plain ID.

  Inert by design — no behaviour change until an operator sets
  `deployMode: edge` + `spec.spiffe`.  012 PR-3 adds federation +
  the configurable offline action.

- **`spiffe-helper` sidecar injection (proposal 011 PR-3).**  When an
  `AgentCollective` has `spec.spiffe.enabled: true`, every agent pod
  gains a `spiffe-helper` sidecar that materialises the pod's
  X.509-SVID + JWT-SVID into a shared `emptyDir`.  The agent container
  reads the SVID files from there — no agent code change beyond the
  env vars the operator now sets.

  - New `operator/internal/reconcilers/collective/spiffe_sidecar.go`:
    `ApplySpiffeSidecar` mutates a built agent `Deployment` to add the
    sidecar + three volumes (`spiffe-svids` emptyDir,
    `spiffe-workload-api` CSI volume for the SPIRE Workload API socket,
    `spiffe-helper-config` ConfigMap) + the
    `spiffe.io/spire-managed-identity` pod annotation.  No-op when
    SPIFFE is disabled.
  - `RenderSpiffeHelperConfig` produces the `helper.conf` HCL;
    `AgentDeploymentReconciler` upserts it as a per-collective
    ConfigMap (`<collective>-spiffe-helper`).
  - Agent container gets a read-only `/run/spire/sockets` mount plus
    `ACC_SPIFFE_SVID_MOUNT_PATH`, `ACC_SVID_X509_PATH`,
    `ACC_SVID_JWT_PATH` env vars.
  - 6 unit tests in `operator/test/unit/spiffe_sidecar_test.go`.

  Inert by design — pods are unchanged until an operator sets
  `spec.spiffe.enabled`.  PR-4 wires the agent-side verifier that
  consumes these SVID files.

- **Operator-side SPIFFE provisioning — `ClusterSPIFFEID` issuance
  (proposal 011 PR-2).**  When an `AgentCollective` carries
  `spec.spiffe.enabled: true`, the operator issues a matching
  `ClusterSPIFFEID` custom resource so spire-controller-manager
  attests the collective's agent pods.

  - New `SpiffeSpec` on `AgentCollectiveSpec` (`enabled`,
    `trustDomain`) + three status fields (`spiffeID`,
    `spiffeIssued`, `spiffeError`).  CRD bases + deepcopy
    hand-updated to match.
  - New `SpireInstalled` prerequisite — `PrerequisiteReconciler`
    detects the `spire.spiffe.io` API group via the new
    `APIGroupChecker.SpireInstalled()` helper.
  - New `collective.SpiffeReconciler` issues / updates one
    `ClusterSPIFFEID` per SPIFFE-enabled collective.  SPIFFE ID
    format `spiffe://<trust-domain>/role/<collective-name>`;
    trust domain defaults to `<corpus>.acc.local` when blank;
    `podSelector` targets pods by the `acc.io/collective` label.
  - Strict no-op when `spec.spiffe` is absent/disabled or when
    spire-controller-manager is not installed — the latter
    surfaces a reason in `status.spiffeError` rather than
    failing reconciliation.  SPIFFE stays opt-in.
  - RBAC: operator ClusterRole gains
    `spire.spiffe.io/clusterspiffeids` (full verbs).
  - 7 unit tests in `operator/test/unit/spiffe_reconciler_test.go`.

  Inert by design — no `AgentCollective` carries `spec.spiffe`
  until an operator opts in.  PR-3 mounts the `spiffe-helper`
  sidecar; PR-4 wires the agent-side verifier.

- **`security.spiffe` edge fields + cross-field validators
  (proposal 012 PR-1).**  Extends proposal 011's `SpiffeConfig`
  with 11 fields covering the edge-deployment topology, offline
  survival, and NATS-mTLS fallback (Q1–Q6 resolutions from
  proposal 012 §8).  Inert by design — every existing deployment
  still defaults to `signing_mode: ed25519` so the new fields are
  ignored.

  New fields on `SpiffeConfig`:

  | Field | Type | Default |
  |---|---|---|
  | `edge_topology` | `nested \| federated \| ed25519` | `nested` |
  | `edge_site_id` | str | `""` |
  | `parent_spire_url` | str | `""` |
  | `federation_peers` | list[str] | `[]` |
  | `offline_bundle_cache_path` | str | `/run/spire/cache/bundle.pem` |
  | `offline_max_age_h` | float | `72.0` |
  | `bundle_refresh_h` | float | `6.0` |
  | `offline_action` | `rotate \| degrade \| shutdown` | `rotate` |
  | `parent_unreachable_action` | `block \| degrade` | `degrade` |
  | `nats_mtls_cert_path` | str | `""` |
  | `nats_mtls_key_path` | str | `""` |

  New `ACCConfig._validate_edge_spiffe_fields` model validator
  enforces topology-specific requirements **only when
  `deploy_mode: edge` AND SPIFFE is enabled AND `signing_mode: spiffe`**:

  - `edge_topology: nested` requires `parent_spire_url` +
    `edge_site_id` (Q5 resolution: operator-supplied,
    consistency with `trust_domain` + `parent_spire_url`).
  - `edge_topology: federated` requires ≥ 1 `federation_peers` entry.
  - `offline_action: rotate` requires `edge_topology: nested`
    (rotation needs a local SPIRE server).

  Non-edge deploy modes ignore the edge fields entirely.
  Operators who run `deploy_mode: edge` with `signing_mode: ed25519`
  also skip the topology checks — SPIFFE-aware fields stay
  advisory until SPIFFE is actually consumed.

  Nine new env-var overrides for the 9 string/scalar edge fields
  (`ACC_SPIFFE_EDGE_TOPOLOGY`, `ACC_SPIFFE_EDGE_SITE_ID`,
  `ACC_SPIFFE_PARENT_URL`, `ACC_SPIFFE_OFFLINE_MAX_AGE_H`,
  `ACC_SPIFFE_BUNDLE_REFRESH_H`, `ACC_SPIFFE_OFFLINE_ACTION`,
  `ACC_SPIFFE_PARENT_UNREACHABLE_ACTION`,
  `ACC_NATS_MTLS_CERT_PATH`, `ACC_NATS_MTLS_KEY_PATH`).
  `federation_peers` (list) stays YAML-only since `_apply_env`
  writes scalar strings.

  19 new tests in `tests/test_config.py::TestSpiffeEdgeDefaults`
  covering defaults, every cross-field validator path, non-edge
  topology skip, all three `edge_topology` happy paths, env-var
  roundtrip on every scalar override, and invalid-value rejection
  for both new `Literal` types.

- **`security.signing_mode` + `security.spiffe` config surface
  (proposal 011 PR-1).**  Foundational PR for SPIFFE workload
  identity.  Inert by design — every existing deployment sees
  zero behaviour change because every `deploy_mode` still defaults
  to `signing_mode: ed25519` in v0.4.x.

  New fields under `security:` in `acc-config.yaml`:

  | Field | Type | Default |
  |---|---|---|
  | `signing_mode` | `ed25519 \| spiffe \| auto` | `auto` |
  | `spiffe.enabled` | bool | `false` |
  | `spiffe.trust_domain` | str | `""` |
  | `spiffe.svid_mount_path` | str | `/run/spire/sockets` |
  | `spiffe.jwt_audience` | str | `acc-role-update` |
  | `spiffe.allow_ed25519_fallback` | bool | `true` |

  `signing_mode: auto` resolves to a per-`deploy_mode` default via
  `_SIGNING_MODE_BY_DEPLOY_MODE` (mirrors proposal 010's
  `_ROLE_SOURCE_BY_DEPLOY_MODE` pattern).  Resolver entry exists
  for every deploy_mode in v0.4.x.  v0.5.0 flips the `rhoai` row
  from `ed25519` → `spiffe` once 011 PR-2..PR-5 land.

  Six env-var overrides: `ACC_SIGNING_MODE`, `ACC_SPIFFE_ENABLED`,
  `ACC_SPIFFE_TRUST_DOMAIN`, `ACC_SPIFFE_SVID_MOUNT_PATH`,
  `ACC_SPIFFE_JWT_AUDIENCE`, `ACC_SPIFFE_ALLOW_ED25519_FALLBACK`.

  TUI Configuration screen surfaces the resolved values read-only
  ("Signing mode: ed25519 (spiffe.enabled=no; proposal 011)").
  Existing `arbiter_verify_key` (the legacy Ed25519 static key)
  is untouched and remains fully functional.

  15 new tests in `tests/test_config.py::TestSpiffeDefaults`
  covering defaults, per-deploy-mode resolution, explicit
  overrides, env-var roundtrip, invalid-value rejection, and a
  meta-test that fails if a future `deploy_mode` is added
  without updating `_SIGNING_MODE_BY_DEPLOY_MODE`.

- **Proposal 010 wire-up — projector ↔ detector ↔ listener ↔ TUI badge.**
  Connects the building blocks that landed inert in PR-3 / PR-4 / PR-5
  so they actually fire end-to-end:

  - `RoleCRDProjector.__init__` gains an optional
    `conflict_detector` kwarg.  When supplied, every successful
    `project_one()` calls `detector.record_our_write(role_id, body)`,
    so subsequent file-watcher events for that role classify as
    `echo` (within `conflict_window_s` with matching content) instead
    of false-positive conflicts.  Detector exceptions are caught + logged
    so a misbehaving detector never breaks the projector's hot loop.

  - `ACCTUIApp` instantiates a single shared `RoleSyncListener`
    (`app._role_sync_listener`) and subscribes the first connected
    NATS client to `acc.role.sync.>`.  Every received event routes
    through `listener.handle_event` and broadcasts a `_RoleSyncEvent`
    message so screens re-render without polling.  Subscription
    failures log + degrade gracefully (badge stays empty).

  - `EcosystemScreen` gains a `#role-sync-badge` Static widget at the
    top of the role detail panel.  Refreshes on row select and on
    every `_RoleSyncEvent` broadcast.  Three rendering tiers from
    PR-5's `render_badge()`: fresh conflict (red), aged conflict
    (dim), applied-only (dim), missing-state (empty / hidden).

  - 5 new integration tests in `tests/test_role_sync_wireup.py`
    cover projector→detector recording, projector backwards-compat
    when no detector is supplied, detector exception isolation, and
    a detector→listener round-trip that proves the on-wire JSON
    payload is the same on both sides of the NATS hop.

  This is the closing piece of proposal 010 — bi-directional file ↔
  CRD sync is now operator-observable end-to-end.

- **TUI role-sync listener + comprehensive docs (proposal 010 PR-5).**
  Closes proposal 010 — the role-sync feature is now operator-facing.

  - `acc/tui/role_sync_listener.py` — subscribes to
    `acc.role.sync.>`, maintains a per-role `RoleSyncState` (last
    conflict, last applied, counters), and exposes `render_badge()`
    returning Rich-markup for a Static widget.  Three rendering
    tiers: fresh conflict (red, within `badge_window_s` = 5 min),
    aged conflict (dim), applied-only (dim).  15 unit tests in
    `tests/test_role_sync_listener.py`.
  - `docs/role-sync.md` — comprehensive operator-facing doc
    covering the three modes (`files | crd | mirror`), defaults per
    `deploy_mode`, conflict-window semantics + sequence diagram for
    echo handling in mirror mode, plus a runbook for switching
    modes safely.

  Wiring the listener into the existing TUI NATS subscription
  (which is collective-scoped, but role-sync events are global) is
  the only deferred piece — handled by a tiny follow-up PR.  The
  listener itself is inert today and ready to consume events as
  soon as it's connected.

- **Mirror-mode conflict detection + NATS events (proposal 010 PR-4).**
  New module `acc.role_sync_conflict.ConflictDetector` classifies every
  file-watcher event as **echo** (our own CRD-driven write coming back
  through the watcher), **applied** (genuine operator edit propagating
  forward), or **conflict** (concurrent file + CRD write within the
  `conflict_window_s` window).  Conflicts publish on
  `<events_subject>.conflict` carrying enough payload (winner/loser
  source, loser snippet, RFC3339 timestamp) for an audit log + the
  PR-5 TUI badge.

  - Last-writer-wins semantics — no three-way merge.  Operators see
    the conflict event; correction is the next edit.
  - Time source injectable (`now=` kwarg) so unit tests drive the
    window deterministically without `time.sleep`.
  - NATS publisher injectable — production wires
    `acc.backends.signaling_nats`; tests inject a recording fake.
  - Counters (`applied_count`, `echo_count`, `conflict_count`)
    exposed for future `/metrics` integration.

  12 new unit tests in `tests/test_role_sync_conflict.py` cover all
  three classification outcomes, per-role isolation, counter
  increments, publisher absence + exception swallowing, and subject
  normalisation.

  Wiring into `RoleCRDProjector` is intentionally deferred to a
  separate small PR so the classifier can land + be reviewed in
  isolation.  The detector is currently inert in production builds.

- **Agent-side CRD → file projection (proposal 010 PR-3).**  The Python
  mirror of PR-2's Go-side watcher.  When `role_sync.role_source` is
  `crd` or `mirror`, the new `acc.role_crd_loader.RoleCRDProjector`
  polls the Kubernetes API for `AgentCollective` resources and writes
  their `spec.roleDefinition` block to `roles/<id>/role.yaml`.  The
  existing `acc.role_loader.RoleLoader` file watcher then picks up the
  write naturally — no new code path inside the agent's hot loop.

  - New module `acc/role_crd_loader.py` (~330 LOC):
    - `CRDClient` Protocol so tests can supply a fake without a real
      cluster.
    - `KubernetesCRDClient` lazy-imports `kubernetes` only when
      `role_source` requires it — agents in the `files` default mode
      don't pay the dependency cost.
    - `RoleCRDProjector` polls every `poll_interval_s` (default 30),
      writes files atomically (`*.tmp` + `os.replace`), and is fully
      idempotent: in-memory cache + on-disk content check both
      short-circuit no-op rewrites.
    - Generated files carry a sentinel comment naming the source CRD
      so operators can `cat` and understand the origin.
  - 19 new unit tests in `tests/test_role_crd_loader.py` covering
    sentinel-strip, idempotency, atomic writes, exception swallowing,
    polling lifecycle, and field-translation.

  Production `KubernetesCRDClient` exercised only by integration
  tests on acc1 (no live-cluster requirement in CI).

- **Operator-side file → CRD projection (proposal 010 PR-2).**  When
  the operator binary is started with `--role-source files` (or
  `mirror`), it watches `<roles-root>/<id>/role.yaml` on disk and
  patches the matching `AgentCollective.spec.roleDefinition` whenever
  the file changes.  Default behaviour is unchanged: `--role-source`
  defaults to `crd` so existing deployments see no difference.

  - New `operator/internal/filewatch/` package: `Watcher` wraps
    `fsnotify` with debouncing (500 ms default — collapses
    editor write-rename storms); `ParseRoleFile` reads the on-disk
    snake_case YAML and translates to the camelCase CRD shape;
    `RoleDefinitionsEqual` short-circuits no-op patches.
  - `AgentCollectiveReconciler` gains `RoleSource`, `RolesRoot`,
    `Namespace` fields and a public `ProjectRoleFile(ctx, roleID)`
    method called by the file-watcher goroutine.
  - `operator/cmd/main.go` adds `--role-source`, `--roles-root`,
    `--role-sync-namespace` flags (each fall back to the matching
    `ACC_*` env var) and registers the watcher as a `manager.Runnable`
    so it joins the manager's start/stop lifecycle.
  - CR patches are tagged with annotation
    `acc.io/role-sync-source: file-mirror@<RFC3339-ts>` so observers
    can attribute the change.  PR-4's conflict detector will use this.
  - On operator startup the watcher does a one-shot sweep of every
    existing `<id>/role.yaml` so CR state catches up to whatever was
    edited while the operator was down.

  PR-3 (CRD → file projection) and PR-4 (mirror-mode conflict
  events) build on this foundation.

- **`role_sync` config section + `role_source` flag (proposal 010
  PR-1).**  New top-level `role_sync:` block in `acc-config.yaml`
  with three fields:

  | Field | Type | Default |
  |---|---|---|
  | `role_source` | `files \| crd \| mirror \| auto` | `auto` |
  | `conflict_window_s` | float | `2.0` |
  | `events_subject` | str | `acc.role.sync` |

  When `role_source` is `auto` (the default) it resolves at
  validation time to a per-`deploy_mode` value:

  | `deploy_mode` | resolved `role_source` |
  |---|---|
  | `standalone` | `files` |
  | `edge` | `mirror` |
  | `rhoai` | `crd` |

  Environment overrides: `ACC_ROLE_SOURCE`,
  `ACC_ROLE_SYNC_CONFLICT_WINDOW_S`,
  `ACC_ROLE_SYNC_EVENTS_SUBJECT`.

  **PR-1 is inert** — no behaviour change in the operator
  reconciler or `role_loader`.  This PR only lands the flag and
  its resolution so PR-2/PR-3/PR-4 can switch on it.  The TUI's
  Configuration screen surfaces the resolved value read-only
  (`Role sync: files (deploy_mode=standalone; proposal 010)`).

### Fixed

- **TUI repo-root discovery for pip-installed acc-tui.**  The
  Ecosystem + Configuration screens silently rendered empty
  Role / Skills / MCPs tables when ``acc-tui`` was run from
  outside the repo with no env vars set — the operator's actual
  failure mode from ``ACC TUI / ACC REVIEW 14.5.md``.

  ``acc/tui/path_resolution.py`` gains a new discovery tier
  between the module-anchored fallback and the cwd fallback:

  1. ``$ACC_REPO_ROOT`` env var (new) — if set, the directory's
     ``roles/`` / ``skills/`` / ``mcps/`` are used.
  2. Cwd walk-up — up to 8 ancestors are scanned for an
     ``acc-deploy.sh`` marker (or ``pyproject.toml`` + an ``acc/``
     subdirectory).  An operator who ``cd``'s anywhere inside
     their checkout gets the repo's manifests surfaced
     automatically.

  Existing env-var-per-dir (``ACC_ROLES_ROOT`` etc.) and
  module-anchored paths still take precedence, so nothing breaks
  in development or container layouts.

- **Empty-roles diagnostic on the Ecosystem screen.**  When the
  resolver can't find any roles (all four tiers miss), the
  screen now surfaces an operator-facing warning notify listing
  the env-var options + the walk-up convention, instead of
  silently rendering an empty table.

### Added

- **`tests/test_tui_user_experience.py`** — 19 UX-flow tests
  that exercise the operator's actual workflow against the
  repo's real ``roles/`` / ``skills/`` / ``mcps/`` (not synthetic
  ``tmp_path`` fixtures).  Covers all six issues from
  ``ACC REVIEW 14.5.md``: roles load, row-highlight populates
  detail, Schedule infusion button arms and fires, Edit
  role.yaml / role.md buttons invoke spawn, Skills + MCPs
  surface on Configuration, LLM Endpoints documents the config
  path.  Plus four new tests pinning the repo-discovery fix
  (env-var override, cwd walk-up, graceful fallback, typo'd
  env-var tolerance).

## [0.3.0] — 2026-05-14 — Slots 004 → 009 (operator-requested follow-ups)

### Added

- **`parent_role: str | None` on RoleDefinitionConfig** — proposal
  004.  First-class subrole hierarchy.  Default `None` keeps every
  existing role working with no migration.
- **Migrated `coding_agent_*` roles** declare
  `parent_role: coding_agent`.  Research roles stay flat
  (no top-level `research` parent).
- **Ecosystem subrole listing prefers declared parent_role.**  Two-
  pass lookup in `_subrole_siblings`: declared (scans every
  role.yaml's `parent_role`) → falls back to directory-name glob
  for unmigrated roles.  Markdown section label flips between
  "Subroles (declared)" and "Subroles (directory-derived)" so
  operators see which surface populated the list.
- **`acc/scheduler` package** — `Schedule` dataclass +
  `ScheduleStore` (YAML round-trip) + `next_fire_time` cron
  evaluator (subset: `* * * * *`, `*/N * * * *`, `M * * * *`,
  `0 H * * *`, `M H * * *`).  Proposal 005.
- **`acc-cli schedule` subcommand group** — `add` / `list` /
  `remove` / `run-once`.  Run-once is the daemon entry-point;
  operator wires it into cron / systemd-timer / Windows Task
  Scheduler.  Fires due schedules as TASK_ASSIGN signals on
  `acc.{cid}.task` with `from_agent=acc-scheduler`,
  `task_type=SCHEDULED`, `plan_id=schedule-<name>`.
- **`schedules/_example.yaml`** + `.gitignore` entry for
  `schedules/*.yaml` (operator-local schedules stay out of git;
  `_example.yaml` ships in-repo as a template).
- **`docs/role-authoring.md`** — boundary doc codifying the
  proposal 003 §10 memo: role.md owns narrative, role.yaml owns
  identity + defaults, Nucleus owns per-infusion deltas, Prompt
  owns task content only.  Proposal 006.
- **`acc-cli role audit <name>`** — content-drift linter.
  Codes LINT001 (yaml missing) → LINT005 (md H1 unrelated to
  yaml purpose).  Warnings-only by default; `--strict` exits 1.
  Heuristic substring-match for shared morphology (`research`
  matches `researcher`).
- **TUI Infuse form parity with CLI** — proposal 008.  The
  TUI's `action_apply` now loads the selected role's full
  `RoleDefinitionConfig.model_dump()` from disk and overlays the
  9 form fields, so the published `role_definition` is a
  superset of the CLI's wire shape (previously the TUI dropped
  ~6 fields).  `category_b_overrides` preserves disk-only keys
  and overlays only `token_budget` + `rate_limit_rpm`.  Closes
  the known parity gap noted in v0.2.0.
- **TUI Ecosystem: "Edit role.yaml" + "Edit role.md" buttons.**
  Proposal 007.  Spawns the operator's `$EDITOR` (resolved via
  env var with `$VISUAL` + platform fallback) on the selected
  role's files.  Non-blocking `Popen`; file-watcher from
  proposal 003 PR-3 catches the save and refreshes the detail
  pane.  Missing `role.md` is auto-created with a stub
  template + pointer at `docs/role-authoring.md`.

### Removed

- **TUI Ecosystem: Skills + MCPs + Active LLM Backends widgets.**
  Proposal 009.  These three tables (kept on Ecosystem for one
  release as a back-compat migration aid in proposal 003 PR-4)
  are removed.  Canonical home is the Configuration pane
  (pane 8) since v0.2.0.  Upload buttons (`Upload skill` /
  `Upload MCP`) move along with them.  Tests targeting the
  removed widgets are deleted; coverage lives in
  `tests/test_configuration_screen_pilot.py`.

## [0.2.0] — 2026-05-14 — TUI usability hardening (proposal 003)

Closes proposal 003 (operator's Obsidian vault — `ACC
Implementation/003 - ACC TUI usability hardening.md`).  Six PRs
landed on main between 2026-05-13 and 2026-05-14: #54 (PR-1),
#55 (PR-2), #56 (PR-3), #57 (PR-4), #58 (PR-5), #59 (PR-6).

### Added

- **TUI Ecosystem: `role.md` narrative surface.**  The role detail
  panel now reads `roles/<name>/role.md` alongside `role.yaml` and
  renders it in a `Markdown` widget at the top of a two-section
  collapsible.  The raw yaml is preserved under a second
  collapsible (closed by default).  Roles without a `role.md`
  show a friendly placeholder pointing operators at the
  forthcoming authoring guideline (slot 006).  (PR-2 of proposal
  003 — PR #55.)
- **TUI Ecosystem: role search filter.**  An `Input` widget above
  the ROLE LIBRARY DataTable narrows the visible rows by
  case-insensitive substring match against name / domain /
  persona.  Clearing the input restores the full list.  Backed by
  an in-memory cache (`_all_role_rows`) so the filter doesn't
  re-read disk per keystroke.  (PR-2.)
- **TUI Ecosystem: roles/ directory watcher.**  A polling task
  (default 2 s; configurable via `ACC_TUI_ROLE_WATCH_INTERVAL_S`)
  diffs a fingerprint of role names + per-file mtimes and posts
  a `RolesChangedMessage` when external edits to `role.yaml` or
  `role.md` are detected.  The handler reloads the role cache +
  re-applies the current filter substring (preserved across
  refresh) + re-renders the detail pane for the active row.
  Operator gets a 3-second toast confirming the refresh.
  (PR-3 of proposal 003 — PR #56.)
- **TUI Ecosystem: advisory selection lock.**  Selecting a role
  row takes an advisory `filelock.FileLock` on the role's
  `role.yaml`.lock; released on row change, screen unmount, or
  process exit.  Lock failure (another process holds it) surfaces
  as a warning toast — the operator can still proceed.  Most
  external editors ignore advisory locks, so this primarily
  protects against two TUI sessions stomping on each other.
  (PR-3.)
- **`RolesChangedMessage`** public message added to
  `acc/tui/messages.py` (PR-3).
- **TUI: Configuration pane (pane 8).**  New `ConfigurationScreen`
  at `acc/tui/screens/configuration.py` with three tabs:
  *LLM Endpoints*, *Skills*, *MCPs*.  Reachable via the new `8`
  keybinding from any screen.  (PR-4 of proposal 003 — PR #57.)
- **TUI: LLM Endpoints tab.**  Shows the configured
  `ACCConfig.llm` summary (backend, model, base_url, timeout) as
  read-only text plus a live per-agent table fed from snapshots.
  *Test connection* button HEAD-pings the configured `base_url`
  via stdlib `urllib.request` (no new dependency) and surfaces
  latency + status / unreachable reason.  Writing back to
  role.yaml under a new `llm_endpoint` key is deferred to a
  follow-up.  (PR-4.)
- **TUI: Skills + MCPs tabs (canonical home).**  The Skills and
  MCP-servers tables (plus their *Upload skill* / *Upload MCP*
  file-picker flows) now have their canonical home on the
  Configuration pane.  The Ecosystem copies remain for one
  release as a migration aid; a follow-up PR will remove them.
  (PR-4.)

### Changed

- **NavigationBar extended to 8 panes.**  Module docstring + key
  list + `BINDINGS` updated; every screen's local BINDINGS list
  now includes `("8", "navigate('configuration')",
  "Configuration")`.  (PR-4.)
- **Snapshot fan-out** in `acc/tui/app.py:_apply_snapshot` now
  pushes the active snapshot into the Configuration screen too,
  so its live LLM-backends table refreshes per HEARTBEAT.  (PR-4.)
- **TUI Performance: per-agent table extended.**  New columns
  Cluster, Intent, Subagents, Active task.  Cluster cell shows
  the short cluster_id when the agent is a member of an active
  cluster (sourced from `snap.cluster_topology`); Intent shows
  the first 80 chars of the agent's `task_progress_label`;
  Subagents shows the cluster's total member count; Active task
  shows `current/total` step + age since last heartbeat.
  (PR-5 of proposal 003 — PR #58.)
- **TUI Performance: CLUSTER OVERVIEW panel.**  Reuses the
  ClusterPanel widget from the Prompt screen so the same
  rendering produces consistent cluster_id / target_role /
  members / skill_in_use info across screens.  (PR-5.)
- **TUI Soma / Dashboard: governance counters get definitions.**
  Each Cat-A / Cat-B / Cat-C counter row is paired with a
  one-line definition pulled from a single
  `GOVERNANCE_TAXONOMY` constant at `acc/tui/screens/dashboard.py`
  module bottom (not view-hardcoded so the taxonomy text is
  editable in one place).  (PR-5.)
- **TUI Soma / Dashboard: TOKEN BUDGET BY CLUSTER panel.**  New
  panel rolls up per-agent `token_budget_utilization` grouped by
  `cluster_topology` membership; renders one row per active
  cluster as `cluster_id · target_role · N agents · avg X% /
  worst Y%` with colour coding (green < 75% / yellow < 90% /
  red ≥ 90% on worst single agent).  Empty state shows a calm
  placeholder.  (PR-5.)
- **TUI Ecosystem: directory-derived subrole listing.**  When the
  selected role has sibling directories matching `<role>_*` glob
  with a `role.yaml` (e.g. `coding_agent` → `coding_agent_architect`,
  `coding_agent_implementer`, …), they're listed under a "Subroles
  (directory-derived)" markdown section appended to the detail
  pane's `role.md` view.  Labelled explicitly as directory-derived
  because the first-class `parent_role` field is deferred to
  proposal 004.  (PR-6 of proposal 003 — PR #59.)

### Tests

- **CLI ↔ TUI infuse parity** (`tests/test_infuse_parity.py`,
  NEW, 7 cases).  Pins the ROLE_UPDATE payload envelope as
  byte-equivalent across both surfaces (modulo `ts`), pins the
  role_definition intersection-only parity (recursive — covers
  nested `category_b_overrides`), documents the TUI form's
  known field omissions vs the CLI's full pydantic
  `model_dump()` so regression in either direction surfaces
  immediately, and asserts that neither path leaks
  secret-shaped tokens (`api_key=` / `password=` / …) in the
  payload string form.  (PR-6.)

### Known parity gap (deferred follow-up)

The TUI Infuse form emits a 9-field subset of the full
`RoleDefinitionConfig`.  The CLI emits the full pydantic
`model_dump()`.  The test suite pins this state as the current
reality; closing it (either by extending the TUI form or by
teaching the arbiter to default-fill missing keys) is tracked
as out-of-scope and deferred to a follow-up proposal.

### Fixed

- **TUI Prompt: cancel-on-timeout.**  The Prompt screen now
  publishes `TASK_CANCEL` on `acc.{cid}.task.cancel` when the
  receive loop times out, instead of silently abandoning the
  in-flight task.  Without this fix, vLLM / llama.cpp backends
  kept generating against the dropped task; the operator's work
  was discarded and the late `TASK_COMPLETE` landed on a screen
  the operator had moved past.  (PR-1 of proposal 003 — PR #54.)

### Changed

- **TUI Prompt timeout default** raised from 60 s to 180 s for
  slow local LLM backends.  Configurable via the
  `ACC_PROMPT_TIMEOUT_S` environment variable.  (PR-1.)
- **TUI Prompt transcript message** when receive times out now
  reads "(cancelled after Ns — no reply; TASK_CANCEL published)"
  instead of "(timeout after 60s — no reply)".  Reflects the
  fact that the system actually cancelled rather than gave up.
  (PR-1.)

### Added

- `CHANGELOG.md` (this file) — Keep-a-Changelog format,
  introduced alongside the proposal 003 development cycle.
- `acc/tui/screens/prompt.py:_resolve_timeout()` helper —
  reads `ACC_PROMPT_TIMEOUT_S` with safe fallback to the
  default; warns on malformed / non-positive values.  (PR-1.)
- `acc/tui/screens/prompt.py:_mark_cancelled()` /
  `_is_cancelled()` — 256-entry FIFO of task_ids cancelled by
  the timeout path, for late-TASK_COMPLETE suppression.  Public
  API; not yet wired into the agent-entry append path (the
  channel layer already returns on first signal, so no
  late-reply hazard exists today).  (PR-1.)

## [0.1.0] — pre-proposal-003 baseline

Reconstructable from `git log`; not back-filled here.  Notable
landmarks for context:

- Sub-agent clustering (PRs #26–#30).
- Autoresearcher demo + iteration loop (PRs #41–#46).
- Operator (Kubernetes/OpenShift) scaffold (PRs #47–#51).
- Podman Desktop extension sibling repo
  (`flg77/acc-podman-desktop`) shipped to v0.3.0 in parallel.
