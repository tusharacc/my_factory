import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, FINISHED, type ImageStatus, type Project, type TaskSummary } from "../api";
import { useLive } from "../live";
import { Link } from "../router";
import { AnalyzeForm } from "../components/AnalyzeForm";
import { STATUS_TEXT, ago, statusTone } from "../stations";

function ImageState({ id }: { id: string }) {
  const [img, setImg] = useState<ImageStatus | null>(null);
  useEffect(() => {
    api.get<ImageStatus>(`/projects/${id}/image`).then(setImg).catch(() => setImg(null));
  }, [id]);
  if (!img) return <span className="muted">Checking image…</span>;
  if (img.mode !== "container") return <span className="muted">Runs on the host</span>;
  if (img.error) return <span className="image-state is-fault" title={img.error}>Docker unavailable</span>;
  return img.built ? (
    <span className="image-state is-ok" title={img.tag ?? ""}>Image ready</span>
  ) : (
    <span className="image-state" title={img.tag ?? ""}>Image builds on the next task</span>
  );
}

function ProjectRow({ p, tasks, reload }: { p: Project; tasks: TaskSummary[]; reload: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const active = tasks.filter((t) => !FINISHED.includes(t.status));
  const recent = tasks.filter((t) => FINISHED.includes(t.status)).slice(0, 4);

  const act = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <li className="project">
      <div className="project-main">
        <h2 className="project-name">{p.name}</h2>
        <code className="project-path">{p.path}</code>
        <p className="project-facts">
          {p.stack.length > 0 && <span>{p.stack.join(", ")}</span>}
          <span>{p.remote ? `GitHub ${p.remote.replace(/^.*github\.com[:/]/, "").replace(/\.git$/, "")}` : "Local only: delivers to a branch"}</span>
          <ImageState id={p.id} />
        </p>
      </div>
      <div className="project-tasks">
        {active.length === 0 && recent.length === 0 && <p className="muted">No tasks yet.</p>}
        <ul>
          {[...active, ...recent].map((t) => (
            <li key={t.id} className={`tone-${statusTone(t.status)}`}>
              <Link to={`/tasks/${t.id}`}>
                <span className="dot" aria-hidden="true" />
                <span className="project-task-title">{t.title}</span>
                <span className="muted">{STATUS_TEXT[t.status]}, {ago(t.updated_at)}</span>
              </Link>
            </li>
          ))}
        </ul>
      </div>
      <div className="project-actions">
        <Link className="button" to={`/requirements/${p.id}`}>Requirements</Link>
        {analyzing ? (
          <AnalyzeForm project={p.id} label="Start analysis" onCancel={() => setAnalyzing(false)} />
        ) : (
          <button className="button" onClick={() => setAnalyzing(true)}
            title="Reverse-engineer use cases and diagrams from the code, compare them with the docs, and list the gaps; you approve the result">
            Document requirements…
          </button>
        )}
        {confirming ? (
          <span className="confirm">
            Stop tracking {p.name}? Its repository is not touched.
            <button className="button is-fault" disabled={busy}
              onClick={() => act(async () => { await api.del(`/projects/${p.id}`); reload(); })}>
              Remove
            </button>
            <button className="button is-quiet" onClick={() => setConfirming(false)}>Keep</button>
          </span>
        ) : (
          <button className="button is-quiet" onClick={() => setConfirming(true)}>Remove…</button>
        )}
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
    </li>
  );
}

export function Projects() {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [path, setPath] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    Promise.all([api.get<Project[]>("/projects"), api.get<TaskSummary[]>("/tasks?limit=200")])
      .then(([p, t]) => {
        setProjects(p);
        setTasks(t);
      })
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith("task."));

  const add = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api.post("/projects", { path: path.trim() });
      setPath("");
      load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page projects">
      <header className="page-head">
        <h1>Projects</h1>
      </header>
      <form className="add-project" onSubmit={add}>
        <label htmlFor="project-path" className="field-label">Add a repository by its path on this machine</label>
        <div className="inline">
          <input id="project-path" value={path} onChange={(e) => setPath(e.target.value)}
            placeholder="~/code/my-app" spellCheck={false} autoComplete="off" />
          <button className="button is-primary" disabled={busy || !path.trim()}>Add project</button>
        </div>
        {error && <p className="form-error" role="alert">{error}</p>}
      </form>
      {projects && projects.length === 0 && (
        <p className="empty">No projects yet. Add a git repository above; the factory never changes your checkout.</p>
      )}
      <ul className="project-list">
        {projects?.map((p) => (
          <ProjectRow key={p.id} p={p} tasks={tasks.filter((t) => t.project_id === p.id)} reload={load} />
        ))}
      </ul>
    </div>
  );
}
