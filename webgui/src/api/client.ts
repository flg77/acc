// REST + WebSocket client for the acc-webgui FastAPI backend.
//
// The backend reuses acc-tui's NATSObserver, so the shapes here mirror
// `acc.tui.models.CollectiveSnapshot` (loosely typed — the snapshot
// evolves with the TUI data model, and the web frontend renders
// whatever fields are present).

export type Snapshot = Record<string, any>;

// A bearer token may be supplied (token-auth tier); oauth-proxy and
// OIDC modes carry the session via cookies / proxy headers instead.
let bearerToken: string | null =
  typeof localStorage !== "undefined" ? localStorage.getItem("acc.webgui.token") : null;

export function setToken(token: string | null): void {
  bearerToken = token;
  if (typeof localStorage !== "undefined") {
    if (token) localStorage.setItem("acc.webgui.token", token);
    else localStorage.removeItem("acc.webgui.token");
  }
}

export function getToken(): string | null {
  return bearerToken;
}

// True when the backend rejected the request for lack of a valid token.
// The app shell uses this to show the token-entry gate instead of an
// indefinite "Connecting…" spinner.
export function isAuthError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : String(err);
  return msg.startsWith("401") || msg.startsWith("403");
}

function authHeaders(): Record<string, string> {
  return bearerToken ? { Authorization: `Bearer ${bearerToken}` } : {};
}

async function getJSON<T>(path: string): Promise<T> {
  const resp = await fetch(path, { headers: { ...authHeaders() } });
  if (!resp.ok) throw new Error(`${resp.status} ${resp.statusText}`);
  return resp.json() as Promise<T>;
}

async function postJSON<T>(path: string, body: unknown): Promise<T> {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<T>;
}

// --- auth -------------------------------------------------------------------

// Unauthenticated probe — tells the SPA which login gate to render.
export const getAuthInfo = () => getJSON<{ mode: string }>("/api/auth-info");

// htpasswd-mode login: exchange username/password for a session token.
// Throws "401: ..." on bad credentials (see isAuthError).
export const login = (username: string, password: string) =>
  postJSON<{ token: string; user: string; role: string }>("/api/login", {
    username,
    password,
  });

// --- read ------------------------------------------------------------------

export const listCollectives = () =>
  getJSON<{ collectives: string[] }>("/api/collectives");

export const fetchSnapshot = (cid: string) =>
  getJSON<{ collective_id: string; snapshot: Snapshot | null }>(
    `/api/snapshot/${encodeURIComponent(cid)}`,
  );

// --- tracing ---------------------------------------------------------------

export const fetchPlanDag = (cid: string) =>
  getJSON<{ active_plans: Record<string, any> }>(
    `/api/trace/plan/${encodeURIComponent(cid)}`,
  );

export const fetchSignalFeed = (cid: string) =>
  getJSON<{ signals: any[] }>(`/api/trace/signals/${encodeURIComponent(cid)}`);

export const fetchAuditTimeline = (limit = 200) =>
  getJSON<{
    records: any[];
    tampered_indices: number[];
    chain_break_indices: number[];
    verified: boolean;
  }>(`/api/trace/audit?limit=${limit}`);

export const searchEpisodes = (cid: string, q: string) =>
  getJSON<{ results: any[] }>(
    `/api/trace/episodes/search?collective_id=${encodeURIComponent(cid)}&q=${encodeURIComponent(q)}`,
  );

// --- actions ---------------------------------------------------------------

// status "published" when the ROLE_UPDATE went out; "not_running" (with a
// note) when, in a cluster pod, no agent of that role exists to receive it —
// the operator spawns agents from the AgentCollective (proposal 056 §4.4).
export const infuseRole = (cid: string, roleDefinition: unknown) =>
  postJSON<{ status: string; note: string }>("/api/infuse", {
    collective_id: cid,
    role_definition: roleDefinition,
  });

// Where this WebGUI runs (proposal 056 §4.1): `cluster` is true in a pod the
// operator made, where roles/catalogs/packages are the operator's objects.
export type DeployInfo = { cluster: boolean; deploy_mode: string; corpus_name: string };

export const fetchDeployInfo = () => getJSON<DeployInfo>("/api/deploy");

