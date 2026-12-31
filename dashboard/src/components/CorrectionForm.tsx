import { useState, type FormEvent } from "react";
import { api, type TaskSummary } from "../api";
import { Link } from "../router";

type Filed = {
  issue: { repo: string; number: number; url: string; title: string } | null;
  task: TaskSummary | null;
  note: string;
};

/** "Request a correction": something in the use cases (and so the diagrams) is wrong. The
 *  factory corrects them, asks for approval, then checks the code against them and changes
 *  it where it doesn't follow. */
export function CorrectionForm({ project, useCase, onClose }: {
  project: string;
  useCase: { id: string; title: string } | null;
  onClose: () => void;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [filed, setFiled] = useState<Filed | null>(null);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      setFiled(await api.post<Filed>(`/projects/${project}/requirements/corrections`, {
        text: text.trim(),
        use_case: useCase?.id ?? null,
      }));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (filed) {
    return (
      <div className="correction-form" role="status">
        <p>
          Correction requested
          {filed.issue && <> as <a href={filed.issue.url} target="_blank" rel="noreferrer">{filed.issue.repo}#{filed.issue.number}</a></>}
          {filed.task && <>: task <Link to={`/tasks/${filed.task.id}`}><code>{filed.task.id}</code></Link></>}.
          {" "}You'll be asked to approve the corrected use cases before the code is checked.
        </p>
        {filed.note && <p className="muted">{filed.note}</p>}
        <button type="button" className="button is-quiet" onClick={onClose}>Close</button>
      </div>
    );
  }

  const id = `correction-${useCase?.id ?? "all"}`;
  return (
    <form className="correction-form" onSubmit={submit}>
      <label htmlFor={id} className="field-label">
        {useCase ? <>What's wrong in <code>{useCase.id}</code>, and what should it say?</> : "What's wrong in the use cases or diagrams, and what should they say?"}
      </label>
      <textarea id={id} rows={4} value={text} onChange={(e) => setText(e.target.value)} autoFocus
        placeholder="e.g. The Author publishes a post, not the Reader. Readers can only comment." />
      <div className="correction-actions">
        <button className="button is-primary" disabled={busy || !text.trim()}>{busy ? "Sending…" : "Request correction"}</button>
        <button type="button" className="button is-quiet" onClick={onClose}>Cancel</button>
      </div>
      <p className="analyze-note">
        Files it as an issue and starts a task: the analyst corrects the use cases and diagrams, you approve them,
        then the code is checked against them and changed only where it doesn't follow. Merged and pushed when done.
      </p>
      {error && <p className="form-error" role="alert">{error}</p>}
    </form>
  );
}
