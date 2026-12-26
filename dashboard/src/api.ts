// Typed client for the factory server (src/factory/server/app.py).

declare global {
  interface Window {
    __FACTORY__?: { token: string };
    EXCALIDRAW_ASSET_PATH?: string;
  }
}

// The page served by `factory serve` carries the token; in `npm run dev` pass ?token=… once.
function token(): string {
  const fromPage = window.__FACTORY__?.token;
  if (fromPage) return fromPage;
  const fromUrl = new URLSearchParams(location.search).get("token");
  if (fromUrl) sessionStorage.setItem("factory-token", fromUrl);
  return fromUrl ?? sessionStorage.getItem("factory-token") ?? "";
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method,
    headers: {
      "X-Factory-Token": token(),
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) {
    let detail = text;
    try {
      const parsed = JSON.parse(text);
      detail = typeof parsed.detail === "string" ? parsed.detail : JSON.stringify(parsed.detail);
    } catch {
      /* plain text */
    }
    throw new ApiError(res.status, detail || res.statusText);
  }
  const type = res.headers.get("content-type") ?? "";
  return (type.includes("json") ? JSON.parse(text) : text) as T;
}

export const api = {
  get: <T>(path: string) => call<T>("GET", path),
  post: <T>(path: string, body: unknown = {}) => call<T>("POST", path, body),
  put: <T>(path: string, body: unknown) => call<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => call<T>("PATCH", path, body),
  del: <T>(path: string) => call<T>("DELETE", path),
};

export function eventsUrl(after?: number): string {
  const q = new URLSearchParams({ token: token() });
  if (after !== undefined) q.set("after", String(after));
  return `/api/events?${q}`;
}

