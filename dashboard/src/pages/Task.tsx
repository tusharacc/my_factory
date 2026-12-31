import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  api,
  ApiError,
  FINISHED,
  qs,
  type FactoryEvent,
  type LogFile,
  type ReviewReport,
  type StageRun,
  type TaskDetail,
  type VerifyReport,
} from "../api";
import { useEventStream, useLive } from "../live";
import { Link } from "../router";
import { RouteTrack } from "../components/Track";
import { Gaps, useAnalysis } from "../components/Gaps";
import { STATION_LABEL, STATUS_TEXT, ago, duration, stationOf, stations, statusTone } from "../stations";

type Tab = "activity" | "stages" | "diff" | "review" | "verify";

// ------------------------------------------------------------------ helpers

function useAction(after: () => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      after();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

function eventText(e: FactoryEvent): string | null {
  const p = e.payload as Record<string, unknown>;
  const stage = typeof p.stage === "string" ? p.stage : "";
  switch (e.type) {
    case "log.line":
      return String(p.text ?? "");
    case "task.created":
      return "Task created";
    case "task.routed":
      return `Triage sized it ${p.size}: route ${(p.route as string[] | undefined)?.join(", ") ?? ""}`;
    case "stage.started":
      return `${stage} started${p.backend ? ` on ${p.backend}` : ""}`;
    case "stage.succeeded":
      return `${stage} finished`;
    case "stage.failed":
      return `${stage} failed: ${p.error ?? ""}`;
    case "stage.waiting":
      return `${stage} asked a question`;
    case "stage.skipped":
      return `${stage} skipped${p.reason ? `: ${p.reason}` : ""}`;
    case "task.needs_input":
      return "Waiting for your answer";
    case "task.awaiting_approval":
      return "Waiting for your approval of the requirements";
    case "task.answered":
      return "Answer recorded";
    case "task.approved":
      return "Requirements approved";
    case "task.changes_requested":
      return `Changes requested: ${p.comment ?? ""}`;
    case "task.delivering":
      return "Delivering";
    case "delivery.conflict":
      return `${p.branch ?? "main"} moved and conflicts (${(p.files as string[] | undefined)?.join(", ") ?? ""}): merging it in and resolving (round ${p.round ?? 1})`;
    case "task.done":
      if (p.kind === "none") return "Done: no code changes were needed";
      {
        const head = p.kind === "branch" ? `Left ${p.url}` : `Merged into ${p.branch ?? "main"}${p.url ? `: ${p.url}` : ""}`;
        const install = p.install ? ` · installed with ${p.install}` : "";
        const pushed = p.kind === "merged" ? " · pushed" : "";
        const notes = Array.isArray(p.notes) && p.notes.length ? ` (${p.notes.join(" ")})` : "";
        return head + install + pushed + notes;
      }
    case "task.failed":
      return `Failed: ${p.error ?? ""}`;
    case "task.cancelled":
      return "Cancelled";
    case "task.retry":
      return `Retry${p.from_stage ? ` from ${p.from_stage}` : ""}`;
    default:
      return null;
  }
}

function clock(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// -------------------------------------------------------------- attention

function Attention({ task, reload }: { task: TaskDetail; reload: () => void }) {
  const { busy, error, run } = useAction(reload);
  const [answers, setAnswers] = useState<Record<number, string>>({});
  const [comment, setComment] = useState("");
  const pending = task.questions.filter((q) => task.pending_questions.includes(q.id));
  const analysis = useAnalysis(task.status === "awaiting_approval" ? task.id : null, task.updated_at);

  if (task.status === "needs_input" && pending.length > 0) {
    return (
      <section className="attention-panel" aria-labelledby="attn-h">
        <h2 id="attn-h">{pending.length === 1 ? "The agent has a question" : `The agents have ${pending.length} questions`}</h2>
        {pending.map((q) => (
          <form
            key={q.id}
            className="question"
            onSubmit={(e: FormEvent) => {
              e.preventDefault();
              run(() => api.post(`/tasks/${task.id}/answer`, { text: answers[q.id] ?? "", question_id: q.id }));
            }}
          >
            <p className="question-text">
              <span className="question-stage">{q.stage}</span>
              {q.text}
            </p>
            <label className="sr-only" htmlFor={`answer-${q.id}`}>Your answer</label>
            <textarea
              id={`answer-${q.id}`}
              rows={3}
              value={answers[q.id] ?? ""}
              onChange={(e) => setAnswers({ ...answers, [q.id]: e.target.value })}
            />
            <button className="button is-attend" disabled={busy || !(answers[q.id] ?? "").trim()}>
              Send answer and continue
            </button>
          </form>
        ))}
        {error && <p className="form-error" role="alert">{error}</p>}
      </section>
    );
  }

  if (task.status === "awaiting_approval") {
    const a = task.approval ?? {};
    return (
      <section className="attention-panel" aria-labelledby="attn-h">
        <h2 id="attn-h">{a.version ? `Approve requirements v${a.version}` : "Approve the requirements change"}</h2>
        {typeof a.summary === "string" && <p>{a.summary}</p>}
        {analysis && analysis.gaps?.length > 0 && (
          <div className="approval-gaps">
            <h3>Documentation gaps found</h3>
            <Gaps report={analysis} />
          </div>
        )}
        {Array.isArray(a.affected) && a.affected.length > 0 && (
          <p className="affected">
            Use cases touched: {a.affected.map((id) => <code key={id}>{id}</code>)}
          </p>
        )}
        <p>
          <Link className="button" to={`/requirements/${task.project_id}${qs({ task: task.id })}`}>
            Review diagrams and use cases
          </Link>
        </p>
        <div className="approval-actions">
          <button className="button is-attend" disabled={busy} onClick={() => run(() => api.post(`/tasks/${task.id}/approve`))}>
            Approve and continue
          </button>
          <form
            className="revise"
            onSubmit={(e) => {
              e.preventDefault();
              run(() => api.post(`/tasks/${task.id}/request-changes`, { comment }));
            }}
          >
            <label htmlFor="revise-comment" className="field-label">Or ask for changes</label>
            <textarea id="revise-comment" rows={2} value={comment} onChange={(e) => setComment(e.target.value)}
              placeholder="What should the requirements say instead?" />
            <button className="button" disabled={busy || !comment.trim()}>Request changes</button>
          </form>
        </div>
        {error && <p className="form-error" role="alert">{error}</p>}
      </section>
    );
  }

  if (task.status === "failed") {
    return (
      <section className="fault-panel" aria-labelledby="fault-h">
        <h2 id="fault-h">The task stopped</h2>
        <pre className="fault-text">{task.error ?? "See the activity log for details."}</pre>
        <p>Fix the cause (credentials, limits, the repository), then retry below.</p>
      </section>
    );
  }
  return null;
}

function Actions({ task, reload }: { task: TaskDetail; reload: () => void }) {
  const { busy, error, run } = useAction(reload);
  const ran = stations(task).filter((s) => s.runs.length > 0 && s.name !== "approval");
  const [from, setFrom] = useState("");
  const finished = FINISHED.includes(task.status);
  const retryable = task.status === "failed" || task.status === "cancelled" || task.status === "done";
  const stageFor = (station: string): string | null => {
    // retry --from takes a stage name; the review/verify stations map to their loops' first stage
    const st = ran.find((s) => s.name === station);
    const oldest = st?.runs[st.runs.length - 1];
    return oldest?.stage ?? null;
  };
  return (
    <section className="actions" aria-label="Task actions">
      {retryable && (
        <form
          className="retry"
          onSubmit={(e) => {
            e.preventDefault();
            run(() => api.post(`/tasks/${task.id}/retry`, { from_stage: from ? stageFor(from) : null }));
          }}
        >
          <label>
            <span className="field-label">Retry from</span>
            <select value={from} onChange={(e) => setFrom(e.target.value)}>
              <option value="">Where it stopped</option>
              {ran.map((s) => (
                <option key={s.name} value={s.name}>{STATION_LABEL[s.name]}</option>
              ))}
            </select>
          </label>
          <button className="button" disabled={busy}>Retry</button>
        </form>
      )}
      {task.status === "queued" && !task.running_here && (
        <button className="button is-primary" disabled={busy} onClick={() => run(() => api.post(`/tasks/${task.id}/start`))}>
          Start
        </button>
      )}
      {!finished && (
        <button className="button is-quiet" disabled={busy} onClick={() => run(() => api.post(`/tasks/${task.id}/cancel`))}>
          Cancel task
        </button>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
    </section>
  );
}

// ------------------------------------------------------------------ tabs

function Activity({ task }: { task: TaskDetail }) {
  const [events, setEvents] = useState<FactoryEvent[]>([]);
  const box = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  useEffect(() => {
    api.get<FactoryEvent[]>(`/events/recent${qs({ task: task.id, limit: 500 })}`).then(setEvents).catch(() => {});
  }, [task.id]);
  useEventStream(
    (e) => setEvents((prev) => (prev.some((p) => p.id === e.id) ? prev : [...prev.slice(-999), e])),
    (e) => e.task_id === task.id,
    [task.id],
  );
  useEffect(() => {
    // scroll the log box only, never the page
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [events, follow]);
  const lines = events.map((e) => ({ e, text: eventText(e) })).filter((l) => l.text);
  return (
    <div className="activity">
      <label className="toggle">
        <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} />
        Follow new lines
      </label>
      <div className="log" role="log" aria-live="polite" ref={box}>
        {lines.length === 0 && <p className="empty">No activity yet.</p>}
        {lines.map(({ e, text }) => (
          <div key={e.id} className={`log-line kind-${e.type.split(".")[0]} ev-${e.type.replace(".", "-")}`}>
            <time dateTime={e.at}>{clock(e.at)}</time>
            <span>{text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function RunDetail({ task, run }: { task: TaskDetail; run: StageRun }) {
  const [artifact, setArtifact] = useState<unknown>(null);
  const [logs, setLogs] = useState<LogFile[] | null>(null);
  useEffect(() => {
    if (run.has_artifact) {
      api.get(`/tasks/${task.id}/artifact/${run.stage}`).then(setArtifact).catch(() => setArtifact(null));
    }
    api.get<LogFile[]>(`/tasks/${task.id}/logs${qs({ stage: run.stage })}`).then(setLogs).catch(() => setLogs([]));
  }, [task.id, run.stage, run.has_artifact, run.status]);
  const log = logs?.find((l) => l.name === `${run.stage}-${run.attempt}.log`) ?? logs?.[logs.length - 1];
  return (
    <div className="run-detail">
      {run.error && <pre className="fault-text">{run.error}</pre>}
      {artifact !== null && (
        <details open>
          <summary>Output</summary>
          <pre className="code">{JSON.stringify(artifact, null, 2)}</pre>
        </details>
      )}
      <details open={!artifact}>
        <summary>Agent log{log ? ` (${log.name})` : ""}</summary>
        {logs === null ? <p className="empty">Loading…</p> : log ? <pre className="code log-text">{log.text}</pre> : <p className="empty">No log for this run.</p>}
      </details>
    </div>
  );
}

function Stages({ task, station }: { task: TaskDetail; station: string | null }) {
  const runs = task.all_stages.filter((r) => !station || stationOf(r.stage) === station);
  const [open, setOpen] = useState<number | null>(null);
  return (
    <div className="stages">
      {station && <p className="filter-note">Showing {STATION_LABEL[station as keyof typeof STATION_LABEL]} only. Select it again on the track to show all.</p>}
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Stage</th>
            <th scope="col">Agent</th>
            <th scope="col">Attempt</th>
            <th scope="col">Result</th>
            <th scope="col">Time</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <FragmentRow key={r.id} run={r} open={open === r.id} onToggle={() => setOpen(open === r.id ? null : r.id)} task={task} />
          ))}
        </tbody>
      </table>
      {runs.length === 0 && <p className="empty">No stages have run yet.</p>}
    </div>
  );
}

function FragmentRow({ run, open, onToggle, task }: { run: StageRun; open: boolean; onToggle: () => void; task: TaskDetail }) {
  return (
    <>
      <tr className={`run-row is-${run.status}`}>
        <td>
          <button type="button" className="disclosure" aria-expanded={open} onClick={onToggle}>
            {run.stage}
          </button>
        </td>
        <td>
          {run.backend ?? ""}
          {run.model && <span className="muted"> {run.model}</span>}
        </td>
        <td className="num">{run.attempt}</td>
        <td><span className={`run-status is-${run.status}`}>{run.status}</span></td>
        <td className="num">{duration(run)}</td>
      </tr>
      {open && (
        <tr className="run-expand">
          <td colSpan={5}>
            <RunDetail task={task} run={run} />
          </td>
        </tr>
      )}
    </>
  );
}

function Diff({ task }: { task: TaskDetail }) {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => {
    api.get<string>(`/tasks/${task.id}/diff`).then(setText).catch(() => setText(""));
  }, [task.id, task.updated_at]);
  if (text === null) return <p className="empty">Loading…</p>;
  if (!text.trim()) return <p className="empty">No changes on the task branch yet.</p>;
  const lines = text.split("\n");
  const files = lines.filter((l) => l.startsWith("diff --git")).length;
  const cap = 5000;
  return (
    <div className="diff">
      <p className="muted">
        {files} file{files === 1 ? "" : "s"} changed against <code>{task.base?.slice(0, 10)}</code>
      </p>
      <pre className="code diff-text">
        {lines.slice(0, cap).map((l, i) => {
          const cls = l.startsWith("diff --git") ? "d-file" : l.startsWith("@@") ? "d-hunk"
            : l.startsWith("+") && !l.startsWith("+++") ? "d-add" : l.startsWith("-") && !l.startsWith("---") ? "d-del" : "";
          return <span key={i} className={cls}>{l}{"\n"}</span>;
        })}
      </pre>
      {lines.length > cap && <p className="muted">Showing the first {cap} lines of {lines.length}.</p>}
    </div>
  );
}

function useRounds<T>(task: TaskDetail, prefix: "review" | "verify") {
  const rounds = task.stages.filter((r) => r.has_artifact && new RegExp(`^${prefix}-\\d+$`).test(r.stage));
  const [pick, setPick] = useState<string | null>(null);
  const stage = pick ?? rounds[rounds.length - 1]?.stage ?? null;
  const [data, setData] = useState<T | null>(null);
  useEffect(() => {
    setData(null);
    if (stage) api.get<T>(`/tasks/${task.id}/artifact/${stage}`).then(setData).catch(() => setData(null));
  }, [task.id, stage, rounds.length]);
  const picker = rounds.length > 1 && (
    <label className="round-pick">
      <span className="field-label">Round</span>
      <select value={stage ?? ""} onChange={(e) => setPick(e.target.value)}>
        {rounds.map((r) => (
          <option key={r.id} value={r.stage}>{r.stage}</option>
        ))}
      </select>
    </label>
  );
  return { stage, data, picker };
}

function Review({ task }: { task: TaskDetail }) {
  const { stage, data, picker } = useRounds<ReviewReport>(task, "review");
  if (!stage) return <p className="empty">No review yet.</p>;
  if (!data) return <p className="empty">Loading…</p>;
  return (
    <div className="review">
      <div className="verdict-row">
        <span className={`verdict ${data.verdict === "approve" ? "is-ok" : "is-fault"}`}>
          {data.verdict === "approve" ? "Approved" : "Changes requested"}
        </span>
        {picker}
      </div>
      {data.summary && <p>{data.summary}</p>}
      {data.findings.length === 0 ? (
        <p className="empty">No findings.</p>
      ) : (
        <ul className="findings">
          {data.findings.map((f, i) => (
            <li key={i} className={`finding sev-${f.severity.toLowerCase()}`}>
              <span className="sev">{f.severity.toLowerCase()}</span>
              <div>
                {f.file && <code className="where">{f.file}{f.line ? `:${f.line}` : ""}</code>}
                <p>{f.issue}</p>
                {f.suggestion && <p className="muted">{f.suggestion}</p>}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Verify({ task }: { task: TaskDetail }) {
  const { stage, data, picker } = useRounds<VerifyReport>(task, "verify");
  if (!stage) return <p className="empty">Not verified yet.</p>;
  if (!data) return <p className="empty">Loading…</p>;
  return (
    <div className="verify">
      <div className="verdict-row">
        <span className={`verdict ${data.verdict === "pass" ? "is-ok" : "is-fault"}`}>
          {data.verdict === "pass" ? "Passed" : "Failed"}
        </span>
        {picker}
      </div>
      {data.summary && <p>{data.summary}</p>}
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Criterion</th>
            <th scope="col">Result</th>
            <th scope="col">Evidence</th>
          </tr>
        </thead>
        <tbody>
          {data.results.map((r) => (
            <tr key={r.criterion_id}>
              <td><code>{r.criterion_id}</code></td>
              <td><span className={`result is-${r.status.toLowerCase()}`}>{r.status}</span></td>
              <td>{r.evidence}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {data.tests_run.length > 0 && (
        <>
          <h3>Commands run</h3>
          <ul className="commands">
            {data.tests_run.map((t, i) => <li key={i}><code>{t}</code></li>)}
          </ul>
        </>
      )}
    </div>
  );
}

function Delivery({ task }: { task: TaskDetail }) {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => {
    api.get<string>(`/tasks/${task.id}/delivery`).then(setText).catch(() => setText(null));
  }, [task.id, task.updated_at]);
  if (!text) return null;
  return (
    <details className="brief" open={!task.delivery_url}>
      <summary>{task.delivery_url ? "Merge commit message" : "What the agents found"}</summary>
      <pre className="code delivery-text">{text}</pre>
    </details>
  );
}

// ------------------------------------------------------------------- page

export function TaskPage({ id }: { id: string }) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [missing, setMissing] = useState("");
  const [tab, setTab] = useState<Tab>("activity");
  const [station, setStation] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .get<TaskDetail>(`/tasks/${id}`)
      .then((t) => {
        setTask(t);
        setMissing("");
      })
      .catch((e: Error) => setMissing(e instanceof ApiError && e.status === 404 ? `No task ${id}.` : e.message));
  }, [id]);
  useEffect(load, [load]);
  useLive(load, (e) => e.task_id === task?.id && e.type !== "log.line", [task?.id]);

  const tabs = useMemo(
    () => [
      { id: "activity" as Tab, label: "Activity" },
      { id: "stages" as Tab, label: "Stages" },
      { id: "diff" as Tab, label: "Diff" },
      { id: "review" as Tab, label: "Review" },
      { id: "verify" as Tab, label: "Verify" },
    ],
    [],
  );

  if (missing) return <div className="page"><p className="form-error">{missing}</p><Link to="/">Back to the floor</Link></div>;
  if (!task) return <div className="page"><p className="empty">Loading…</p></div>;

  const select = (name: string) => {
    setStation(station === name ? null : name);
    setTab("stages");
  };
  return (
    <div className={`page task tone-${statusTone(task.status)}`}>
      <header className="page-head task-head">
        <p className="crumbs">
          <Link to="/projects">{task.project}</Link>
          <code>{task.id}</code>
          {task.size && <span className="size">{task.size}</span>}
          {task.issue && (
            <a href={task.issue.url} target="_blank" rel="noreferrer">From issue #{task.issue.number}</a>
          )}
        </p>
        <h1>{task.title}</h1>
        <p className="task-state">
          <span className="status-text">{STATUS_TEXT[task.status]}</span>
          <span className="muted">updated {ago(task.updated_at)}</span>
          {task.delivery_url && (
            task.delivery_url.startsWith("http")
              ? <a href={task.delivery_url} target="_blank" rel="noreferrer">Merged: view commit</a>
              : <span className="muted">Delivered: {task.delivery_url}</span>
          )}
          {task.status === "done" && !task.delivery_url && (
            <span className="muted">No code changes were needed: the findings are below</span>
          )}
          {task.branch && <code className="branch">{task.branch}</code>}
        </p>
      </header>

      <RouteTrack task={task} selected={station} onSelect={select} />

      <Attention task={task} reload={load} />
      <Actions task={task} reload={load} />

      {task.status === "done" && <Delivery task={task} />}

      <details className="brief">
        <summary>Task description</summary>
        <p className="brief-text">{task.body}</p>
      </details>

      <div className="tabs" role="tablist" aria-label="Task details">
        {tabs.map((t) => (
          <button key={t.id} role="tab" type="button" id={`tab-${t.id}`} aria-selected={tab === t.id}
            aria-controls={`panel-${t.id}`} className={tab === t.id ? "is-active" : ""} onClick={() => setTab(t.id)}>
            {t.label}
          </button>
        ))}
      </div>
      <div className="tab-panel" role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "activity" && <Activity task={task} />}
        {tab === "stages" && <Stages task={task} station={station} />}
        {tab === "diff" && <Diff task={task} />}
        {tab === "review" && <Review task={task} />}
        {tab === "verify" && <Verify task={task} />}
      </div>
    </div>
  );
}
