// A task's route as stations on the line, with each station's state derived from its stage runs.
import type { StageRun, TaskStatus, TaskSummary } from "./api";

export const LINE = ["triage", "analyst", "approval", "spec", "implement", "review", "verify", "deliver"] as const;
export type StationName = (typeof LINE)[number];

export const STATION_LABEL: Record<StationName, string> = {
  triage: "Triage",
  analyst: "Requirements",
  approval: "Your approval",
  spec: "Spec",
  implement: "Implement",
  review: "Review",
  verify: "Verify",
  deliver: "Deliver",
};

export type StationState = "pending" | "running" | "waiting" | "done" | "failed" | "skipped";

export interface Station {
  name: StationName;
  state: StationState;
  runs: StageRun[]; // latest first
  backend: string | null;
}

/** Which station a stage run belongs to: review-2 and fix-2 → review, verify-fix-1 → verify. */
export function stationOf(stage: string): StationName | null {
  if (stage.startsWith("verify") || stage === "conformance") return "verify";
  if (stage.startsWith("review") || stage.startsWith("fix")) return "review";
  if (stage === "summary" || stage.startsWith("deliver")) return "deliver";
  return (LINE as readonly string[]).includes(stage) ? (stage as StationName) : null;
}

const NO_TRIAGE = ["analysis", "correction"];

function routeStations(task: TaskSummary): StationName[] {
  const names = new Set<StationName>();
  if (!NO_TRIAGE.includes(task.size ?? "")) names.add("triage");
  for (const step of task.route) {
    const s = step.replace(/\?$/, "").replace(/^gate:/, "").replace(/_loop$/, "");
    const st = stationOf(s);
    if (st) names.add(st);
  }
  for (const run of task.stages) {
    const st = stationOf(run.stage);
    if (st) names.add(st);
  }
  if (task.route.length === 0 && !NO_TRIAGE.includes(task.size ?? "")) return LINE.filter((n) => names.has(n));
  names.add("deliver");
  return LINE.filter((n) => names.has(n));
}

const ACTIVE: TaskStatus[] = ["preparing", "running", "delivering"];

export function stations(task: TaskSummary): Station[] {
  const result: Station[] = [];
  for (const name of routeStations(task)) {
    const runs = task.stages.filter((r) => stationOf(r.stage) === name).reverse();
    const latest = runs[0];
    let state: StationState = "pending";
    if (latest) {
      if (latest.status === "running") state = ACTIVE.includes(task.status) ? "running" : "failed";
      else if (latest.status === "waiting") state = "waiting";
      // a failed attempt while the task is still active is being retried or falling back
      else if (latest.status === "failed") state = ACTIVE.includes(task.status) ? "running" : "failed";
      else if (latest.status === "skipped") state = "skipped";
      else state = "done";
    }
    if (name === "approval" && task.status === "awaiting_approval") state = "waiting";
    if (name === "deliver") {
      if (task.status === "done") state = "done";
      else if (task.status === "delivering") state = "running";
      else if (task.status === "failed" && task.current_stage === "deliver") state = "failed";
    }
    result.push({ name, state, runs, backend: latest?.backend ?? null });
  }
  // a station before the furthest one reached that never ran was passed by (e.g. a gate skipped
  // because the requirements didn't change)
  const furthest = result.map((s) => s.state !== "pending").lastIndexOf(true);
  return result.map((s, i) => (i < furthest && s.state === "pending" ? { ...s, state: "skipped" } : s));
}

export const STATUS_TEXT: Record<TaskStatus, string> = {
  queued: "Queued",
  preparing: "Preparing",
  running: "Running",
  needs_input: "Needs your answer",
  awaiting_approval: "Needs your approval",
  delivering: "Delivering",
  done: "Delivered",
  failed: "Failed",
  cancelled: "Cancelled",
};

export function statusTone(s: TaskStatus): "work" | "attend" | "ok" | "fault" | "quiet" {
  if (s === "needs_input" || s === "awaiting_approval") return "attend";
  if (s === "done") return "ok";
  if (s === "failed") return "fault";
  if (s === "cancelled" || s === "queued") return "quiet";
  return "work";
}

export function ago(iso: string | null | undefined): string {
  if (!iso) return "";
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function duration(run: StageRun): string {
  if (!run.started_at) return "";
  const end = run.ended_at ? Date.parse(run.ended_at) : Date.now();
  const s = Math.max(0, Math.round((end - Date.parse(run.started_at)) / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}