// Where this WebGUI runs and what can be changed from here
// (acc.deploy.environment): per capability either available, or the sentence
// that says why not and what holds that truth instead.
export type Capability = { available: boolean; reason: string };
export type Environment = {
  kind: "cluster" | "standalone";
  cluster: boolean;
  deploy_mode: string;
  namespace: string;
  corpus: string;
  collectives: string[];
  detected_by: string;
  label: string;
  capabilities: Record<string, Capability>;
  runtime?: string;
};

export const fetchEnvironment = () => getJSON<Environment>("/api/environment");

// Where this deployment's traces go and what they carry (read-only).
export type Tracing = {
  declared_in: string;
  backend: string;
  exporting: boolean;
  collector: string;
  mlflow_endpoint: string;
  mlflow_workspace: string;
  mlflow_experiment_id: string;
  tracking_uri: string;
  message_text: boolean;
  message_text_off: string[];
  summary: string;
  errors: string[];
};

export const fetchTracing = () => getJSON<Tracing>("/api/tracing");

// The agentset — declared (collective.yaml / the AgentCollective) beside what
// the bus says is running.  One rule, in Python (acc.deployment.compare).
export type AgentState =
  | "converged"
  | "converging"
  | "awaiting"
  | "drift"
  | "missing"
  | "unknown";

export type AgentRow = {
  role: string;
  collective: string;
  replicas_declared: number;
  replicas_running: number;
  model_declared: string;
  models_running: string[];
  state: AgentState;
  reason: string;
};

export type Agentset = {
  declared_in: string;
  version: string;
  collective: string;
  read_at: number;
  bus: boolean;
  rows: AgentRow[];
  undeclared: { role: string; replicas_running: number; models_running: string[] }[];
  packages: { name: string; constraint: string; installed: string; phase: string }[];
  awaiting_packages: boolean;
  errors: string[];
};

export const fetchAgentset = (collectiveId: string) =>
  getJSON<Agentset>(`/api/agentset?collective=${encodeURIComponent(collectiveId)}`);

export type Whoami = { user: string; role: string };
export const fetchWhoami = () => getJSON<Whoami>("/api/whoami");

// `sessionId` names the conversation this prompt continues (RP-02). Only the
// id travels — prior turns are replayed server-side from the durable tracelog,
// so the browser cannot fabricate history. Omitting it yields a one-turn
// session, which is what this surface did for everyone until now.
export const sendPrompt = (
  cid: string,
  targetRole: string,
  content: string,
  targetAgentId?: string,
  sessionId?: string,
  // Per-request operating mode (AUTO | PLAN | ACCEPT_EDITS | ASK_PERMISSIONS) and
  // the workspace project the agent resolves file paths under. Both were
  // accepted by the channel long before this surface could send them.
  operatingMode?: string,
  workspace?: string,
  // Images for this turn, as the sha256 references `uploadAttachment` returned
  // (20260830-attachment-delivery-path). References, never bytes.
  attachments?: string[],
) =>
  postJSON<{
    task_id: string;
    session_id: string;
    output: string;
    blocked: boolean;
    block_reason: string;
    // 058 Phase 2 -- where the work is heading, and how often it asked.
    heading?: Heading | null;
    asks?: Record<string, number> | null;
  }>("/api/prompt", {
    collective_id: cid,
    target_role: targetRole,
    content,
    target_agent_id: targetAgentId ?? null,
    session_id: sessionId ?? null,
    operating_mode: operatingMode ?? "ASK_ONCE",
    workspace: workspace ?? null,
    attachments: attachments ?? [],
  });

// --- attachments (20260830-attachment-delivery-path) ------------------------

export type AttachmentRef = {
  sha256: string;
  media_type: string;
  size: number;
  width: number;
  height: number;
  filename: string;
};

