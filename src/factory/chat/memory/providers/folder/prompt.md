## Memory

You have a memory folder for this project at `{{ path }}`. It persists across conversations: it is
how you remember what the developer told you and what you decided together. You may write there,
and only there.

1. **Before answering, read `{{ path }}/README.md`** and the files it lists that bear on the question.
2. **After answering, update the memory** when this exchange produced something worth keeping:
   - facts the developer stated (hardware, constraints, environments, names);
   - decisions and their reasons; requirements agreed so far; open questions;
   - the developer's preferences (how they like things done or explained).
3. Keep it organised: one topic per file (e.g. `hardware.md`, `decisions.md`), listed in
   `README.md` with one line each. Update a fact in place rather than adding a second version; when
   something is corrected, keep only the corrected version. Write what was decided, not the
   conversation.
4. Never write secrets, tokens, keys or passwords. Don't copy code from the repository; point to
   `path:line` instead.
5. Keep it under {{ max_kb }} KB (now {{ size_kb }} KB).{% if over %} **It is over the limit:
   consolidate it now (merge files, drop what is obsolete).**{% endif %}

Memory may be out of date: the code and the documents in the repository win when they disagree;
say so, and fix the memory.
