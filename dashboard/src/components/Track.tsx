import { LINE, STATION_LABEL, stations, type Station } from "../stations";
import type { TaskSummary } from "../api";

const STATE_TEXT = {
  pending: "not started",
  running: "working",
  waiting: "waiting for you",
  done: "done",
  failed: "failed",
  skipped: "skipped",
} as const;

function describe(s: Station): string {
  const by = s.backend ? ` (${s.backend})` : "";
  return `${STATION_LABEL[s.name]}: ${STATE_TEXT[s.state]}${by}`;
}

/** One task across the fixed station columns of the line board. */
export function BoardTrack({ task }: { task: TaskSummary }) {
  const st = stations(task);
  const byName = new Map(st.map((s) => [s.name, s]));
  const reached = st.map((s) => s.state !== "pending").lastIndexOf(true);
  const lastReached = reached >= 0 ? st[reached].name : null;
  const firstIdx = LINE.indexOf(st[0]?.name ?? "triage");
  const lastIdx = LINE.indexOf(st[st.length - 1]?.name ?? "deliver");
  const reachedIdx = lastReached ? LINE.indexOf(lastReached) : -1;
  return (
    <div className="board-track" role="img" aria-label={st.map(describe).join(", ")}>
      {LINE.map((name, i) => {
        const s = byName.get(name);
        const inSpan = i >= firstIdx && i <= lastIdx;
        const travelled = i <= reachedIdx;
        return (
          <div key={name} className="cell">
            {inSpan && i > firstIdx && (
              <span className={`seg seg-in ${travelled ? "is-travelled" : ""}`} />
            )}
            {inSpan && i < lastIdx && (
              <span className={`seg seg-out ${i < reachedIdx ? "is-travelled" : ""}`} />
            )}
            {s && <span className={`node is-${s.state}`} title={describe(s)} />}
          </div>
        );
      })}
    </div>
  );
}

/** The task page's larger track: only the task's own stations, labelled. */
export function RouteTrack({ task, selected, onSelect }: {
  task: TaskSummary;
  selected?: string | null;
  onSelect?: (name: string) => void;
}) {
  const st = stations(task);
  const reached = st.map((s) => s.state !== "pending").lastIndexOf(true);
  return (
    <ol className="route-track">
      {st.map((s, i) => (
        <li key={s.name} className={`stop is-${s.state} ${i <= reached ? "is-reached" : ""}`}>
          <button
            type="button"
            className={`stop-button ${selected === s.name ? "is-selected" : ""}`}
            onClick={() => onSelect?.(s.name)}
            aria-pressed={selected === s.name}
            aria-label={describe(s)}
            disabled={s.runs.length === 0}
          >
            <span className={`node is-${s.state}`} />
            <span className="stop-name">{STATION_LABEL[s.name]}</span>
            <span className="stop-meta">
              {s.state === "waiting" ? "waiting for you" : s.backend ?? (s.state === "skipped" ? "skipped" : "")}
              {s.runs.length > 1 && ` ×${s.runs.length}`}
            </span>
          </button>
        </li>
      ))}
    </ol>
  );
}
