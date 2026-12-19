# BUILD-REPORT: shesha-utils memory feature (shmem) and Knowledge Hub

Built 15 December 2026 on branch `users/hashim/feature/shesha-memory`, cut from the head of pull request 67
(`502e14e`, shesha-utils 1.20.0). Nothing is committed to a remote. This file is appended to as each gate is checked.

## Status at a glance

| Phase | State | Evidence |
| --- | --- | --- |
| 0 Safety baseline | Done | below |
| 1 Engine and vault | Done | below |
| 2 Plugin | Done (one gate item owed: see below) | below |
| 3 Graph and module pull | Done | below |
| 3b Retrieval | Done: hybrid beat full-text by exactly the 10-point threshold | below |
| 4 Knowledge Hub | Done with listed gaps (screens, MCP endpoint, sync round trip proven live) | "Phase 4" below |
| Demo kit for Ian | Done | `demo/` in the Boxfusion.ObsBank repo |
| Release 1.22.0 | Prepared, all gates green; not committed, tagged or pushed | "Release 1.22.0" below |

## Deviations from the prompt (and why)

1. **Repo location.** The prompt assumes the working folder is a clone of Boxfusion-plugins. It was the Hub starter
   (`Boxfusion.ObsBank`, not a git repository). Chosen by you: the plugin work lives in a clone at
   `<repo root>`; the Hub, installer, docs and report live in
   `Boxfusion.ObsBank`. PR 67 is still open (head `502e14e`), so the branch is cut from that head, not from `main`.
2. **`_source/` lives in the starter, not the plugins clone.** Nothing was copied into the clone: PR 67 already ships the
   current versions of Emmanuel's skills. Only `load-memory` (not in PR 67) is taken from `_source/`, as a design reference.
3. **Phase 0 pause folded into the Phase 4 pause.** No `*.local.json`, `.bak` or `.previous` file exists in `_source/`
   (checked by name only, never opened; the zip was listed by entry name only). The confirmation you owe is carried to
   the Phase 4 pause so the run does not stop early.
4. **Navigation default store.** PR 67 already moved the default store to `~/.claude/navigation/` (outside the skill and
   the repo), which differs from the prompt's description of a `*.local.json` inside the skill folder. `NAVIGATION_VAULT`
   still overrides it. The skill was not changed.
5. **Extra engine modules.** `frontmatter.py` (one job: the restricted YAML subset), `api.py` (vault plus index facade) and
   `view.py` (the all-projects viewer you asked for mid-run) were added to the spec's module list.
6. **Generated JSON data files in the vault.** `projects/<p>/_modules.json`, `_entities.json`, `_reflists.json`, `_jobs.json`,
   `_scripts.json`, `_navigation.json` and `modules/<m>/_inventory.json` hold structured data the Hub and MCP tools need
   (every config item, not only forms and reference lists). They are written through `write_json`, which redacts values
   before serialising so the JSON stays valid. Deleting `.shmem/` still loses nothing.
7. **"Local worker" read as the existing detached one-shot extraction worker**, not a daemon. The prompt forbids a
   background service and an open port; the installer's "local only (Obsidian)" option therefore uses the detached
   worker and the viewer file, with no server.

## Phase 0: safety baseline

- Credential files in `_source/`: none present. Command: `find _source -name "*.local.json" -o -name "*.bak" -o -name "*.previous"` printed nothing.
- `.gitignore` in the plugins clone now ignores `*.sheshadev.local.json`, `*.local.json`, `*.bak`, `*.previous`.
- `git ls-files | grep -Ei 'local\.json|\.bak$|\.previous$'` in the clone: 0 files.
- `masked_list.py` output on this machine: `no navigation vault yet; add a rule with nav_rules.py add-rule` (no rules exist, so
  "still lists every rule" holds trivially). The `NAVIGATION_VAULT` relocation step is listed under "Prepared, not done".

