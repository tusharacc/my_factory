"""The pipeline engine: runs a task's stages until it finishes, fails or needs the developer.

Deterministic Foreman (ADR-4): routing, retries and fallbacks are code. LLMs are only
invoked as stage agents. Every stage is a checkpoint, so a task can resume after a crash,
an answer, or ``factory retry``.

Short database sessions are used around each state change so other processes (CLI
status/cancel, later the server) are never blocked while an agent runs.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from factory.backends.base import AgentRequest, ErrorKind, Executor
from factory.backends.registry import BackendRegistry, BackendUnavailable
from factory.containers.docker import DockerError
from factory.containers.images import ImageError
from factory.containers.runtime import Runtime, TaskEnv, runtime_for
from factory.core.config import FactoryConfig, Role, TaskSize, load_config
from factory.core.db import Database
from factory.core.ids import slugify
from factory.core.models import (
    Invocation,
    Project,
    Question,
    StageRun,
    StageStatus,
    Task,
    TaskStatus,
    utcnow,
)
from factory.core.paths import FactoryPaths
from factory.core.projects import detect_stack
from factory.core.tasks import APPROVAL_STAGE, emit
from factory.git.delivery import (
    DeliveryError,
    MergeConflict,
    deliver,
    leftover_markers,
    start_merge,
)
from factory.git.repo import (
    GitError,
    Workspace,
    base_ref,
    create_workspace,
    git,
    github_slug,
)
from factory.learning import feedback as lessons_store
from factory.learning import memory as project_memory
from factory.metering import candidates, near_cap, over_cap
from factory.pipeline.agents import AgentDef, AgentDefError, load_agent
from factory.pipeline.artifacts import (
    ARTIFACTS,
    GAP_KINDS,
    AnalystReport,
    Artifact,
    ArtifactError,
    DeliverySummary,
    Gap,
    ReviewReport,
    Spec,
    TriageReport,
    VerifyReport,
    parse_artifact,
    schema_json,
)
from factory.redact import redact
from factory.requirements.docs import DocList, analysis_focus, find_docs
from factory.requirements.generate import YAML_NAME, iterate
from factory.requirements.schema import Requirements, RequirementsError, parse


class StageFailed(Exception):
    pass


class EngineBusy(Exception):
    """Another task for the same project is running."""


class _Wait(Exception):
    """The task paused for the developer."""


def load_routes() -> dict[str, list[str]]:
    text = (files("factory.pipeline") / "routes.yaml").read_text(encoding="utf-8")
    data = YAML(typ="safe").load(text)
    return {str(k): list(v) for k, v in data.items()}


@dataclass
class StageOutcome:
    artifact: Artifact
    backend: str


@dataclass
class Engine:
    db: Database
    paths: FactoryPaths
    backends: BackendRegistry = field(default_factory=BackendRegistry.from_env)
    on_event: Any = None  # optional callable(str) for live progress output
    # None = chosen per project from config (runtime.mode: container | host)
    runtime: Runtime | None = None
    _active: dict[str, Runtime] = field(default_factory=dict, init=False, repr=False)

    # ------------------------------------------------------------------ public

    def run(self, task_id: str) -> TaskStatus:
        """Run a queued task until it is done, failed, cancelled or waiting."""
        with self.db.session() as s:
            task = s.get(Task, task_id)
            if task is None:
                raise StageFailed(f"unknown task {task_id}")
            if task.status != TaskStatus.QUEUED:
                return task.status
            project_id = task.project_id
        with self._project_lock(project_id):
            try:
                self._run_locked(task_id)
            except _Wait:
                pass
            except KeyboardInterrupt:
                self._fail(task_id, "interrupted by the developer")
                raise
            except (
                StageFailed,
                GitError,
                DeliveryError,
                AgentDefError,
                DockerError,
                ImageError,
            ) as exc:
                self._fail(task_id, str(exc))
            finally:
                self._settle_runtime(task_id)
        with self.db.session() as s:
            return TaskStatus(s.get(Task, task_id).status)  # type: ignore[union-attr]

    def _settle_runtime(self, task_id: str) -> None:
        """Stop the container while waiting, remove it when finished, keep it on failure."""
        runtime = self._active.pop(task_id, None)
        if runtime is None:
            return
        with self.db.session() as s:
            status = self._task(s, task_id).status
        try:
            if status in (TaskStatus.NEEDS_INPUT, TaskStatus.AWAITING_APPROVAL):
                runtime.pause(task_id)
            else:
                runtime.release(task_id, keep=status == TaskStatus.FAILED)
        except DockerError as exc:
            self._say(f"  ⚠ container cleanup: {exc}")

    # ------------------------------------------------------------ orchestration

    def _run_locked(self, task_id: str) -> None:
        with self.db.session() as s:
            task = self._task(s, task_id)
            project = task.project
            cfg = load_config(self.paths, Path(project.path))
            task.status = TaskStatus.PREPARING
            emit(s, task, "task.preparing", runtime=cfg.runtime.mode)
            project_id, repo = project.id, Path(project.path)
            stack = detect_stack(repo) or list(project.stack.get("languages", []))
            no_triage = task.size in (TaskSize.ANALYSIS, TaskSize.CORRECTION)
        ws, base = self._workspace(task_id, cfg)
        runtime = self.runtime or runtime_for(cfg, self.paths, on_line=self._say)
        self._active[task_id] = runtime
        task_dir = self.paths.tasks / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        executor = runtime.prepare(
            TaskEnv(
                task_id=task_id,
                project_id=project_id,
                repo=repo,
                stack=stack,
                workspace=ws.path,
                task_dir=task_dir,
                cfg=cfg,
            )
        )
        with self.db.session() as s:
            task = self._task(s, task_id)
            task.status = TaskStatus.RUNNING
            emit(s, task, "task.running", base=base)
        ctx = _Ctx(task_id=task_id, cfg=cfg, ws=ws, base=base, executor=executor, stack=stack)

        triage: TriageReport | None = None
        if not no_triage:
            found = self._stage(ctx, "triage", Role.TRIAGE)
            assert isinstance(found, TriageReport)
            triage = found
        route = self._route(ctx, triage)

        for step in route:
            self._check_cancelled(task_id)
            if step.rstrip("?") == "analyst":
                self._analyst(ctx)
            elif step == "gate:approval":
                self._gate(ctx)
            elif step == "spec":
                self._stage(ctx, "spec", Role.SPEC)
            elif step == "implement":
                self._stage(ctx, "implement", Role.IMPLEMENT)
            elif step == "review_loop":
                self._review_loop(ctx)
            elif step == "verify_loop":
                self._verify_loop(ctx)
            elif step == "conformance":
                self._conformance(ctx)
            elif step == "deliver":
                self._deliver(ctx)
            else:
                raise StageFailed(f"unknown route step {step!r}")

    def _route(self, ctx: _Ctx, triage: TriageReport | None) -> list[str]:
        routes = load_routes()
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            if task.size:
                size = TaskSize(task.size)
            else:
                assert triage is not None
                # only `factory analyze` creates analysis tasks
                size = TaskSize.MEDIUM if triage.size == TaskSize.ANALYSIS else triage.size
            task.size = size.value
            if not task.route:
                route = routes[size.value]
                if triage is not None and not triage.behaviour_change:
                    route = [r for r in route if not r.endswith("?")]
                task.route = route
                emit(s, task, "task.routed", size=size.value, route=route)
            return list(task.route)

    # ------------------------------------------------------ living requirements

    def _req_rel(self, ctx: _Ctx) -> str:
        return ctx.cfg.requirements.path.strip("/")

    def _base_requirements(self, ctx: _Ctx) -> Requirements | None:
        raw = ctx.ws.read_at(ctx.base, f"{self._req_rel(ctx)}/{YAML_NAME}")
        if raw is None:
            return None
        try:
            return parse(raw)
        except RequirementsError as exc:
            self._say(f"  ⚠ existing {YAML_NAME} is invalid ({exc}); treating it as new")
            return None

    def _analyst(self, ctx: _Ctx) -> None:
        """Update use-cases.yaml (agent), then validate and regenerate everything (code)."""
        rel = self._req_rel(ctx)
        base = self._base_requirements(ctx)

        def finish(artifact: Artifact) -> str | None:
            assert isinstance(artifact, AnalystReport)
            outside = [f for f in ctx.ws.changed_files() if not f.startswith(rel + "/")]
            if outside:
                ctx.ws.revert_paths(outside)
                self._say(f"  ⚠ analyst may only edit {rel}/; reverted {outside}")
            if not (ctx.ws.path / rel / YAML_NAME).exists():
                return f"you did not write {rel}/{YAML_NAME}"
            try:
                result = iterate(
                    ctx.ws.path / rel,
                    base=base,
                    task_id=ctx.task_id,
                    rationale=artifact.rationale or artifact.summary,
                )
            except RequirementsError as exc:
                return f"{rel}/{YAML_NAME} is invalid: {exc}"
            artifact.version = result.version
            artifact.affected = result.diff.affected
            artifact.diff_summary = result.diff.summary()
            self._say(f"  requirements v{result.version}: {artifact.diff_summary}")
            return None

        with self.db.session() as s:
            feedback = [
                q.answer
                for q in self._task(s, ctx.task_id).questions
                if q.stage == APPROVAL_STAGE and q.answer
            ]
        self._stage(ctx, "analyst", Role.ANALYST, extra={"feedback": feedback}, post=finish)

    def _gate(self, ctx: _Ctx) -> None:
        """Pause medium/large/analysis/correction tasks until the developer approves."""
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            size = TaskSize(task.size) if task.size else None
            runs = [
                r
                for r in task.stage_runs
                if r.stage == APPROVAL_STAGE and r.status != StageStatus.SUPERSEDED
            ]
            if runs and runs[-1].status in (StageStatus.SUCCEEDED, StageStatus.SKIPPED):
                return
        always = (TaskSize.ANALYSIS, TaskSize.CORRECTION)
        if size not in always and size not in ctx.cfg.pipeline.approval_gate:
            self._skip(ctx, APPROVAL_STAGE, f"not required for {size} tasks")
            return
        report = self._latest_of(ctx.task_id, "analyst", AnalystReport)
        if report is not None and not report.affected:
            self._skip(ctx, APPROVAL_STAGE, "requirements unchanged")
            return
        rel = self._req_rel(ctx)
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            if not runs:
                task.stage_runs.append(
                    StageRun(
                        stage=APPROVAL_STAGE,
                        status=StageStatus.WAITING,
                        head_before=ctx.ws.head(),
                    )
                )
            task.status = TaskStatus.AWAITING_APPROVAL
            task.current_stage = APPROVAL_STAGE
            emit(
                s,
                task,
                "task.awaiting_approval",
                affected=report.affected if report else [],
                version=report.version if report else None,
                summary=report.diff_summary if report else "",
                gaps=len(report.gaps) if report else 0,
                path=str(ctx.ws.path / rel),
            )
        summary = report.diff_summary if report else ""
        self._say(f"⏸ requirements need your approval ({summary})\n   review: {ctx.ws.path / rel}")
        raise _Wait()

    def _review_loop(self, ctx: _Ctx) -> None:
        rounds = ctx.cfg.pipeline.fix_rounds
        for r in range(1, rounds + 2):
            review = self._stage(ctx, f"review-{r}", Role.REVIEW)
            assert isinstance(review, ReviewReport)
            blocking = review.blocking()
            if not blocking or r > rounds:
                return
            self._stage(
                ctx,
                f"fix-{r}",
                Role.IMPLEMENT,
                agent_role="implement",
                extra={"fix_findings": blocking, "round": r},
            )

    def _verify_loop(self, ctx: _Ctx, tag: str = "") -> None:
        """Verify, fixing failures. ``tag`` (e.g. ``m1-``) names a re-run after a merge."""
        rounds = ctx.cfg.pipeline.fix_rounds
        for r in range(1, rounds + 2):
            verify = self._stage(ctx, f"verify-{tag}{r}", Role.VERIFY)
            assert isinstance(verify, VerifyReport)
            failures = verify.failures()
            if verify.verdict == "pass" and not failures:
                return
            if r > rounds:
                raise StageFailed(
                    f"verification still failing after {rounds} fix rounds: "
                    + "; ".join(f"{f.criterion_id}: {f.evidence}" for f in failures)
                )
            self._stage(
                ctx,
                f"verify-fix-{tag}{r}",
                Role.IMPLEMENT,
                agent_role="implement",
                extra={"verify_failures": failures, "round": r},
            )

    def _conformance(self, ctx: _Ctx) -> None:
        """A correction: check the code against the corrected use cases; change it only when
        it doesn't follow them (then review and verify as usual)."""
        report = self._latest_of(ctx.task_id, "analyst", AnalystReport)
        if report is None or not report.affected:
            self._skip(ctx, "conformance", "the use cases didn't change: nothing to check")
            return
        check = self._stage(
            ctx, "conformance", Role.VERIFY, agent_role="verify", extra={"conformance": True}
        )
        assert isinstance(check, VerifyReport)
        failures = check.failures()
        if not failures:
            self._skip(ctx, "implement", "the code already follows the corrected use cases")
            return
        self._say(f"  the code doesn't follow the corrected use cases: {len(failures)} to fix")
        self._stage(
            ctx,
            "implement",
            Role.IMPLEMENT,
            extra={"verify_failures": failures, "conformance": True},
        )
        self._review_loop(ctx)
        self._verify_loop(ctx)

    # ------------------------------------------------------------------ stages

    def _stage(
        self,
        ctx: _Ctx,
        stage: str,
        role: Role,
        *,
        agent_role: str | None = None,
        extra: dict[str, Any] | None = None,
        post: Callable[[Artifact], str | None] | None = None,
        prepare: Callable[[], None] | None = None,
    ) -> Artifact:
        """Run (or resume past) one stage and return its artifact.

        ``post`` runs after a valid artifact, before the commit; returning an error message
        rejects the attempt like an invalid artifact (corrective retry, then fallback).
        ``prepare`` runs before every attempt, after ``head_before`` is taken (a failed
        attempt resets the workspace, so it must set things up again).
        """
        done = self._done_artifact(ctx.task_id, stage)
        if done is not None:
            return done
        agent = load_agent(agent_role or role.value, ctx.project_dir(self), self.paths.home)
        model_cls = ARTIFACTS[agent.meta.output]
        last_error = "no backend available"
        for choice in candidates(ctx.cfg, role):
            with self.db.session() as s:
                if over_cap(s, ctx.cfg, choice.backend):
                    emit(
                        s,
                        self._task(s, ctx.task_id),
                        "meter.cap_reached",
                        backend=choice.backend,
                        stage=stage,
                    )
                    last_error = f"{choice.backend} reached its daily cap"
                    continue
                if near_cap(s, ctx.cfg, choice.backend):
                    emit(s, self._task(s, ctx.task_id), "meter.near_cap", backend=choice.backend)
            try:
                backend = self.backends.get(choice.backend)
            except BackendUnavailable as exc:
                last_error = str(exc)
                continue
            correction: str | None = None
            for _attempt in range(2):
                outcome = self._attempt(
                    ctx,
                    stage,
                    role,
                    agent,
                    model_cls,
                    backend.name,
                    choice.fallback,
                    correction,
                    extra or {},
                    post,
                    prepare,
                )
                if isinstance(outcome, Artifact):
                    return outcome
                kind, message = outcome
                last_error = f"{backend.name}: {message}"
                if kind in (
                    ErrorKind.AUTH,
                    ErrorKind.CONFIG,
                    ErrorKind.RATE_LIMIT,
                    ErrorKind.NOT_INSTALLED,
                ):
                    break  # go straight to the fallback backend
                correction = message if kind == _ARTIFACT_ERROR else None
        raise StageFailed(f"stage {stage} failed: {last_error}")

    def _attempt(
        self,
        ctx: _Ctx,
        stage: str,
        role: Role,
        agent: AgentDef,
        model_cls: type[Artifact],
        backend_name: str,
        is_fallback: bool,
        correction: str | None,
        extra: dict[str, Any],
        post: Callable[[Artifact], str | None] | None = None,
        prepare: Callable[[], None] | None = None,
    ) -> Artifact | tuple[ErrorKind | str, str]:
        backend = self.backends.get(backend_name)
        model = _model_name(ctx.cfg, backend_name)
        head_before = ctx.ws.head()
        if prepare is not None:
            prepare()
        in_dir, out_dir, log_dir = self._dirs(ctx.task_id, stage)
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            n = sum(1 for r in task.stage_runs if r.stage == stage) + 1
            run = StageRun(
                stage=stage, attempt=n, backend=backend_name, model=model, head_before=head_before
            )
            task.stage_runs.append(run)
            task.current_stage = stage
            s.flush()
            run_id = run.id
            emit(
                s,
                task,
                "stage.started",
                stage=stage,
                backend=backend_name,
                attempt=n,
                fallback=is_fallback,
            )
            context = self._context(task, ctx, extra, role=agent.meta.role)
        self._say(
            f"▶ {stage} ({backend_name}{', fallback' if is_fallback else ''}"
            f"{', attempt ' + str(n) if n > 1 else ''})"
        )
        agent_out = ctx.executor.agent_path(out_dir)
        attached = self._attachments(ctx.task_id)
        prompt = (
            agent.render(**context)
            + _attachment_note([ctx.executor.agent_path(f) for f in attached])
            + _output_rules(model_cls, agent_out, correction)
        )
        (in_dir / f"prompt-{n}.md").write_text(prompt, encoding="utf-8")
        (in_dir / "schema.json").write_text(schema_json(model_cls), encoding="utf-8")
        req = AgentRequest(
            role=agent.meta.role,
            stage=stage,
            prompt=prompt,
            workspace=ctx.executor.agent_path(ctx.ws.path),
            out_dir=agent_out,
            host_workspace=ctx.ws.path,
            host_out_dir=out_dir,
            sandboxed=ctx.executor.sandboxed,
            env=_backend_env(ctx.cfg, backend_name, ctx.executor.sandboxed),
            writes_code=agent.meta.writes_code,
            model=model,
            timeout_s=agent.meta.timeout_minutes * 60,
            images=[ctx.executor.agent_path(f) for f in attached if f.suffix.lower() in IMAGES],
            allowed_commands=[
                c
                for c in (ctx.cfg.commands.test, ctx.cfg.commands.lint, ctx.cfg.commands.setup)
                if c
            ],
        )
        resp = backend.invoke(req, ctx.executor)
        raw = resp.raw
        log = log_dir / f"{stage}-{n}.log"
        log.write_text(
            redact(
                f"$ {' '.join(backend.command(req))}\n# exit={raw.exit_code} "
                f"seconds={raw.seconds:.1f} timed_out={raw.timed_out}\n"
                f"## stdout\n{raw.stdout}\n## stderr\n{raw.stderr}\n"
            ),
            encoding="utf-8",
        )
        os.chmod(log, 0o600)
        with self.db.session() as s:
            inv_run = s.get(StageRun, run_id)
            assert inv_run is not None
            inv_run.invocations.append(
                Invocation(
                    backend=backend_name,
                    model=model,
                    exit_code=raw.exit_code,
                    seconds=raw.seconds,
                    fallback=is_fallback,
                )
            )
        if resp.error is not ErrorKind.NONE:
            detail = error_detail(raw.stderr or raw.stdout)
            self._finish_run(run_id, StageStatus.FAILED, error=f"{resp.error}: {detail[:300]}")
            if agent.meta.writes_code:
                ctx.ws.reset_to(head_before)
            return resp.error, f"{resp.error.value} ({detail[:200]})"
        try:
            artifact = parse_artifact(model_cls, resp.final_message)
        except ArtifactError as exc:
            self._finish_run(run_id, StageStatus.FAILED, error=f"invalid artifact: {exc}")
            if agent.meta.writes_code:
                ctx.ws.reset_to(head_before)
            return _ARTIFACT_ERROR, str(exc)
        if not agent.meta.writes_code and ctx.ws.is_dirty():
            changed = ctx.ws.changed_files()
            ctx.ws.revert_changes()
            with self.db.session() as s:
                emit(
                    s,
                    self._task(s, ctx.task_id),
                    "stage.readonly_violation",
                    stage=stage,
                    files=changed,
                )
            self._say(f"  ⚠ {stage} modified files in a read-only stage; reverted {changed}")
        artifact = _normalize(stage, artifact)
        artifact_path = out_dir / f"{stage}.json"
        artifact_path.write_text(artifact.model_dump_json(indent=2), encoding="utf-8")
        if artifact.questions:
            self._finish_run(run_id, StageStatus.WAITING, artifact=artifact_path)
            if agent.meta.writes_code:
                ctx.ws.reset_to(head_before)
            self._ask(ctx, stage, artifact.questions)
        if post is not None:
            problem = post(artifact)
            if problem:
                self._finish_run(run_id, StageStatus.FAILED, error=f"rejected: {problem[:300]}")
                if agent.meta.writes_code:
                    ctx.ws.reset_to(head_before)
                self._say(f"  ⚠ {stage} output rejected: {problem[:200]}")
                return _ARTIFACT_ERROR, problem
            # the hook may have filled engine-owned fields
            artifact_path.write_text(artifact.model_dump_json(indent=2), encoding="utf-8")
        if agent.meta.writes_code:
            summary = getattr(artifact, "summary", "") or stage
            ctx.ws.commit_all(
                f"factory({stage}): {summary.splitlines()[0][:60]}\n\n"
                f"Factory-Task: {ctx.task_id}\nFactory-Backend: {backend_name}"
            )
        self._finish_run(run_id, StageStatus.SUCCEEDED, artifact=artifact_path)
        self._say(f"  ✓ {stage}")
        return artifact

    def _skip(self, ctx: _Ctx, stage: str, reason: str) -> None:
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            if any(r.stage == stage and r.status == StageStatus.SKIPPED for r in task.stage_runs):
                return
            task.stage_runs.append(
                StageRun(stage=stage, status=StageStatus.SKIPPED, error=reason, ended_at=utcnow())
            )
            emit(s, task, "stage.skipped", stage=stage, reason=reason)
        self._say(f"↷ {stage} skipped ({reason})")

    def _ask(self, ctx: _Ctx, stage: str, questions: list[str]) -> None:
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            for q in questions:
                task.questions.append(Question(stage=stage, text=q))
            task.status = TaskStatus.NEEDS_INPUT
            emit(s, task, "task.needs_input", stage=stage, questions=questions)
        self._say(f"? {stage} needs input:\n" + "\n".join(f"   - {q}" for q in questions))
        raise _Wait()

    # ----------------------------------------------------------------- deliver

    def _deliver(self, ctx: _Ctx) -> None:
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            if task.status == TaskStatus.DONE:
                return
            task.status = TaskStatus.DELIVERING
            emit(s, task, "task.delivering")
            project = task.project
            history = _history(task)
            branch = task.branch or ctx.ws.current_branch()
            default = project.default_branch or "main"
            remote = project.remote
            project_path = Path(project.path)
            title_fallback = task.title
        try:
            summary = self._stage(
                ctx,
                "deliver-summary",
                Role.FOREMAN,
                agent_role="foreman",
                extra={"history": history},
            )
            assert isinstance(summary, DeliverySummary)
            title, body = summary.commit_title, summary.commit_body
            notes = summary.memory_notes
        except (StageFailed, _Wait):
            title, body = title_fallback, "\n".join(f"- {h}" for h in history)
            notes = []
        report = self._factory_report(ctx)
        closes = ""
        with self.db.session() as s:
            link = self._task(s, ctx.task_id).github_link
            if link is not None and link.repo == github_slug(remote):
                closes = f"\nCloses #{link.issue_number}"  # GitHub closes it on the push
        message = f"{title}\n\n{body}\n\nFactory task {ctx.task_id} ({branch}).{closes}\n"
        # kept for every delivery: the full description, with the factory's report
        (self.paths.tasks / ctx.task_id / DELIVERY_FILE).write_text(
            f"# {title}\n\n{body}\n\n{report}\n", encoding="utf-8"
        )
        for attempt in range(1, MERGE_ROUNDS + 2):
            base = base_ref(ctx.ws, default)
            # kept after the workspace is gone: the dashboard shows the task's changes from it
            (self.paths.tasks / ctx.task_id / CHANGES_FILE).write_text(
                ctx.ws.diff(base), encoding="utf-8"
            )
            try:
                result = deliver(
                    ctx.ws,
                    branch=branch,
                    default_branch=default,
                    branch_prefix=ctx.cfg.branch_prefix,
                    project_path=project_path,
                    github_repo=github_slug(remote),
                    message=message,
                    install=ctx.cfg.commands.install,
                    install_timeout=ctx.cfg.pipeline.install_timeout_s,
                    install_log=self.paths.tasks / ctx.task_id / INSTALL_LOG,
                    base=base,
                )
                break
            except MergeConflict as exc:
                if attempt > MERGE_ROUNDS:
                    raise DeliveryError(
                        f"{exc} It still conflicts after {MERGE_ROUNDS} merge rounds (the "
                        f"default branch keeps moving): retry the task when it settles."
                    ) from exc
                self._resolve(ctx, exc, default)
                with self.db.session() as s:
                    task = self._task(s, ctx.task_id)
                    task.status = TaskStatus.DELIVERING
                    emit(s, task, "task.delivering")
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            task.delivery_url = result.url or None
            task.status = TaskStatus.DONE
            task.current_stage = None
            if result.kind == "none":
                # nothing to merge: the findings are the result (the issue gets them too)
                emit(s, task, "task.done", url=None, kind="none", title=title, summary=body)
            else:
                emit(
                    s,
                    task,
                    "task.done",
                    url=result.url,
                    kind=result.kind,
                    commit=result.commit,
                    branch=default,
                    install=ctx.cfg.commands.install if result.installed else None,
                    notes=result.notes,
                )
        if result.kind == "none":
            self._say("✔ done: no code changes were needed")
        else:
            self._say(f"✔ delivered: {result.url}")
            for note in result.notes:
                self._say(f"  • {note}")
        # nothing waits for a review any more: the workspace has served its purpose
        shutil.rmtree(self.paths.workspaces / ctx.task_id, ignore_errors=True)
        self._learn(ctx, title_fallback, notes)

    def _resolve(self, ctx: _Ctx, conflict: MergeConflict, default: str) -> None:
        """Merge the moved default branch into the task branch and let an agent resolve it.

        The merge is a new commit on the task branch (never a rebase), then verification runs
        again on the merged code before the next delivery attempt."""
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            n = 1 + sum(
                1
                for r in task.stage_runs
                if r.stage.startswith("resolve-") and r.status == StageStatus.SUCCEEDED
            )
            task.status = TaskStatus.RUNNING
            emit(s, task, "delivery.conflict", files=conflict.files, round=n, branch=default)
            # re-verify whatever was verified before (a correction may have skipped it)
            verify = "verify_loop" in (task.route or []) or any(
                r.stage.startswith("verify-") and r.status == StageStatus.SUCCEEDED
                for r in task.stage_runs
            )
        self._say(f"⚠ {default} moved and conflicts ({', '.join(conflict.files)}): resolving")
        incoming = git(
            "log",
            "--oneline",
            "--no-merges",
            "-n",
            "20",
            f"HEAD..{conflict.target}",
            cwd=ctx.ws.path,
            check=False,
        )
        state: dict[str, Any] = {"files": []}

        def prepare() -> None:
            state["files"] = start_merge(ctx.ws, conflict.target)
            state["paths"] = [ln[3:] for ln in state["files"]]

        def check(_artifact: Artifact) -> str | None:
            left = leftover_markers(ctx.ws, state.get("paths", []))
            if left:
                return f"conflict markers are still in {', '.join(left)}"
            return None

        prepare()  # for the prompt; every attempt redoes it after taking head_before
        ctx.ws.reset_to(ctx.ws.head())
        self._stage(
            ctx,
            f"resolve-{n}",
            Role.IMPLEMENT,
            agent_role="implement",
            extra={
                "conflict": {
                    "branch": default,
                    "files": state["files"],
                    "incoming": incoming.splitlines(),
                }
            },
            post=check,
            prepare=prepare,
        )
        if git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=ctx.ws.path, check=False):
            # the agent changed nothing beyond the clean part of the merge: conclude it
            git("commit", "--quiet", "--no-verify", "--no-edit", cwd=ctx.ws.path)
        if verify:
            self._verify_loop(ctx, tag=f"m{n}-")

    def _learn(self, ctx: _Ctx, title: str, notes: list[str]) -> None:
        """Record lessons and memory notes from a delivered task (design §13).

        Learning is best effort: a full disk or a broken file never fails a delivered task.
        """
        cfg = ctx.cfg.learning
        if not cfg.enabled:
            return
        try:
            with self.db.session() as s:
                task = self._task(s, ctx.task_id)
                project_id = task.project_id
                found = lessons_store.extract(task, ctx.stack)
            added = lessons_store.append(self.paths.feedback, found)
            remembered = project_memory.update(
                self.paths.memory,
                project_id,
                task_id=ctx.task_id,
                title=title,
                notes=notes,
                max_chars=cfg.memory_max_chars,
            )
            with self.db.session() as s:
                emit(
                    s,
                    self._task(s, ctx.task_id),
                    "task.learned",
                    lessons=added,
                    memory_notes=len(notes) if remembered else 0,
                )
            if added or remembered:
                self._say(
                    f"  learned: {added} lesson(s)"
                    + (f", {len(notes)} memory note(s)" if remembered else "")
                )
        except (OSError, ValueError) as exc:
            self._say(f"  ⚠ learning skipped: {exc}")

    def _factory_report(self, ctx: _Ctx) -> str:
        with self.db.session() as s:
            task = self._task(s, ctx.task_id)
            rows = [
                f"| {r.stage} | {r.backend or '-'} | {r.status} |"
                for r in task.stage_runs
                if r.status in (StageStatus.SUCCEEDED, StageStatus.SKIPPED)
            ]
            lines = [
                "---",
                f"🏭 **Factory report** — task `{task.id}` (size: {task.size})",
                "",
                "| Stage | Backend | Status |",
                "|---|---|---|",
                *rows,
            ]
        req = self._latest_of(ctx.task_id, "analyst", AnalystReport)
        if req and req.affected:
            rel = self._req_rel(ctx)
            links = ", ".join(f"[{uc}]({rel}/use-cases/{uc}.md)" for uc in req.affected)
            lines += [
                "",
                f"**Requirements v{req.version}** (`{rel}/`): {req.diff_summary}",
                "",
                f"Affected use cases: {links}",
            ]
        if req and req.gaps:
            lines += ["", f"**Documentation gaps** ({len(req.gaps)})", *gap_lines(req.gaps)]
        review = self._latest_of(ctx.task_id, "review-", ReviewReport)
        if review and review.findings:
            lines += ["", "**Open review findings**"]
            lines += [
                f"- [{f.severity}] {f.file or ''}{':' + str(f.line) if f.line else ''} {f.issue}"
                for f in review.findings
            ]
        verify = self._latest_of(ctx.task_id, "verify-", VerifyReport)
        if verify and verify.results:
            lines += ["", "| Criterion | Result | Evidence |", "|---|---|---|"]
            lines += [
                f"| {r.criterion_id} | {r.status} | {r.evidence[:120]} |" for r in verify.results
            ]
        return "\n".join(lines)

    # ----------------------------------------------------------------- helpers

    def _workspace(self, task_id: str, cfg: FactoryConfig) -> tuple[Workspace, str]:
        with self.db.session() as s:
            task = self._task(s, task_id)
            project: Project = task.project
            branch = task.branch or f"{cfg.branch_prefix}{task.id}-{slugify(task.title, 30)}"
            task.branch = branch
            args = (
                Path(project.path),
                self.paths.workspaces / task.id,
                branch,
                project.default_branch or "main",
                project.remote if github_slug(project.remote) else None,
            )
        ws, base = create_workspace(*args)
        return ws, base

    def _context(
        self, task: Task, ctx: _Ctx, extra: dict[str, Any], *, role: str = ""
    ) -> dict[str, Any]:
        answers = [{"q": q.text, "a": q.answer} for q in task.questions if q.answer]
        spec = self._latest_of(task.id, "spec", Spec)
        learning = ctx.cfg.learning
        base: dict[str, Any] = {
            "task": {"id": task.id, "title": task.title, "body": task.body, "size": task.size},
            "project": {"name": task.project.name, "path": task.project.path},
            "commands": ctx.cfg.commands.model_dump(),
            "answers": answers,
            "triage": self._latest_of(task.id, "triage", TriageReport),
            "spec": spec,
            "base": ctx.base,
            "diff": ctx.ws.diff(ctx.base),
            "diff_stat": ctx.ws.diff_stat(ctx.base),
            "memory": (
                project_memory.read(self.paths.memory, task.project_id) if learning.enabled else ""
            ),
            "lessons": (
                lessons_store.relevant(
                    self.paths.feedback,
                    project=task.project_id,
                    stack=ctx.stack,
                    role=role,
                    text=f"{task.title}\n{task.body}",
                    limit=learning.lessons,
                )
                if learning.enabled
                else []
            ),
            "fix_findings": [],
            "verify_failures": [],
            "conflict": None,
            "conformance": False,
            "round": 0,
            "history": [],
            "feedback": [],
            "requirements": self._requirements_context(task, ctx),
        }
        base.update(extra)
        return base

    def _requirements_context(self, task: Task, ctx: _Ctx) -> dict[str, Any]:
        rel = self._req_rel(ctx)
        current = ctx.ws.path / rel / YAML_NAME
        report = self._latest_of(task.id, "analyst", AnalystReport)
        affected: list[dict[str, Any]] = []
        if report and report.affected and current.exists():
            try:
                req = parse(current.read_text(encoding="utf-8"))
            except RequirementsError:
                req = None
            if req is not None:
                affected = [
                    {
                        "id": u.id,
                        "title": u.title,
                        "status": u.status,
                        "acceptance_criteria": [c.model_dump() for c in u.acceptance_criteria],
                    }
                    for u in req.use_cases
                    if u.id in report.affected
                ]
        reverse = task.size == TaskSize.ANALYSIS
        docs = find_docs(ctx.ws.path, rel) if reverse else DocList()
        return {
            "path": rel,
            "file": f"{rel}/{YAML_NAME}",
            "mode": "reverse" if reverse else "update",
            "focus": analysis_focus(task.body) if reverse else None,
            "docs": docs.files,
            "more_docs": docs.more,
            "exists": current.exists(),
            "affected": affected,
            "version": report.version if report else 0,
            "summary": report.diff_summary if report else "",
        }

    def _latest_of[A: Artifact](self, task_id: str, prefix: str, model: type[A]) -> A | None:
        with self.db.session() as s:
            task = self._task(s, task_id)
            runs = [
                r
                for r in task.stage_runs
                if r.status == StageStatus.SUCCEEDED
                and (
                    r.stage == prefix
                    or (
                        prefix.endswith("-")
                        and r.stage.startswith(prefix)
                        and not r.stage.startswith("verify-fix")
                    )
                )
                and r.artifact_path
            ]
            path = runs[-1].artifact_path if runs else None
        if not path or not Path(path).exists():
            return None
        return model.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def _done_artifact(self, task_id: str, stage: str) -> Artifact | None:
        with self.db.session() as s:
            task = self._task(s, task_id)
            runs = [
                r for r in task.stage_runs if r.stage == stage and r.status == StageStatus.SUCCEEDED
            ]
            path = runs[-1].artifact_path if runs else None
        if not path:
            return None
        model = _model_for_stage(stage)
        return model.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def _finish_run(
        self,
        run_id: int,
        status: StageStatus,
        *,
        error: str | None = None,
        artifact: Path | None = None,
    ) -> None:
        with self.db.session() as s:
            run = s.get(StageRun, run_id)
            assert run is not None
            run.status, run.error, run.ended_at = status, error, utcnow()
            run.artifact_path = str(artifact) if artifact else run.artifact_path
            emit(s, run.task, f"stage.{status.value}", stage=run.stage, error=error)

    def _attachments(self, task_id: str) -> list[Path]:
        """Files attached to the task (GitHub issue images, …): ``tasks/<id>/in/attachments``."""
        folder = self.paths.tasks / task_id / "in" / ATTACHMENTS
        return sorted(f for f in folder.iterdir() if f.is_file()) if folder.is_dir() else []

    def _dirs(self, task_id: str, stage: str) -> tuple[Path, Path, Path]:
        root = self.paths.tasks / task_id
        dirs = (root / "in" / stage, root / "out" / stage, root / "logs")
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        return dirs

    def _check_cancelled(self, task_id: str) -> None:
        with self.db.session() as s:
            if self._task(s, task_id).status == TaskStatus.CANCELLED:
                self._say("✖ cancelled")
                raise _Wait()

    def _fail(self, task_id: str, error: str) -> None:
        with self.db.session() as s:
            task = self._task(s, task_id)
            for r in task.stage_runs:
                if r.status == StageStatus.RUNNING:
                    r.status, r.error, r.ended_at = StageStatus.FAILED, error, utcnow()
            if task.status != TaskStatus.CANCELLED:
                task.status = TaskStatus.FAILED
            emit(s, task, "task.failed", error=error)
        self._say(f"✖ failed: {error}")

    def _say(self, msg: str) -> None:
        if self.on_event:
            self.on_event(msg)

    @staticmethod
    def _task(s: Any, task_id: str) -> Task:
        task = s.get(Task, task_id)
        if task is None:
            raise StageFailed(f"unknown task {task_id}")
        return task  # type: ignore[no-any-return]

    @contextmanager
    def _project_lock(self, project_id: str) -> Iterator[None]:
        lock_dir = self.paths.home / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_dir / f"{project_id}.lock", "w") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EngineBusy(
                    f"another task for project {project_id} is running; this one stays queued"
                ) from None
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


