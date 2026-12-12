# Tool map and gated operations

Pass the resolved `workspace` and `project` on every call below. The CLI derives a project name from the current directory when the flags are missing, and `lint`, `forget-sweep` and `write-page` create a workspace that does not exist yet, so a missing or misspelled pair lands in the wrong place without an error.

## MCP tools and CLI equivalents

| Step | MCP tool and the arguments this cycle uses | CLI equivalent |
| --- | --- | --- |
| Finalize a session | none | The `finalize_command` printed by the inspector: `ai-memory finalize-session --agent <agent> --session-id <id> --workspace <name> --project <name> --json` |
| Lint | `memory_lint`: `dry_run`, `no_llm` (pass `no_llm: true` by default) | `ai-memory lint [--dry-run] --no-llm --workspace <name> --project <name>` |
| Sweep preview | `memory_forget_sweep`: `dry_run: true` | `ai-memory forget-sweep --dry-run --workspace <name> --project <name>` |
| Learning review (opt-in `--allow-server-llm` only, non-weak server model) | `memory_auto_improve`: `session_id` | `ai-memory auto-improve --session-id <id> --workspace <name> --project <name> --json` |
| Read a session (default host-frontier path) | `memory_read_session_observations`: `session_id`, `kinds`, `limit`, `offset`, `query`, `body_max_chars` | `python3 <skill-dir>/scripts/dream_inspect.py --dump-session <id> [--data-dir <dir>]` |
| Read a page | `memory_read_page`: `path`, `include_related` | `ai-memory read-page --path <path> --workspace <name> --project <name> --json` |
| Write a page | `memory_write_page`: `path`, `body`, `tier`, `tags`, `pinned`, `expires_at` | `ai-memory write-page --path <path> --body - --tier <tier> [--pinned] [--tag <tag>] [--kind <kind>] --workspace <name> --project <name>` with the body on stdin |
| Staged proposals | none | `ai-memory pending-writes list`, `show <id>`, `diff <id>`, `approve <id>`, `reject <id> --reason <text>`, each with `--workspace <name> --project <name>` |
| Delete a page (gated) | `memory_delete_page`: `path` | `ai-memory delete-page --path <path> --workspace <name> --project <name>` |
| Sweep (gated) | `memory_forget_sweep`: `dry_run: false` | `ai-memory forget-sweep --workspace <name> --project <name>` |
| Purge a project (gated) | none | `ai-memory purge-project --workspace <name> --project <name> --confirm` |

Differences that matter here:

- `memory_auto_improve` has no preview mode: it applies or stages on every call, according to the server's approval policy. That is why `--dry-run` skips it.
- `memory_forget_sweep` is an admin operation on a server with several operators. A permission error is reported, not worked around.
- The CLI `write-page` has no expiry flag. A page that carries `expires_at` is rewritten through the MCP tool, or left as is and reported.
- The MCP `memory_write_page` has no `kind` argument; `--kind` on the CLI is the way to keep an explicit one.
- Approving or rejecting a staged proposal is the user's decision. Show `pending-writes diff <id>` and ask.

## Finalizing sessions

`finalize-session --json` prints `workspace`, `project`, `agent` and `finalized`, the list of session ids the server accepted. The command posts a synthetic session-end and returns before the server finishes processing, so confirm with a fresh inspector run.

What one finalized session triggers on the server: a `sessions/<id>.md` summary page when the session did real work, a wiki checkpoint, a consolidation job when an LLM provider is configured, and later a scheduled learning review. A session with only lifecycle events ends without a page. With `[handoff] auto` set to `store` or `inject`, each finalized session also writes an automatic handoff, which is why that case goes to the approval gate first.

For agents listed with a `caution`, finalizing also clears that agent's stored hook session id on this machine. A live session of the same agent would lose its id, so confirm with the user that none is running.

## Recovery

- **Rewritten page.** The previous version stays in the page's history. List wiki checkpoints with `ai-memory checkpoints` and restore one page with `ai-memory restore-page --path <path> --from <checkpoint> --workspace <name> --project <name>`.
- **Deleted page.** The delete result includes `pre_checkpoint`, a checkpoint taken just before the removal. Restore with the same `restore-page` command and that checkpoint.
- **Sweep and purge.** Treat both as irreversible. Before either, offer `ai-memory backup --to <file>.tar.gz`; it runs while the server is up. The tarball contains the whole store and the server config, so it stays on the local disk.

## Purging throwaway scopes

Only after approval that names the pattern.

1. Show the group from `global_scope_pollution.groups`: scope count, sessions, observations, `scopes_with_durable_or_pinned_pages`, `scopes_recently_active`, days since last activity.
2. Write the list of scopes for that pattern to a scratch file outside the repository:

   ```bash
   python3 <skill-dir>/scripts/dream_inspect.py --cwd <checkout> --list-ephemeral '<pattern>' > <list-file>
   ```

   Each line is `workspace<TAB>project`. The summary on stderr counts what was listed and what was withheld: scopes holding durable or pinned pages, scopes active inside the idle window, and names that cannot be passed safely on a command line. Withheld scopes are purged only one by one, each approved by name.
3. Offer a backup (see Recovery).
4. Purge one scope per line and stop at the first failure:

   ```bash
   while IFS=$'\t' read -r ws proj; do
     ai-memory purge-project --workspace "$ws" --project "$proj" --confirm || break
   done < <list-file>
   ```

5. Re-run the inspector with `--include-global-scopes` and report scopes purged, scopes left, and any failure.

A purge is a logical delete: the rows are gone but the database file keeps its size. `ai-memory compact --confirm` reclaims the space; it blocks every write while it rewrites the database, so it is the user's call and runs once, after the last purge.
