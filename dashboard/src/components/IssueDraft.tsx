// Chat answers to GitHub issues (design §20). An item becomes a backlog issue (no `factory`
// label); "Start work" labels it, and the watcher turns it into a task.
import { useState, type FormEvent } from "react";
import { api, type ChatIssue } from "../api";
import { Link } from "../router";

/** A title from a Markdown line, like the server's split_text. */
export function issueTitle(text: string): string {
  const first = text.trim().split("\n")[0] ?? "";
  const line = first
    .replace(/^#+\s*/, "")
    .replace(/^([-*+]|\d+[.)])\s+/, "")
    .replace(/\*\*|__|`/g, "")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
  if (line.length <= 100) return line;
  return line.slice(0, 99).replace(/\s+\S*$/, "") + "…";
}

export function IssueDraft({ chatId, messageId, text, onDone, onCancel }: {
  chatId: string;
  messageId: number;
  text: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [title, setTitle] = useState(issueTitle(text));
  const [body, setBody] = useState(text.trim());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api.post<ChatIssue>(`/chats/${chatId}/issues`, { message_id: messageId, title, text: body });
      onDone();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="issue-draft" onSubmit={submit} aria-label="New GitHub issue">
      <label>
        <span className="field-label">Issue title</span>
        <input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={256} autoFocus />
      </label>
      <label>
        <span className="field-label">Description</span>
        <textarea value={body} onChange={(e) => setBody(e.target.value)} rows={4} />
      </label>
      <p className="muted">
        It goes to the project's GitHub backlog, with this question and commit for history.
        Nothing starts until you pull it in.
      </p>
      <div className="issue-draft-actions">
        <button className="button is-primary is-small" disabled={busy || !title.trim()}>
          {busy ? "Creating…" : "Create issue"}
        </button>
        <button type="button" className="button is-quiet is-small" onClick={onCancel}>Cancel</button>
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
    </form>
  );
}

export function IssueList({ project, issues, onChanged }: {
  project: string;
  issues: ChatIssue[];
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState<number | null>(null);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");

  const start = async (i: ChatIssue) => {
    setBusy(i.number);
    setError("");
    setNote("");
    try {
      const out = await api.post<{ task: { id: string } | null; note: string }>(
        `/projects/${project}/issues/${i.number}/start`,
      );
      if (!out.task) setNote(out.note);
      onChanged();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="issue-list">
      <ul>
        {issues.map((i) => (
          <li key={i.id}>
            <a href={i.url} target="_blank" rel="noopener noreferrer">
              <span className="issue-number">#{i.number}</span> {i.title}
            </a>
            {i.task ? (
              <Link to={`/tasks/${i.task}`} className="issue-state is-started">in the factory: {i.task}</Link>
            ) : (
              <>
                <span className="issue-state">backlog</span>
                <button className="button is-small" disabled={busy !== null} onClick={() => start(i)}>
                  {busy === i.number ? "Starting…" : "Start work"}
                </button>
              </>
            )}
          </li>
        ))}
      </ul>
      {note && <p className="muted">{note}</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  );
}