_ARTIFACT_ERROR = "artifact"


def _model_name(cfg: FactoryConfig, backend_name: str) -> str | None:
    for key, bc in cfg.backends.items():
        if key.value == backend_name:
            return bc.model
    return None


def _backend_env(cfg: FactoryConfig, backend_name: str, sandboxed: bool) -> dict[str, str]:
    """Inside a container the local backend reaches the host's Ollama at ``ollama_url``."""
    for key, bc in cfg.backends.items():
        if key.value == backend_name and bc.ollama_url and sandboxed:
            return {"OLLAMA_HOST": bc.ollama_url}
    return {}


def _normalize(stage: str, artifact: Artifact) -> Artifact:
    """Stage-specific rules applied before an artifact is accepted."""
    if isinstance(artifact, TriageReport) and not artifact.clear and not artifact.questions:
        artifact.questions = [f"The task is unclear: {artifact.summary} Please clarify."]
    if stage == "deliver-summary":
        artifact.questions = []  # the merge message never blocks delivery
    return artifact


@dataclass
class _Ctx:
    task_id: str
    cfg: FactoryConfig
    ws: Workspace
    base: str
    executor: Executor
    stack: list[str] = field(default_factory=list)

    def project_dir(self, engine: Engine) -> Path:
        with engine.db.session() as s:
            task = s.get(Task, self.task_id)
            assert task is not None
            return Path(task.project.path)


