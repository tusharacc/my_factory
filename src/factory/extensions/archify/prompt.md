Create an interactive architecture diagram of the **{{ project }}** repository with Archify.

- The repository is at `{{ repo }}` (read-only), at commit `{{ commit }}`.
  Its `origin` is `{{ origin }}`: use exactly that as `meta.repository.url`.
- Archify is installed at `{{ skill }}`. Read `{{ skill }}/SKILL.md` first and follow it, then
  `{{ skill }}/references/repository-authoring.md` for a code-backed diagram. Use
  `node {{ skill }}/bin/archify.mjs` wherever the skill says `node bin/archify.mjs`.
- Your working directory is `{{ out }}`. Write everything there; nothing else is writable.

What to produce:
1. A native **architecture** diagram of the whole repository: its main components, how a
   request or task flows through them, the external systems it talks to, and the boundaries
   between them. Trace every component and relationship to source files (repository evidence).
2. Write the candidate to `{{ out }}/candidate.json` and deliver it with exactly:
   `node {{ skill }}/bin/archify.mjs finalize architecture {{ out }}/candidate.json {{ out }}/architecture.html --repo-root {{ repo }} --quality showcase --json`
3. If finalize fails, repair the candidate as the skill describes (within its repair limit)
   and rerun it. Don't offer or run Code Analysis, don't open a browser for the user, don't
   check for or mention updates.

Finish with one short paragraph, without links or file paths: what the diagram shows and
whether finalize passed. If it didn't pass, say which gate failed.
