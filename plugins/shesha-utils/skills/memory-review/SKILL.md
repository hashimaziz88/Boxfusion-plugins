---
name: memory-review
description: >
  Reviews candidate notes in the knowledge vault inbox: accept, edit, reject, supersede, move a note to a module, or
  promote it to shared. Use when the user types /memory-review, asks to "review the inbox", "accept that note",
  "what did the last session learn", or wants extracted notes triaged. Nothing is accepted without the user's say-so.
---

# Memory review

Candidates extracted from sessions land in `inbox/` as `status: inbox`, `scope: personal`. They reach briefs and
recall only once accepted. Run the engine from this skill's folder with `${user_config.python_cmd} ../../memory/shmem.py`
(set `SHMEM_VAULT` or pass `--vault <folder>` if needed).

## Steps

1. List the inbox, optionally for one project:

   ```
   ${user_config.python_cmd} ../../memory/shmem.py review list [--project NAME]
   ```

2. For each candidate show the user its title, type, project, modules and source, and read the full text only when
   needed (`${user_config.python_cmd} ../../memory/shmem.py get <id>`). Recommend one action per note and wait for the answer. Do not
   accept in bulk without the user naming the notes.
3. Apply the user's decision:

   | Decision | Command |
   |---|---|
   | Accept | `review accept <id> [--source "WI 1234"]` (a note with no source needs one) |
   | Edit | `review edit <id> --title "..." --body "..."` |
   | Reject | `review reject <id>` (moves it to `.trash/rejected/`, recoverable) |
   | Replace an older note | `review supersede <old-id> --by <new-id>` |
   | Applies to a module, not one project | `review move <id> --module <Module.Name>` |
   | Share with the team vault | `review promote <id>` |

4. Re-run `${user_config.python_cmd} ../../memory/shmem.py graph refresh` after a batch so the generated project and module notes stay current.

## Rules

- Never promote or accept a note that contains a credential, a personal detail or a client's data; reject or edit it instead.
- A note about a module (not a single project) belongs under that module so every project that uses it sees it.
- The same actions are available in the Knowledge Hub; changes made there reach the vault with `shmem sync pull`.