## Phase 1: engine and vault

- Unit tests: `python -m unittest discover -s tests -t .` from `plugins/shesha-utils/memory`: 43 tests, all pass.
- Redaction tests cover plain and compound keys (`SMTP_PASSWORD`, `DbPassword`, `SharedAccessKey`, `"accessToken"`), connection strings,
  bearer tokens, JWTs, private keys, URL credentials and provider key prefixes; redaction is idempotent and JSON-safe.
- `shmem migrate` against the real machine: imported 109 entity notes from `~/.claude/project-dictionary/lakesidecrm`;
  second run reports `changed: 0` (idempotent). No older markdown vault exists, no script-vault projects, no navigation rules.
- Search on the migrated vault (111 notes): 2.3 to 5.9 ms per query on a warm index (gate: under 300 ms).
- Deleted `.shmem/index.db`, ran the rebuild, re-ran five queries: identical ids and scores (gate: identical).

## Phase 2: plugin

- `claude plugin validate --strict plugins/shesha-utils`: `Validation passed`. The directory profile (not requested) also notes no
  `LICENSE`/`license` field and no icon; those only matter for submission to Anthropic's plugin directory and were not added.
- Version bumped 1.20.0 to 1.21.0 (two new skills: `load-memory`, `memory-review`). Manifest gained `userConfig`
  (`memory_enabled` default false, `vault_path` directory, `auto_extract`, `prompt_recall`, `hub_url`, sensitive `hub_token`) and one
  inline MCP server `shesha-memory`. Hook entries were appended to the existing `hooks/hooks.json`; the logger entries are untouched.
- Docs differences noted: userConfig types include `directory`; hooks use exec form (`command` plus `args`), no `.cmd` shims;
  `${user_config.*}` is only substituted in exec-form hooks and MCP env, so the MCP server maps `SHMEM_ENABLED` and `SHMEM_VAULT` through
  `env`, and hooks read `CLAUDE_PLUGIN_OPTION_*`. SessionEnd hooks share a 1.5 s budget, so the hook only queues and detaches the worker.
- Off by default: with `memory_enabled` unset every hook exits 0 printing nothing, and the MCP server lists no tools (tests
  `test_off_by_default_prints_nothing`, `test_memory_off_lists_no_tools_and_unresolved_placeholders_count_as_unset`).
- Headless child fires no hooks: test `test_child_flag_exits_zero_and_does_nothing` runs all six hook events with `SHMEM_CHILD=1`
  and asserts exit 0, empty stdout and stderr, and no state files. The extractor test asserts the child process really receives `SHMEM_CHILD=1`
  and that a second extraction request for the same session makes no second model call.
- Live gate: `claude -p ... --plugin-dir <plugin>` run in `lakesidecrm` with `SHMEM_ENABLED=true` and the vault set answered
  `Project: lakesidecrm`, quoting the brief line from session start. At session end the worker ran detached, found the transcript too short
  and skipped without a model call.
- Budgets, cold wall-clock including interpreter start (7 runs each, real vault, lakesidecrm cwd; `python -c pass` is 29 ms):

  | Hook | Median | Max | Output | Budget |
  | --- | --- | --- | --- | --- |
  | SessionStart | 161 ms | 198 ms | 385 chars (1,414 with module notes) | 6,000 chars |
  | UserPromptSubmit | 156 ms | 171 ms | 0 chars when nothing scores | 1,200 chars, 300 ms |
  | PostToolUse | 157 ms | 166 ms | none | async |
  | Stop | 163 ms | 177 ms | none | async |

  Synthetic worst cases: with 400 extra accepted rules the brief is trimmed to at most 6,000 characters; prompt recall never exceeds 1,200.