DELIVERY_FILE = "delivery.md"  # in ~/.factory/tasks/<id>/
MERGE_ROUNDS = 2  # times a conflict with a moving default branch is resolved per delivery
CHANGES_FILE = "changes.diff"  # the task's diff against its base, saved before the merge
INSTALL_LOG = "install.log"  # the project's install command after the merge (§22)

GAP_TITLE = {
    "contradiction": "Docs contradict the code",
    "outdated": "Docs describe what the code no longer does",
    "incomplete": "Needs your input",
    "undocumented": "Not in any document (now in the use cases)",
}


def gap_lines(gaps: list[Gap]) -> list[str]:
    """Markdown bullets, grouped by kind, most urgent first."""
    lines: list[str] = []
    for kind in GAP_KINDS:
        group = [g for g in gaps if g.kind == kind]
        if not group:
            continue
        lines.append(f"- {GAP_TITLE[kind]}:")
        for g in group:
            ref = f" ({g.uc_ref})" if g.uc_ref else ""
            fix = f" Suggestion: {g.suggestion}" if g.suggestion else ""
            lines.append(f"  - `{g.where}`{ref}: {g.detail}{fix}")
    return lines


_MESSAGE_RE = re.compile(r'^"?(?:message|error|detail)"?\s*:\s*"?(.*?)"?,?$', re.I)


