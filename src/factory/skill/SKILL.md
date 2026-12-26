---
name: factory
description: Hand a coding task for the current repository to the local software factory (my_factory), which runs it through triage, requirements, spec, implementation, review and verification and merges the result into the default branch (then installs and pushes). Also reports factory task status and relays answers and approvals. Use when the user types /factory, or asks to send, queue or delegate work "to the factory", or asks how a factory task is doing.
argument-hint: "<what to build or fix> | status [task] | answer <task> <text> | approve <task> | changes <task> <text>"
---

# /factory

The factory is a local CLI. Run it with the Bash tool, from the repository the user is working in:

```
{{factory}}
```

Never run the factory's agents yourself or do the task's work in this session: the factory does
it in its own containers. Your job is to pass messages to it and report back.

## Submit a task: `/factory <description>`

1. Turn the user's words into a complete task description: what to change and why, the
   acceptance criteria you know of, and file or function names they mentioned. Keep their
   wording; don't invent requirements. If the request is too vague to act on, ask first.
2. Run `{{factory}} submit "<description>"` (quote it safely; for long text write it to a
   temporary file and pass `"$(cat <file>)"`). Add `--size small|medium|large` only if the user
   said how big it is.
3. Report what it prints. For a project with a GitHub repo, the work starts as a GitHub issue
   (labelled, so the factory picks it up at once): report the issue link and the task id and
   dashboard link. Otherwise it's a task directly: report its id and dashboard link. Either
   way it runs in the background on the factory server, which `submit` starts if needed.

## Status: `/factory status [task]`

- No task: `{{factory}} list` and summarise the open tasks (id, title, status).
- A task: `{{factory}} status <task>` and summarise: the stage it's at, questions waiting for an
  answer, requirements waiting for approval (with the documentation gaps it lists), or the merge commit link.

## Relay the user's decisions

Only pass on what the user actually said; never answer a question or approve on their behalf.

- Answer pending questions: `{{factory}} answer <task> "<the user's answer>"`
- Approve requirements: `{{factory}} approve <task>`
- Request changes to requirements: `{{factory}} revise <task> "<what should change>"`
- Retry a failed task: `{{factory}} retry <task>` (add `--from <stage>` if the user named one)
- Cancel: `{{factory}} cancel <task>`

With the factory server running, these continue the task there in the background; tell the user to
follow it on the dashboard link from `status`.

If a command fails, show its error message as is and suggest `{{factory}} doctor`.