// Uploads validate here (type, size, decodability); whether the role's model
// can take an image is decided at dispatch, where the backend is known.
export async function uploadAttachment(file: File): Promise<AttachmentRef> {
  const form = new FormData();
  form.append("file", file);
  const resp = await fetch("/api/attachments", {
    method: "POST",
    headers: { ...authHeaders() },
    body: form,
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<AttachmentRef>;
}

export type AttachmentCapability = {
  backend: string;
  accepts_images: boolean;
  max_bytes: number;
  supported: string[];
};
export const fetchAttachmentCapability = () =>
  getJSON<AttachmentCapability>("/api/attachments/capability");

export const oversightDecision = (
  cid: string,
  oversightId: string,
  decision: "APPROVE" | "REJECT",
  reason = "",
  // 058 Phase 2 -- the option chosen on a row that asks a question.
  answer = "",
) =>
  postJSON("/api/oversight", {
    collective_id: cid,
    oversight_id: oversightId,
    decision,
    reason,
    ...(answer ? { answer } : {}),
  });

// --- "ask once" missions (058 Phase 1/2) -----------------------------------

export interface MissionSummary {
  mission_id: string;
  status: string;
  used_calls: number;
  max_calls: number;
  roles_used: string[];
  approver: string;
  principal: string;
  workspace: string;
  created_ms: number;
  expires_ms: number;
  threads: string[];
  quarantine: { path: string; kept_at: string; ts_ms: number; role?: string }[];
}

export interface Heading {
  done: string[];
  refused: string[];
  waiting_on_you: string[];
  mission?: string;
  next: string;
}

// --- configuration (058 Phase 4: Settings -> Evals) --------------------------

export interface ConfigEntry {
  key: string;
  file: string;
  type: string;
  value: unknown;
  set: boolean;
  posture: boolean;
  writable: boolean;
  write_block_reason: string;
}

export const fetchConfiguration = () =>
  getJSON<{ entries: ConfigEntry[]; posture_keys: string[]; note: string }>("/api/config");

export const setConfigValue = (key: string, value: string) =>
  postJSON<{ key: string; after: unknown; note?: string }>("/api/config/set", { key, value });

export const missionControl = (
  cid: string,
  missionId: string,
  action: "close" | "revoke" | "purge" | "restore",
) =>
  postJSON("/api/mission", { collective_id: cid, mission_id: missionId, action });

// --- work board (20260903-work-board-webgui) -------------------------------

export interface BoardItem {
  id: string;
  kind: "plan_step" | "cluster_member" | "task" | "gate" | "external";
  title: string;
  status: "QUEUED" | "RUNNING" | "BLOCKED" | "DONE" | "FAILED";
  role: string;
  agent_id: string;
  status_detail: string;
  plan_id: string;
  step_id: string;
  task_id: string;
  parent: string;
  depends_on: string[];
  blocked_on: string;
  iteration: string;
  critique: string;
  outcome: string;
  output_head: string;
  updated_ts: number;
  executor: string;
  source: "acc" | "external";
  repo: string;
  cost_usd: number;
  tokens: number;
  can_cancel: boolean;
  can_retry: boolean;
  can_reassign: boolean;
}

export interface BoardColumn {
  status: BoardItem["status"];
  items: BoardItem[];
}

export const fetchBoard = (cid: string) =>
  getJSON<{ collective_id: string; generated_ts: number; columns: BoardColumn[] }>(
    `/api/board/${encodeURIComponent(cid)}`,
  );

export const boardControl = (
  cid: string,
  req: {
    kind: "plan_step" | "task";
    action: "cancel" | "retry" | "reassign";
    plan_id?: string;
    step_id?: string;
    task_id?: string;
    role?: string;
    reason?: string;
  },
) =>
  postJSON<{ status: string; signal: string; actor: string }>("/api/board/control", {
    collective_id: cid,
    ...req,
  });

export const testLLM = (baseUrl: string) =>
  postJSON<{ reachable: boolean; status_code?: number; latency_ms?: number }>(
    "/api/test-llm",
    { base_url: baseUrl },
  );

// --- governance / compliance / diagnostics / models (PR-W parity) ---------

// `error` + `hint` are set (and `layers` is empty) when this host has no
// regulatory_layer/ — the screen shows the reason, never three empty tables.
export const fetchGovernanceLayers = () =>
  getJSON<{ layers: any[]; root?: string; error?: string; hint?: string }>(
    "/api/governance/layers",
  );

export const fetchFrameworks = () =>
  getJSON<{ frameworks: any[] }>("/api/governance/frameworks");

export const fetchProposals = () =>
  getJSON<{ proposals: any[] }>("/api/governance/proposals");

export const fetchGoldenPrompts = () =>
  getJSON<{ prompts: any[] }>("/api/diagnostics/golden");

// --- diagnostics eval-history (proposal G WebGUI parity) -------------------

export type GoldenRun = {
  run_id: string;
  prompt_name: string;
  run_ts: number;
  task_id: string;
  passed: boolean;
  elapsed_ms: number;
  failures: string[];
  error: string;
  output_excerpt: string;
  input_tokens: number;
  cache_read_tokens: number;
  compliance_health_score: number;
  eval_verdict: string;
  mlflow_trace_url: string | null;
};

export const fetchGoldenDetail = (name: string) =>
  getJSON<{ prompt: any; definition_of_good: string[] }>(
    `/api/diagnostics/golden/${encodeURIComponent(name)}`,
  );

export const fetchGoldenHistory = (name: string, limit = 20) =>
  getJSON<{ name: string; runs: GoldenRun[]; versions: number[] }>(
    `/api/diagnostics/golden/${encodeURIComponent(name)}/history?limit=${limit}`,
  );

export const runGolden = (name: string, cid: string, timeoutS = 180) =>
  postJSON<GoldenRun>(`/api/diagnostics/golden/${encodeURIComponent(name)}/run`, {
    collective_id: cid,
    timeout_s: timeoutS,
  });

export const promoteGolden = (name: string) =>
  postJSON<{ status: string; role: string; eval_name: string; path: string }>(
    `/api/diagnostics/golden/${encodeURIComponent(name)}/promote`,
    {},
  );

export const fetchModels = () => getJSON<{ models: any[] }>("/api/models");

export const runGapScan = (frameworkId: string) =>
  postJSON<{
    framework_id: string;
    coverage_pct: number;
    gaps: number;
    proposals: number;
    mode: string;
  }>("/api/governance/gap-scan", { framework_id: frameworkId });

export const decideProposal = (
  proposalId: string,
  decision: "approve" | "reject",
) =>
  postJSON(
    `/api/governance/proposals/${encodeURIComponent(proposalId)}/decision`,
    { decision },
  );

// --- marketplace / catalogs / role authoring (WS-C, proposal 020) ----------

async function putJSON<T>(path: string, body: unknown): Promise<T> {
  const resp = await fetch(path, {
    method: "PUT",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<T>;
}

async function deleteJSON<T>(path: string): Promise<T> {
  const resp = await fetch(path, {
    method: "DELETE",
    headers: { ...authHeaders() },
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<T>;
}

async function patchJSON<T>(path: string, body: unknown): Promise<T> {
  const resp = await fetch(path, {
    method: "PATCH",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const detail = await resp.text();
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<T>;
}

export type MarketRow = {
  name: string;
  version: string;
  tier: string;
  tier_badge: string;
  catalog_id: string;
  catalog_mode: string;
  signer: string;
  install_marker: string;
};

// A catalog whose index could not be fetched — its packages are hidden from
// `rows`, so the Marketplace lists it as its own row (proposal 056 §4.5).
export type CatalogError = { id: string; url: string; error: string };

export type AvailableRoles = {
  rows: MarketRow[];
  catalog_errors: CatalogError[];
  // true in a cluster pod: Install is the operator's (AccPackageInstall).
  cluster: boolean;
};

export const fetchAvailableRoles = (filter = "") =>
  getJSON<AvailableRoles>(
    `/api/roles/available${filter ? `?filter=${encodeURIComponent(filter)}` : ""}`,
  );

export const installRole = (name: string, constraint?: string) =>
  postJSON<{
    install_marker: string;
    target_name: string;
    target_constraint: string;
  }>("/api/roles/install", { name, constraint: constraint ?? null });

// --- credentials (UX-07) — write-only: names come back, values never do ----

export type SecretTarget = { kind: string; where: string; writable: boolean; reason: string };
export type SecretRow = { name: string; used_by: string[]; seen_by: number };
export type SecretList = {
  target: SecretTarget;
  rows: SecretRow[];
  agents: { mounted: number; env: number; unknown: number };
};

export const fetchSecrets = () => getJSON<SecretList>("/api/secrets");

export const writeSecret = (name: string, value: string) =>
  postJSON<{ name: string; target: SecretTarget; written_by: string; note: string }>(
    `/api/secrets/${encodeURIComponent(name)}`, { value });

// --- branding — the shared corporate logo; colours stay in each browser ------

/** `stored`: the server keeps the logo for everyone (else: reason says why not). */
export type ServerBranding = { logo: string | null; stored: boolean; where: string; reason: string };

export const fetchBranding = () => getJSON<ServerBranding>("/api/branding");

export const setServerLogo = (logo: string) =>
  putJSON<{ written_by: string }>("/api/branding/logo", { logo });

export const removeServerLogo = () => deleteJSON<{ written_by: string }>("/api/branding/logo");

export type CatalogRow = {
  id: string;
  tier: string;
  mode: string;
  url: string;
  path: string;
  required_signer: { issuer: string; subject_pattern: string; key_path: string };
  priority: number;
  // "default" | "system" | "user" | "workspace" — only workspace is mutable.
  layer: string;
  read_only: boolean;
  shadowed_by: string;
  source: string;
};

export const fetchCatalogs = () => getJSON<CatalogRow[]>("/api/catalogs");

export const addCatalog = (body: {
  catalog_id: string;
  tier: string;
  mode: string;
  url?: string;
  path?: string;
  issuer: string;
  subject_pattern: string;
  key_path?: string;
  priority?: number;
}) => postJSON<{ action: string; catalog_id: string; path: string }>(
  "/api/catalogs",
  body,
);

export const removeCatalog = (catalogId: string) =>
  deleteJSON<{ action: string; catalog_id: string; path: string }>(
    `/api/catalogs/${encodeURIComponent(catalogId)}`,
  );

export const setCatalogPriority = (catalogId: string, priority: number) =>
  patchJSON<{ action: string; catalog_id: string; priority: number }>(
    `/api/catalogs/${encodeURIComponent(catalogId)}`,
    { priority },
  );

// --- role authoring (WS-C1/C2) ---------------------------------------------

// source: "in-tree" or the installed pack "@scope/name@version".
// write_block_reason says why `writable` is false ("" when it is true).
export type RoleRow = {
  role_id: string;
  has_md: boolean;
  source: string;
  writable: boolean;
  write_block_reason: string;
};

export const listRoles = () => getJSON<RoleRow[]>("/api/roles");

// The New-role gate: can a role be created under the in-tree root here?
export type RoleAuthoring = {
  roles_root: string;
  writable: boolean;
  write_block_reason: string;
  cluster: boolean;
};

export const fetchRoleAuthoring = () => getJSON<RoleAuthoring>("/api/roles/authoring");

export const getRoleYaml = (roleId: string) =>
  getJSON<{ role_id: string; yaml_text: string }>(
    `/api/roles/${encodeURIComponent(roleId)}/yaml`,
  );

export const getRoleMd = (roleId: string) =>
  getJSON<{ role_id: string; md_text: string }>(
    `/api/roles/${encodeURIComponent(roleId)}/md`,
  );

export const putRoleYaml = (roleId: string, yamlText: string) =>
  putJSON<{ role_id: string; action: string }>(
    `/api/roles/${encodeURIComponent(roleId)}/yaml`,
    { yaml_text: yamlText },
  );

export const putRoleMd = (roleId: string, mdText: string) =>
  putJSON<{ role_id: string; action: string }>(
    `/api/roles/${encodeURIComponent(roleId)}/md`,
    { md_text: mdText },
  );

export const createRole = (
  roleId: string,
  yamlText: string,
  mdText = "",
) =>
  postJSON<{ role_id: string; action: string }>("/api/roles", {
    role_id: roleId,
    yaml_text: yamlText,
    md_text: mdText,
  });

// --- live WebSocket --------------------------------------------------------

// Opens /ws/{cid}; calls onSnapshot for every CollectiveSnapshot push.
// Auto-reconnects with a short backoff.  Returns a close() function.
export function openSnapshotStream(
  cid: string,
  onSnapshot: (snap: Snapshot) => void,
): () => void {
  let closed = false;
  let ws: WebSocket | null = null;

  const connect = () => {
    if (closed) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    // Browsers cannot set an Authorization header on a WebSocket, so
    // bearer/JWT modes carry the token as a ?token= query param; header
    // modes (oauth-proxy / mtls) have no token and rely on the upgrade
    // request's headers.
    const tok = getToken();
    const q = tok ? `?token=${encodeURIComponent(tok)}` : "";
    ws = new WebSocket(
      `${proto}://${location.host}/ws/${encodeURIComponent(cid)}${q}`,
    );
    ws.onmessage = (ev) => {
      try {
        onSnapshot(JSON.parse(ev.data));
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onclose = () => {
      if (!closed) setTimeout(connect, 2000);
    };
  };
  connect();

  return () => {
    closed = true;
    ws?.close();
  };
}

// --- knowledge (20260928-rdf-provenance-and-memory-views, RDF-07) -----------
//
// Every view is built server-side for the session principal (acc/memory_views.py):
// an operator sees every note under their ceiling, anyone else the notes they are
// a source of. Nothing here filters, and nothing hidden is counted for a viewer.

export type Tier = "private" | "shared" | "hub";

export type NoteRow = {
  note_id: string;
  collective: string;
  role: string;
  tier: Tier;
  where: string;
  ceiling: string;
  summary: string;
  dissent: string;
  people: number;
  episodes: number;
  published_at: number;
  mine: boolean;
  /** From the durable note table; the 6 h hot cache no longer holds it. */
  stored_only?: boolean;
};

export type MemoryView = {
  collectives: string[];
  tiers: Record<Tier, NoteRow[]>;
  available: boolean;
  above_your_ceiling?: number;
};

export type LessonRow = {
  lesson_id: string;
  role: string;
  kind: string;
  domain: string;
  scope: string;
  ceiling: string;
  summary: string;
  dissent: string;
  confidence: number;
  ts: number;
  addressed: boolean;
  adopted_by: string[];
  used_by_tasks: number;
  outcomes: Record<string, number>;
  mine: boolean;
};

export type LearningsView = { collective: string; lessons: LessonRow[]; available: boolean };

export type LineageNode = {
  id: string;
  kind: "note" | "episodes" | "proposal" | "copy" | "approval" | "tasks" | "invalidated";
  label: string;
  tier?: Tier;
  ceiling?: string;
  role?: string;
  scope?: string;
  dissent?: string;
  destination?: string;
  people?: number;
  count?: number;
  who?: string;
  verdicts?: Record<string, number>;
};

/** Any node the knowledge graph component draws (lineage or map). */
export type GraphNode = {
  id: string;
  kind: string;
  label: string;
  tier?: Tier;
  ceiling?: string;
  people?: number;
  dissent?: string;
};

export type GraphView = { nodes: GraphNode[]; edges: { source: string; target: string; kind: string }[] };

export type LineageView = {
  note: string;
  nodes: LineageNode[];
  edges: { source: string; target: string; kind: string }[];
  above_your_ceiling?: number;
};

export type ContributionRow = {
  note_id: string;
  role: string;
  ceiling: string;
  summary: string;
  published_to: string[];
  in_hub: boolean;
  instances: number;
  used_by_tasks: number;
};

export type ContributionsView = { notes: ContributionRow[]; instances: number; erased?: number };

const knowledge = (cid: string, rest: string) =>
  `/api/knowledge/${encodeURIComponent(cid)}/${rest}`;

export const fetchMemory = (cid: string) => getJSON<MemoryView>(knowledge(cid, "memory"));

export const fetchLearnings = (cid: string, limit = 50) =>
  getJSON<LearningsView>(knowledge(cid, `learnings?limit=${limit}`));

export const fetchLineage = (cid: string, noteId: string) =>
  getJSON<LineageView>(knowledge(cid, `lineage/${encodeURIComponent(noteId)}`));

export const fetchContributions = (cid: string) =>
  getJSON<ContributionsView>(knowledge(cid, "contributions"));

// --- knowledge map + conflicts (over the named-graph store, #516) ------------

export type StoreGraph = { name: string; ceiling: string; triples: number; scope: string; source: string; modified: string };

export type MapNode = GraphNode & { attributes?: Record<string, string[]> };

export type MapView = {
  available: boolean;
  graphs: StoreGraph[];
  concepts: { iri: string; label: string; broader: string }[];
  focus: string;
  nodes: MapNode[];
  edges: { source: string; target: string; kind: string; graph: string }[];
  above_your_ceiling?: number;
};

export type Conflict = {
  subject: string;
  subject_label: string;
  predicate: string;
  predicate_label: string;
  values: { value: string; graph: string; ceiling: string; source: string }[];
};

export type ConflictsView = { available: boolean; conflicts: Conflict[] };

export const fetchKnowledgeMap = (cid: string, focus = "") =>
  getJSON<MapView>(knowledge(cid, focus ? `map?focus=${encodeURIComponent(focus)}` : "map"));

export const fetchConflicts = (cid: string) => getJSON<ConflictsView>(knowledge(cid, "conflicts"));