- Deviations: PreCompact only queues the session; the single extraction runs at SessionEnd (the transcript is complete then), and
  `shmem extract --catch-up` picks up a queued session whose SessionEnd never fired. Session summaries are written `accepted`
  (a work log, needed for the brief's last-session section); extracted knowledge candidates stay `inbox`/`personal` as specified.
- Owed: the real extraction path (an actual `claude -p` run over a long transcript) was only exercised through a fake `claude`; the
  flag set used is `-p <prompt> --output-format text --no-session-persistence --tools "" --model haiku`.

## Phase 3: graph and module pull

- Seed counts pinned as tests first: `test_seed_counts_are_pinned_from_the_seed_file` derives 222 form and 37 reference-list entries from the seed JSON;
  `test_scan_of_the_real_dll_reproduces_the_seed` scans the real `Boxfusion.ServiceManagement.Application.dll` and gets the same.
- `shmem packages refresh --project-root lakesidecrm` (31 s): bin folder `backend/src/LakeSide.Crm.Web.Host/bin/Debug/net10.0` (worktree copies and net8.0 excluded),
  exact versions from `LakeSide.Crm.Web.Host.deps.json`. Result for Boxfusion.ServiceManagement.Application 2.5.0-beta1:
  **222 form entries / 128 unique forms; 37 reference-list entries / 37 unique** (seed: 222 and 37).
- `module_context("Service Management")` resolves to `Boxfusion.ServiceManagement` and lists `lakesidecrm` at `2.5.0-beta1`.
- A gotcha filed under that module (accepted through `shmem review accept`) appeared in the Lake Side session brief; the test note was then rejected into `.trash/`.
- Worktrees: `lakesidecrm-wt-046bacpac`, `lakesidecrm-wt-121838` and a `.claude/worktrees/...` checkout all resolve to project `lakesidecrm`
  (`lakesidecrm-e2e-wt-*` resolves to `lakesidecrm-e2e` because its git common directory is that other repo).
- Overwrite risks: 157 items flagged (not empty), 858 generated notes (one per form and reference list), 19 structure notes.
- Second pass (`--entities`): the shesha-explorer tool built and ran (1 min 45 s, SDK 10.0.401 with roll-forward) but reflected 0 nodes from the
  net10 build output. Not productive on this machine; the flag stays optional and reports `nodes: 0`. Entity data comes from the project-dictionary
  publish instead (109 entities for lakesidecrm), as the spec says. Likely cause (unverified): the explorer targets net8.0.
- Departures from the prompt's module list: no separate `extractors/entities|reflists|jobs`; `migrate` reads what project-dictionary publishes, as the spec requires.

## Phase 3b: retrieval upgrade

- Built: `engine/shmem_vector/` (chunking with a context line, Ollama embedder, vectors in the same SQLite file, hybrid search with 30+30 candidates, Reciprocal
  Rank Fusion, the same scope filter as full-text, graph expansion capped at 3, exact names resolved by lookup first). `retrieval_mode = fts | hybrid` is a per-vault
  setting (`shmem config set retrieval_mode hybrid`); the per-prompt hook never uses it. Six tests with a deterministic fake embedder pass, including fallback
  when the model is missing or changed and the "vectors are dropped when the index is rebuilt" case.
- Golden set: `tests/retrieval/golden.json`, 30 questions with the notes that answer them (25 entity questions phrased without the class name, 5 module questions).
- **Full-text baseline on the real vault: recall@5 = 76.7, MRR = 0.591, 4.8 ms per query** (5 questions never found).
- **Hybrid, measured with `qwen3-embedding:0.6b` (1,024 dimensions, pulled through Ollama with your yes): recall@5 = 86.7, MRR = 0.737, 247.5 ms per query**
  (only g27, "which projects depend on the service management module", never found). Building 1,729 chunks took 110 s; re-builds reuse an embedding cache.

  | Mode | recall@5 | MRR | ms per query | never found |
  | --- | --- | --- | --- | --- |
  | Full-text | 76.7 | 0.591 | 5.0 | g05, g08, g18, g27, g29 |
  | Hybrid | 86.7 | 0.737 | 247.5 | g27 |

  The gain is exactly 10.0 points, which meets the spec's "at least 10" rule, so `shmem_setup.py vector` switched `retrieval_mode` to `hybrid` for this vault. Read it
  with care: 30 questions means each is 3.3 points, so the gain is three questions, and the golden set was written by the same session that built the retrieval. To switch it
  off: `shmem config set retrieval_mode fts`. The per-prompt hook is always full-text, and a missing or changed model falls back to full-text with the reason in `shmem doctor`.
- Deviations: no separate virtual environment, because nothing outside the standard library is needed (vectors are BLOBs in SQLite, cosine is plain Python, about
  1,700 chunks); the ONNX in-process fallback and the cross-encoder rerank were not built (rerank is optional and capped at 500 ms by the spec; the ONNX path
  needs a model download and a third-party runtime). `ollama list` started the Ollama desktop app on this machine as a side effect.

## Knowledge Hub sync client (plugin side)

- `shmem sync push|pull`: payload built from the vault, sent in chunks, token from the environment or the plugin option (never stored; `--user` asks for a password with a hidden
  prompt). Tested against a mock Hub: a second push reports `changed: 0`; pull applies Accept through `review.apply_change` (the file moves out of `inbox/`) and acknowledges only what applied.
- Dry run on the real vault sends: 1 project (lakesidecrm) at that time, 17 modules, 977 config items, 109 entities. After loading the other three projects the vault holds four.
- The four first-sync projects were loaded read-only through `shmem packages refresh`: lakesidecrm, pe-assetmanagement2 (net8.0 bin, 19 overwrite risks), pcx-membershipmanagement (1) and
  shesha-requirementsportal (1).

## Installer, viewer and docs (built in the Boxfusion.ObsBank repo, at your request)

- `installer/shmem_setup.py`: guided setup with two modes, `local` (Obsidian only: vault, recall, detached one-shot worker, viewer; no server, no open port) and `hub`
  (adds the Knowledge Hub URL and token). `--dry-run` prints the whole plan; the Hub token goes to Claude Code over stdin (`claude plugin configure --values-stdin`). It was dry-run only: running it
  changes your Claude Code settings, so it is listed under "Prepared, not done". Also `status` and `vector`. 12 installer tests.
- `shmem view`: an Obsidian-style viewer for all projects (tree, search, status filter, properties, backlinks, graph). Checked in the browser pane over localhost: 1,684 notes across 4
  projects rendered, search and module pages worked, no console errors. The page and its data are two files (`index.html`, `data.js`) because a single 1.4 MB file exceeded what the pane could open.
- Docs: `docs/` (install, architecture, vault format, MCP tools, viewer, hub, security, troubleshooting, releases, governance), `README.md`, `CONTRIBUTING.md`, `CODEOWNERS`
  (placeholder `@REPO_OWNER` to replace), PR and docs-request templates, `CHANGELOG.md`. Documentation control: every doc carries an owner/status/review-date header; `installer/check_docs.py` checks headers, links,
  index entries and secrets; `installer/release.py prepare <version>` checks the changelog, docs and tests and writes release notes but never tags, pushes or publishes.

## Phase 4: Knowledge Hub (Boxfusion.ObsBank repo, local only)

Built by three delegated agents (backend, MCP endpoint, screens). Every claim marked "re-run" was repeated by the lead
session on 17 December 2026; the rest is the agent's report and is labelled that way.

**Backend (re-run).** Shesha pinned `[0.46.6]` in `Directory.Build.props`, portal `@shesha-io/reactjs` 0.46.6.
`dotnet build` 0 errors; `dotnet test` 174 passed. Eleven entities, nine enums, one migration, services for sync, note
review and MCP; permissions `KnowledgeHub-View`, `Notes-Review`, `Sync-Run`, `KnowledgeHub-Admin`.

**Gates run live against the Hub (re-run, backend on port 21022, LocalDB `ObsBank`).**

| Gate | Result |
| --- | --- |
| `shmem sync push`, twice in a row | Both: sent 5 projects, 21 modules, 35 links, 1,723 config items, 9 notes, 109 entities; created 0, updated 0, unchanged 1,902, errors 0 (the first-ever push created 1,902; agent's output in `.local/push1.txt`) |
| Accept a note in the Hub, then `shmem sync pull` | `pending 1, applied 1`: the note moved from `inbox/` to `projects/boxfusion.obsbank/gotchas/` with `status: accepted`. A second pull applied 0 |
| `memory_write` through the plugin's MCP server with `SHMEM_MCP_BACKEND=hub` | Tool list came from the Hub (10 tools); the note was created in the Hub and a pull wrote it to the vault inbox (`pending 1, applied 1`) |
| `memory_search` through the Hub | Returns the accepted note. It searches notes only (not config items or entities) and is keyword search, not hybrid |
| `GetAll` on all 11 entity CRUD endpoints | All succeed (e.g. ConfigItem 1,723, EntitySnapshot 109, KnowledgeModule 21, SyncRun 52) |
| Portal: sidebar menu, table, magnifier drill-down, details | Walked in a browser by `demo/scripts/record_hub.py` (inbox, project lakesidecrm, module Boxfusion.ServiceManagement.Application with its config items, config items, entities, sync runs, dashboard); see `demo/recording/hub-walkthrough.*` |

Found while testing: my first MCP demo run did not use the Hub, because the plugin only forwards to the Hub when
`mcp_backend` is `hub` (setting or `SHMEM_MCP_BACKEND`); providing a URL and token is not enough. That run wrote a note
to the local vault, which I deleted. The demo script now sets the backend explicitly and says which backend answered.
Worth a clearer doctor warning.

**Agent report, not re-run by me.** 24 forms in module `Boxfusion.ObsBank`, main menu (9 items plus Administration),
primary colour `#FF6600`, `.shaconfig` exported through Configuration Studio's own export into
`Application/ConfigMigrations/package20261217_1136.shaconfig` (embedded resource; nothing hand-built). Every table and
dialog opened without console errors in a 1440 px browser run. Validated: `AnalyzePackage` and an `ImportPackage` of a
probe form.

**Gaps (known and not hidden).**
- Not built as specified: Projects has no Modules / Accepted Notes columns; Modules has no Used By Projects, Form
  Entries or Reference Lists columns (no backing property or count endpoint); Entities shows Project, not Module,
  because `EntitySnapshot.Module` is null on all 109 rows; `ConfigItem.Module` is null, so child tables filter on
  package id; module Entities and sync-run Changed Notes are approximations (namespace prefix, time window); Entity
  Properties is a generated HTML table; no Notes child table on entity details; Dashboard Overwrite Risks card opens the
  config-items table unfiltered (an Overwrite Risks view exists but is not preselected).
- Roles menu item opens Configuration Studio (no roles table form in this build); User Management is gated by
  `KnowledgeHub-Admin`.
- Edit on project details saves through the generic update, which needs `KnowledgeHub-Admin`.
- Forms carry `KnowledgeHub-View`; the review, sync-run and admin gates are on menu items and toolbar buttons only.
- Sync Now, Sync All and Run Sync open a dialog with the `shmem sync` command: the Hub cannot reach the vault.
- Not tested end to end: Archive, note Save, Reject, Promote, a successful Supersede; a non-admin user; a fresh-database
  startup import of the embedded `.shaconfig` (the agent did not run a second host, and I started against the existing database).
- Design: three design-critic verdicts, all `generic` (capped because no probe or theme file was supplied). The
  placement gate (`shesha-design-comprehension`) was not run, and `shesha-claude-designer` was not run once per screen.
  Form linting (`validate-form-markup.cjs`, `scan-046.mjs`) was clean.
- Console noise from third-party code: React "Cannot update a component while rendering a different component", antd
  `useForm` not connected, antd `List` deprecated.
- Shesha 0.46 `explorer` pass found 0 entities on the net10 build (entity data comes from the project dictionary).

## Prepared, not done (needs you)

- Nothing is pushed; no pull request is opened. The plugin work is committed locally on `users/hashim/feature/shesha-memory`
  (the commits listed in `git log`); the ObsBank repo has no commits. `CODEOWNERS` still holds `@REPO_OWNER`.
- `~/.claude/settings.json` was not changed and claude-mem was not disabled. The installer was dry-run only (it
  changes Claude Code settings when run for real).
- Memory is off by default in the plugin; turn it on with the `memory_enabled` option and a `vault_path`, or run
  `python installer/shmem_setup.py`. Turn it off by setting `memory_enabled` false (the MCP server then lists no tools
  and the hooks do nothing).
- Navigation relocation: set `NAVIGATION_VAULT` if you want the navigation skill's store somewhere other than
  `~/.claude/navigation/`. Nothing was moved.
- Side effects to know about: the Ollama desktop app was started by `ollama list`; a stale queued session sits in the
  vault queue; the vault now has a `boxfusion.obsbank` project and 8 extracted inbox candidates (some now accepted/moved
  by the gates above); a Hub note "Demo: a note written through the Hub MCP endpoint" sits in the Hub and vault inboxes.
- Hub admin password was changed from the starter default to a generated value kept in `.local/hub-admin.txt`
  (git-ignored). Rotate it before any shared use.

## Five most useful module-pull findings

1. `Boxfusion.ServiceManagement.Application` 2.5.0-beta1 ships 222 form entries and 37 reference-list entries (128 and 37
   unique): the seed counts reproduce exactly from the DLLs.
2. lakesidecrm alone has 157 overwrite risks (an item written into another module, or shipped by more than one
   package); across the four loaded projects the Hub counts 178.
3. Shesha versions differ by project: lakesidecrm 0.46.4, pcx-membershipmanagement 0.45.1, requirementsportal 0.45.0,
   pe-assetmanagement2 0.43.38. Upgrading any of them changes which package versions they pull.
4. `Shesha.Enterprise` is on three different versions across the loaded projects (5.1.8, 7.0.0-alpha1, 8.0.1).
5. In the lakesidecrm seed breakdown by DLL, `LakeSide.Crm` dominates the form and config-item entries, so most of that
   project's configuration is its own, not inherited from Shesha modules.

## Phase 5 (not started; for the owner)

Pull request for the plugin branch into Boxfusion-plugins; Hub hosting, version control and deployment decision; a
shared vault; adapters for other agents; Hub-side hybrid search (it is full-text over notes only today); a non-admin
permission test.

## Release 1.22.0

Prepared 19 December 2026. Nothing is committed, staged, tagged or pushed: committing, the pull request into
Boxfusion-plugins and the tag are the repo owner's.

| Item | Change | Evidence |
| --- | --- | --- |
| macOS launch command | New plugin option `python_cmd` (string, default `python`, not sensitive). The 8 memory hooks in `hooks/hooks.json` and the `shesha-memory` MCP server now run `${user_config.python_cmd}` in exec form; the 5 Claude Logger hooks keep their shell form untouched | `claude plugin validate --strict` lists every memory hook and the MCP server as `command ${user_config.python_cmd}` and reports `optionDefaults: ... python_cmd python` for each hook event and the server. Tests `LaunchCommandTests` (4) in `memory/tests/test_packaging.py` |
| Installer sets it | Installer 1.3.0: setup saves `python_cmd` as the most stable command that runs Python 3.9 or newer (both modes): `python` when it runs 3.9+ (Windows), else the `python3` PATH entry (macOS, Linux; PATH entries of the venv running the installer are skipped), else the installer's own Python. Setup and `update` send only options the installed plugin declares (the `schema` of `claude plugin configure --json`), because the CLI rejects the whole payload on one unknown key and saves nothing | In a throwaway `CLAUDE_CONFIG_DIR`, the working-tree plugin installed from a local marketplace: `configure --json` returned `schema` keyed by option name with `python_cmd` (default `python`) and listed it as unconfigured; saving `{"python_cmd": "<absolute python>"}` over `--values-stdin` moved it to configured. Release fix: in a throwaway `CLAUDE_CONFIG_DIR` with a local plugin declaring only `memory_enabled` and `vault_path`, the old payload exits 1 (`This plugin has no option "python_cmd"`); the fixed step saves both and says it left out `auto_extract, prompt_recall, python_cmd`. Tests `test_python_cmd_keeps_the_default_python_when_it_works`, `test_python_cmd_uses_python3_on_path_when_python_is_missing_or_too_old`, `test_python_cmd_falls_back_to_this_python_only_when_nothing_on_path_works`, `test_python_cmd_skips_the_venv_running_the_installer`, `test_setup_on_a_plugin_without_python_cmd_still_saves_the_memory_options`, `test_setup_reads_the_schema_after_installing_the_plugin`, `test_update_saves_python_cmd_when_the_plugin_declares_it`, `test_update_leaves_python_cmd_alone_on_a_plugin_without_it`, and the setup payload check in `test_hub_rerun_without_token_omits_hub_token_key` |
| Docs | `docs/install.md` (option table, setup step 4, update, undo table), `docs/troubleshooting.md` (macOS row) | `python installer/check_docs.py --plugin-root <plugin>`: 0 errors |
| Version | `plugin.json` 1.22.0 and `shmem.__version__` 1.22.0, one source each; installer `VERSION` 1.3.0; `CHANGELOG.md` section `[1.22.0] - 2026-12-19` | `release.py` reports `plugin version: 1.22.0 (engine 1.22.0)` |

Gate results (final run, after the last edit):

| Gate | Result |
| --- | --- |
| Plugin suite (`python -m unittest discover -s tests -t .` in `memory/`) | 488 tests, OK (1 skipped) |
| Installer suite (`python -m unittest discover -s installer/tests -p "test_*.py"`) | 93 tests, OK |
| Docs gate, plain | 0 errors, 3 warnings: without `--plugin-root` the secret scan uses its fallback pattern and the `shmem` commands are not checked; `CODEOWNERS` still has the `@REPO_OWNER` placeholder |
| Docs gate with `--plugin-root` | 0 errors, 1 warning (`CODEOWNERS` still has the `@REPO_OWNER` placeholder) |
| `claude plugin validate --strict plugins/shesha-utils` (Claude Code 2.1.351) | Validation passed. Directory profile, not part of the result: no LICENSE (refused for directory submission) and no icon (warning) |
| `python installer/release.py prepare 1.22.0 --plugin-root <plugin>` | Ready; wrote `docs/releases/v1.22.0.md` |
| Wheel, offline | `pip install --no-index` of `memory/` into a fresh venv built `shmem-1.22.0`; the venv's `shmem.exe --version` printed `shmem 1.22.0`; `init`, `status` and `view --out` on a temporary vault exited 0 (a 103 KB page); `pip uninstall -y shmem` removed it. No build files were left in the plugin folder |
| Real vault index | No schema change in this release, so no rebuild. The index holds 1,846 notes (1,830 accepted, 16 inbox; 1,848 markdown files on disk); `shmem status` shows 1,618 because it leaves out the 228 entity notes |

Open for the owner: the skills `load-memory` and `memory-review` tell the model to run `python ../../memory/shmem.py`;
on macOS the model has to use `python3` instead. The plugin has no LICENSE file, which the plugin directory (not
Boxfusion-plugins) requires.