export function qs(params: Record<string, string | number | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

// ------------------------------------------------------------------- shapes

export type TaskStatus =
  | "queued"
  | "preparing"
  | "running"
  | "needs_input"
  | "awaiting_approval"
  | "delivering"
  | "done"
  | "failed"
  | "cancelled";

export type StageStatus = "running" | "succeeded" | "failed" | "skipped" | "waiting" | "superseded";

export interface StageRun {
  id: number;
  stage: string;
  attempt: number;
  backend: string | null;
  model: string | null;
  status: StageStatus;
  error: string | null;
  started_at: string | null;
  ended_at: string | null;
  has_artifact: boolean;
}

export interface TaskSummary {
  id: string;
  title: string;
  status: TaskStatus;
  size: string | null;
  project_id: string;
  project: string;
  current_stage: string | null;
  branch: string | null;
  /** The merge commit on GitHub (https://…), or where the work is (e.g. "local main abc1234"). */
  delivery_url: string | null;
  source: string;
  issue: { repo: string; number: number; url: string } | null;
  route: string[];
  created_at: string;
  updated_at: string;
  stages: StageRun[];
}

export interface Question {
  id: number;
  stage: string;
  text: string;
  answer: string | null;
  asked_at: string;
}

export interface Approval {
  version?: number;
  affected?: string[];
  summary?: string;
  [key: string]: unknown;
}

export interface TaskDetail extends TaskSummary {
  body: string;
  all_stages: StageRun[];
  questions: Question[];
  pending_questions: number[];
  error: string | null;
  approval: Approval | null;
  base: string | null;
  running_here: boolean;
}

export interface Project {
  id: string;
  name: string;
  path: string;
  remote: string | null;
  default_branch: string | null;
  watched: boolean;
  github: string | null;
  stack: string[];
}

/** What the chat remembers about a project (design §21.5). */
export interface ProjectMemory {
  provider: string;
  title: string;
  description: string;
  editable: boolean;
  providers: string[];
  view: {
    kind: "none" | "files" | "items";
    files: { name: string; size: number; text: string }[];
    items: { id: string; text: string; type: string; when: string }[];
    total: number;
    note: string;
  };
}

export interface ProjectIssue {
  number: number;
  title: string;
  url: string;
  labels: string[];
  /** Carries the factory label: the watcher turns it into a task. */
  started: boolean;
  task: string | null;
  task_status: string | null;
}

export interface WatcherStatus {
  running: boolean;
  label: string;
  poll_seconds: number;
  last_poll: string | null;
  last_error: string | null;
}

export interface ImageStatus {
  mode: string;
  tag: string | null;
  built: boolean | null;
  error: string | null;
}

export interface FactoryEvent {
  id: number;
  task_id: string | null;
  type: string;
  payload: Record<string, unknown>;
  at: string;
}

export interface Stats {
  backends: { name: string; used: number; cap: number; model: string | null }[];
  tasks: Record<string, number>;
  running_here: string[];
  runtime: string;
}

export interface UsageHistory {
  since: string;
  until: string;
  backends: { name: string; calls: number; failed: number; fallback: number; seconds: number; avg_seconds: number }[];
  days: { day: string; calls: Record<string, number> }[];
  stages: { stage: string; runs: number; succeeded: number; failed: number; avg_seconds: number | null }[];
  tasks: { by_status: Record<string, number>; by_size: Record<string, number>; total: number };
}

export interface LogFile {
  name: string;
  text: string;
}

// review / verify artifacts (src/factory/pipeline/artifacts.py)
export interface Finding {
  severity: "HIGH" | "MEDIUM" | "LOW";
  file: string | null;
  line: number | null;
  issue: string;
  suggestion: string;
  uc_ref: string | null;
}
export interface ReviewReport {
  findings: Finding[];
  verdict: "approve" | "changes_requested";
  summary: string;
}
export interface CriterionResult {
  criterion_id: string;
  status: "PASS" | "FAIL" | "MANUAL";
  evidence: string;
}
export interface VerifyReport {
  results: CriterionResult[];
  tests_run: string[];
  verdict: "pass" | "fail";
  summary: string;
}

// requirements (src/factory/requirements/schema.py)
export interface Actor {
  id: string;
  name: string;
  kind: "primary" | "secondary" | "system";
  description: string;
}
export interface Extension {
  at: string | number;
  condition: string;
  steps: string[];
}
export interface UseCase {
  id: string;
  title: string;
  status: "active" | "retired";
  goal: string;
  level: string;
  primary_actor: string;
  secondary_actors: string[];
  stakeholders: { who: string; interest: string }[];
  preconditions: string[];
  trigger: string;
  main_flow: string[];
  extensions: Extension[];
  errors: Extension[];
  postconditions: { success: string[]; failure: string[] };
  acceptance_criteria: { id: string; text: string }[];
  nfr: string[];
  relations: { type: string; target: string }[];
  history: { version: number; task: string | null; change: string }[];
}
export interface Requirements {
  version: number;
  system: { name: string; description?: string };
  actors: Actor[];
  use_cases: UseCase[];
}
export interface ReqVersion {
  sha: string;
  date: string;
  subject: string;
  version: number;
}
export interface ReqSnapshot {
  exists: boolean;
  path: string;
  source: "task" | "ref";
  ref: string | null;
  version: number;
  requirements: Requirements | null;
  diagrams: string[];
  changelog: string;
  versions: ReqVersion[];
  task: string | null;
  /** Tasks whose requirements aren't on the default branch yet (still running or waiting for you). */
  pending: { id: string; title: string; status: string; delivery_url: string | null }[];
}
export interface ReqDiff {
  added: string[];
  changed: Record<string, string[]>;
  retired: string[];
  actors_added: string[];
  summary: string;
}

export const PAUSED: TaskStatus[] = ["needs_input", "awaiting_approval"];
export const FINISHED: TaskStatus[] = ["done", "failed", "cancelled"];

// analyst output (AnalystReport); gaps compare existing docs with the code
export type GapKind = "contradiction" | "outdated" | "incomplete" | "undocumented";
export interface Gap {
  kind: GapKind;
  where: string;
  detail: string;
  uc_ref: string | null;
  suggestion: string;
}
export interface AnalystReport {
  summary: string;
  rationale: string;
  docs_read: string[];
  gaps: Gap[];
  version: number;
  affected: string[];
  diff_summary: string;
}

// --------------------------------------------------------------- chat (M7)

export interface ChatMessage {
  id: number;
  chat_id: string;
  role: "user" | "assistant" | "error";
  text: string;
  backend: string | null;
  model: string | null;
  commit: string | null;
  /** Commits GitHub's default branch had that the local one (which the answer read) lacked. */
  behind: number | null;
  /** What long-term memory did for this answer ("memory folder: 3 files, 2.1 KB"), or why not. */
  memory: string | null;
  seconds: number | null;
  created_at: string;
  issues: ChatIssue[];
}

/** A GitHub issue filed from a chat answer (issue-first work, design §20). */
export interface ChatIssue {
  id: number;
  repo: string;
  number: number;
  url: string;
  title: string;
  task: string | null; // set once the watcher has picked the issue up
  created_at: string;
}

/** POST /tasks on a GitHub project files an issue (design §20). */
export interface FiledIssue {
  issue: { repo: string; number: number; url: string; title: string };
  task: TaskSummary | null;
  note: string;
}

export interface Chat {
  id: string;
  project_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages_count: number;
  pending: boolean;
  messages?: ChatMessage[];
}

// ---------------------------------------------------------- extensions (M7)

export interface ExtensionInfo {
  name: string;
  title: string;
  description: string;
  enabled: boolean;
}

export interface ExtAction {
  id: string;
  label: string;
  hint: string;
  options: Record<string, string[]>;
}

export interface ExtRun {
  id: string;
  title: string;
  status: "ok" | "failed";
  at: string | null;
  commit: string | null;
  message: string;
  path: string | null;
  log: string | null;
  url: string | null;
  log_url: string | null;
}

export interface ExtView {
  ready: boolean;
  message: string;
  actions: ExtAction[];
  runs: ExtRun[];
  running: string | null;
}
