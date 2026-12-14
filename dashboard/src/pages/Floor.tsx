import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, FINISHED, PAUSED, type FiledIssue, type Project, type TaskSummary } from "../api";
import { useLive } from "../live";
import { Link, navigate } from "../router";
import { BoardTrack } from "../components/Track";
import { LINE, STATION_LABEL, STATUS_TEXT, ago, statusTone } from "../stations";

const SIZES = [
  { value: "", label: "Let triage decide" },
  { value: "bug", label: "Bug" },
  { value: "small", label: "Small" },
  { value: "medium", label: "Medium" },
  { value: "large", label: "Large" },
];

// a task summary also has an `issue` field; only a filed issue has `note`
const isFiled = (o: TaskSummary | FiledIssue): o is FiledIssue => "note" in o;

function Composer({ projects, onCreated }: { projects: Project[]; onCreated: () => void }) {
  const [project, setProject] = useState("");
  const [text, setText] = useState("");
  const [size, setSize] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [filed, setFiled] = useState<FiledIssue | null>(null);
  const chosen = project || projects[0]?.id || "";
  const github = projects.find((p) => p.id === chosen)?.github ?? null;

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    setFiled(null);
    try {
      // a GitHub project's work starts as an issue (design §20); the reply says which
      const out = await api.post<TaskSummary | FiledIssue>("/tasks", { project: chosen, text, size: size || null });
      setText("");
      onCreated();
      if (isFiled(out)) {
        if (out.task) navigate(`/tasks/${out.task.id}`);
        else setFiled(out);
      } else {
        navigate(`/tasks/${out.id}`);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (projects.length === 0) {
    return (
      <div className="composer is-empty">
        <p>
          Add a repository on <Link to="/projects">Projects</Link> to give the factory its first task.
        </p>
      </div>
    );
  }
  return (
    <form className="composer" onSubmit={submit}>
      <label className="sr-only" htmlFor="task-text">Describe the task</label>
      <textarea
        id="task-text"
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder="Describe a change, a bug, or a feature. The first line becomes the title."
        rows={2}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) (e.currentTarget.form as HTMLFormElement).requestSubmit();
        }}
      />
      <div className="composer-row">
        <label>
          <span className="field-label">Project</span>
          <select value={chosen} onChange={(e) => setProject(e.target.value)}>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </label>
        <label>
          <span className="field-label">Size</span>
          <select value={size} onChange={(e) => setSize(e.target.value)}>
            {SIZES.map((s) => (
              <option key={s.value} value={s.value}>{s.label}</option>
            ))}
          </select>
        </label>
        <button className="button is-primary" disabled={busy || !text.trim()}>
          {busy ? "Starting…" : github ? "File issue & start" : "Start task"}
        </button>
      </div>
      {github && (
        <p className="composer-note muted">
          Work on this project starts as an issue in <code>{github}</code>, picked up by the factory.
        </p>
      )}
      {filed && (
        <p className="composer-note" role="status">
          Filed <a href={filed.issue.url} target="_blank" rel="noopener noreferrer">{filed.issue.repo}#{filed.issue.number}</a>. {filed.note}
        </p>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
    </form>
  );
}

function needs(t: TaskSummary): string {
  if (t.status === "awaiting_approval") return "Review the requirements change and approve it";
  return "Answer the agent's question";
}

export function Floor() {
  const [tasks, setTasks] = useState<TaskSummary[] | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [showAll, setShowAll] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(() => {
    Promise.all([api.get<TaskSummary[]>("/tasks?limit=100"), api.get<Project[]>("/projects")])
      .then(([t, p]) => {
        setTasks(t);
        setProjects(p);
        setError("");
      })
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith("task.") || e.type.startsWith("stage."));

  const waiting = (tasks ?? []).filter((t) => PAUSED.includes(t.status));
  const day = Date.now() - 24 * 3600 * 1000;
  const shown = (tasks ?? []).filter(
    (t) => showAll || !FINISHED.includes(t.status) || Date.parse(t.updated_at) > day,
  );

  return (
    <div className="page floor">
      <header className="page-head">
        <h1>Floor</h1>
      </header>

      {waiting.length > 0 && (
        <section className="attention" aria-labelledby="attention-h">
          <h2 id="attention-h">Waiting for you</h2>
          <ul>
            {waiting.map((t) => (
              <li key={t.id}>
                <Link to={`/tasks/${t.id}`} className="attention-item">
                  <span className="attention-title">{t.title}</span>
                  <span className="attention-need">{needs(t)}</span>
                  <span className="attention-project">{t.project}</span>
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}

      <Composer projects={projects} onCreated={load} />

      <section className="board" aria-labelledby="board-h">
        <div className="board-bar">
          <h2 id="board-h">On the line</h2>
          <label className="toggle">
            <input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} />
            Include finished tasks older than a day
          </label>
        </div>
        {error && <p className="form-error" role="alert">Can't reach the factory server: {error}</p>}
        {tasks && shown.length === 0 && (
          <p className="empty">Nothing on the line. Describe a task above to start one.</p>
        )}
        {shown.length > 0 && (
          <div className="board-table" role="table" aria-label="Tasks and their stations">
            <div className="board-row board-head" role="row">
              <span role="columnheader">Task</span>
              {LINE.map((n) => (
                <span key={n} role="columnheader" className="station-head">{STATION_LABEL[n]}</span>
              ))}
              <span role="columnheader">Status</span>
            </div>
            {shown.map((t) => (
              <Link key={t.id} to={`/tasks/${t.id}`} className={`board-row tone-${statusTone(t.status)}`} role="row">
                <span className="board-task" role="cell">
                  <span className="board-title">{t.title}</span>
                  <span className="board-sub">
                    <span>{t.project}</span>
                    <code>{t.id}</code>
                    {t.issue && <span>issue #{t.issue.number}</span>}
                  </span>
                </span>
                <span className="board-track-cell" role="cell">
                  <BoardTrack task={t} />
                </span>
                <span className="board-status" role="cell">
                  <span className="status-text">{STATUS_TEXT[t.status]}</span>
                  <span className="board-when">{ago(t.updated_at)}</span>
                </span>
              </Link>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
