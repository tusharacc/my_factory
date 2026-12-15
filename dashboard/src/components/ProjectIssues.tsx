// A GitHub project's open issues, read from GitHub when opened. Issues filed on GitHub
// without the factory label are the backlog: "Start work" labels one, so the watcher
// turns it into a task now (DESIGN §20).

import { useCallback, useState } from "react";
import { api, type ProjectIssue, type TaskStatus } from "../api";
import { Link } from "../router";
import { STATUS_TEXT } from "../stations";

export function ProjectIssues({ project, label, onStarted }: {
  project: string;
  label: string;
  onStarted: () => void;
}) {
  const [issues, setIssues] = useState<ProjectIssue[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      setIssues(await api.get<ProjectIssue[]>(`/projects/${project}/issues`));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }, [project]);

  const start = async (i: ProjectIssue) => {
    setBusy(i.number);
    setError("");
    setNote("");
    try {
      const out = await api.post<{ task: { id: string } | null; note: string }>(
        `/projects/${project}/issues/${i.number}/start`,
      );
      setNote(out.task ? `#${i.number} is now task ${out.task.id}.` : out.note);
      onStarted();
      await load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const backlog = issues?.filter((i) => !i.task && !i.started).length ?? 0;
  return (
    <details className="project-issues" onToggle={(e) => { if (e.currentTarget.open && issues === null) load(); }}>
      <summary>
        GitHub issues{issues !== null && ` (${issues.length} open${backlog ? `, ${backlog} not started` : ""})`}
      </summary>
      {loading && <p className="muted">Reading issues from GitHub…</p>}
      {issues !== null && issues.length === 0 && <p className="muted">No open issues.</p>}
      {issues !== null && issues.length > 0 && (
        <div className="issue-list"><ul>
          {issues.map((i) => (
            <li key={i.number}>
              <a href={i.url} target="_blank" rel="noopener noreferrer">
                <span className="issue-number">#{i.number}</span> {i.title}
              </a>
              {i.task ? (
                <Link to={`/tasks/${i.task}`} className="issue-state is-started">
                  {i.task}: {STATUS_TEXT[i.task_status as TaskStatus] ?? i.task_status}
                </Link>
              ) : i.started ? (
                <span className="issue-state" title={`Labelled ${label}: the watcher picks it up on its next check`}>
                  waiting for the watcher
                </span>
              ) : (
                <button className="button is-small" disabled={busy !== null} onClick={() => start(i)}
                  title={`Adds the ${label} label and starts a task for it now`}>
                  {busy === i.number ? "Starting…" : "Start work"}
                </button>
              )}
            </li>
          ))}
        </ul></div>
      )}
      {issues !== null && (
        <button className="link-button" disabled={loading} onClick={load}>Refresh</button>
      )}
      {note && <p className="muted">{note}</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
    </details>
  );
}