def error_detail(output: str) -> str:
    """The most telling line of a failed CLI run: the last one with words in it.

    CLIs often end with a JSON error object, whose last line is just ``}``.
    """
    lines = [ln.strip() for ln in reversed(output.strip().splitlines())]
    for line in lines:
        m = _MESSAGE_RE.match(line)
        if m and m.group(1):
            return m.group(1)
    return next((ln for ln in lines if re.search(r"[A-Za-z]{3}", ln)), "")


def _model_for_stage(stage: str) -> type[Artifact]:
    head = stage.split("-")[0]
    if stage.startswith("deliver-summary"):
        return DeliverySummary
    if stage.startswith("verify-fix") or head == "fix" or head == "implement":
        return ARTIFACTS["implement_report"]
    by_head: dict[str, type[Artifact]] = {
        "triage": TriageReport,
        "analyst": AnalystReport,
        "spec": Spec,
        "review": ReviewReport,
        "verify": VerifyReport,
        "conformance": VerifyReport,
    }
    return by_head.get(head, ARTIFACTS["implement_report"])


def _history(task: Task) -> list[str]:
    out = []
    for r in task.stage_runs:
        if r.status == StageStatus.SUCCEEDED and r.artifact_path and Path(r.artifact_path).exists():
            data = json.loads(Path(r.artifact_path).read_text(encoding="utf-8"))
            summary = data.get("summary") or data.get("approach") or data.get("verdict") or ""
            out.append(
                f"{r.stage} ({r.backend}): {str(summary).splitlines()[0][:200]}"
                if summary
                else f"{r.stage} ({r.backend})"
            )
    return out


ATTACHMENTS = "attachments"
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _attachment_note(files: list[Path]) -> str:
    if not files:
        return ""
    lines = "\n".join(f"- `{f}`" for f in files)
    return (
        "\n\n## Attachments\nThe developer attached these files (screenshots, mock-ups, logs). "
        f"Open and use them:\n{lines}\n"
    )


def _output_rules(model: type[Artifact], out_dir: Path, correction: str | None) -> str:
    text = (
        "\n\n## Output format (mandatory)\n"
        "When you are finished, your final message must be ONLY a JSON object that matches "
        "this JSON Schema (a ```json fence is fine; no other prose):\n\n"
        f"```json\n{schema_json(model)}\n```\n\n"
        "If something only the developer can decide blocks you, put precise questions in "
        "`questions` and fill the other required fields with your best current values.\n"
        f"Scratch files (not part of the repository) may go in `{out_dir}`.\n"
    )
    if correction:
        text += (
            "\n## Correction\nYour previous answer was rejected: "
            f"{correction}\nRespond again with a valid JSON object.\n"
        )
    return text
