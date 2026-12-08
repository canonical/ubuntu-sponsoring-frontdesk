# Frontdesk: Design Journal

This document tracks major architectural and design decisions made during the development of the bot, along with the rationale behind them. For term definitions (both general Ubuntu/Launchpad sponsoring vocabulary and this bot's own concepts like "facts" or "inconclusive"), see [`GLOSSARY.md`](GLOSSARY.md).

## Diagrams

Logic-flow graphs, generated from the actual code (sources are the `.dot`
files; regenerate with `dot -Tpng flow.dot -o flow.png`, likewise `-Tsvg`):

- **Triage state machine** — [`flow.svg`](flow.svg) / [`flow.png`](flow.png)
  ([`flow.dot`](flow.dot)): per-URL pipeline in `triage_url` — dispatch →
  private-item gate (#103) → facts-change gate → twelve deterministic
  checks (administrative state / target branch / conflicts / empty diff /
  changelog bug reference / stale version / SRU newer-series / direct
  source edit / missing changelog stanza / patch-not-debdiff / PPA version
  suffix / XSBC-Original-Maintainer) → LLM phase → the conclusive states
  (`DONE`, `WAITING_ON_CONTRIBUTOR`, `READY_FOR_HUMAN`,
  `PENDING_ARCHIVE_IMPORT`). Every conclusive path persists
  `facts=new_facts` (see #10) **except** `PENDING_ARCHIVE_IMPORT` (#27) and
  any path where a check returned `None` instead of a plain bool
  (`inconclusive=True`, #28) — both deliberately omit `facts=` so the next
  run retries rather than getting cached as "nothing to do." Target branch
  (check 2) covers both merge MPs (merge/fix/SRU classification in #20,
  refined by #104 to require the changelog base actually be a Debian
  revision, not a previous Ubuntu upload) and SRU-shaped MPs targeting the
  wrong series branch (#105, which also suppresses check 3's conflicts
  finding for the pass when check 2 already fired); changelog bug
  reference (check 5, #26) and stale version (check 6, #27) apply to any
  MP. `--verbose` (#24) traces every check's fired/skipped decision, not
  shown on the diagram itself. MP bounces post a review vote, not a status
  write (#25); check 6 is the one check whose fired result can mean
  several different outcomes (`DONE`, `WAITING_ON_CONTRIBUTOR`, or
  `PENDING_ARCHIVE_IMPORT` when a matching upload is too recent), shown as
  separate outgoing edges. Any check can also return `None` (a lookup
  failed, not "nothing to flag") rather than firing or cleanly passing —
  noted on the diagram but not drawn as a separate branch, since the check
  just continues to the next one either way; only the final
  facts-persistence decision cares. When a human reviewer is engaged and
  blocking findings survive #94, one bundled LLM call (#106) drops any
  finding the reviewer's own comments already substantively cover before
  the aggregate posts.
- **Write gate** — [`write_gate.svg`](write_gate.svg) /
  [`write_gate.png`](write_gate.png) ([`write_gate.dot`](write_gate.dot)):
  what every `LPClient` mutation passes through. Dedup runs **only** for
  `comment()` (#12); `_decide(mode)` enforces the write modes (#11);
  `audit.record` logs the outcome at the end of each branch (#14). `comment()`
  optionally carries an MP review `vote` (#25) — `set_status` no longer
  exists, git-ubuntu MPs don't accept direct status writes.
- **Sync request triage (DONE)** —
  [`sync_triage.svg`](sync_triage.svg) / [`sync_triage.png`](sync_triage.png)
  ([`sync_triage.dot`](sync_triage.dot)): sub-flow for bugs where `_is_sync`
  matches (see #18, #21, #23). Delta detection, already-synced /
  already-in-Debian checks via `archive_lookup.py` (Debian side reads the
  live FTP-master `madison` endpoint, #23, so no publish-run lag), and the
  two LLM judgment points (unlisted-version justification, delta-drop
  justification). Update this diagram as the design is refined; it is the
  source of truth until code exists.

## 1. Hybrid Architecture (Deterministic Scripts + LLM Evaluator)
**Date:** 2026-06-29
* **Decision:** Split the triage process into two phases: a deterministic Python script phase, and an LLM dispatcher phase.
* **Rationale:** We want to limit expensive, slow, and non-deterministic LLM calls to tasks that actually require qualitative human-like judgment (e.g., evaluating the quality of an SRU template). Deterministic tasks (e.g., checking if an MP is targeting the correct branch) are handled instantly and 100% reliably by basic Python logic.

## 2. State Management via Local SQLite
**Date:** 2026-06-29
* **Decision:** Use a lightweight `sqlite3` database (`state.db`) to track the status of each Bug/MP URL (e.g., `NEW`, `DONE`, `PENDING_LLM_REVIEW`).
* **Rationale:** This decouples the bot from needing a complex background worker queue (like Celery/Redis). It allows the bot to be invoked repeatedly via a simple cron timer. By persisting state locally, we avoid re-fetching and re-triaging the same URLs from Launchpad, saving significant time and API quotas.

## 3. Launchpad API: `python-launchpadlib` vs `lpcli`
**Date:** 2026-06-29
* **Decision:** Use `python-launchpadlib` for the Python deterministic scripts, rather than wrapping the `lpcli` tool via subprocess.
* **Rationale:** `lpcli` is a great tool for LLM agents because it outputs human-readable text. However, for a programmatic Python orchestrator, `launchpadlib` provides native, structured Python objects. This eliminates the need for brittle regex parsing of CLI outputs and handles authentication securely via the system keyring.

## 4. LLM Orchestration: `opencode` CLI vs Python API Libraries
**Date:** 2026-06-29
* **Decision:** The Python LLM Dispatcher invokes the LLM by calling the `opencode` CLI via `subprocess.run`, rather than using the `openai` Python package.
* **Rationale:** 
  1. **Agents as a Service:** It allows us to seamlessly leverage existing shared agent skills in the future (e.g., `opencode run --skill sru-review`) without having to rewrite prompt orchestration logic in Python.
  2. **Zero Config:** The Python code remains completely agnostic to API keys, model endpoints, and providers. It inherits whatever the environment has configured for `opencode`.
  3. **Consistency:** This architecture is proven and mirrors the team's existing `pmtriage` workflow.

## 5. Fetching the Queue via JSON endpoint
**Date:** 2026-06-29
* **Decision:** To process the entire queue automatically (`--all`), the bot fetches `https://sponsoring-reports.ubuntu.com/jsons/sponsoring.json` rather than querying the Launchpad API directly.
* **Rationale:** Launchpad API queries for complex project states often timeout. Reading the pre-generated JSON guarantees we parse exactly what the human patch pilots see on the frontdesk dashboard, instantly and without load on the Launchpad API.

## 6. Interactive API Write Confirmations
**Date:** 2026-06-29
* **Decision:** All Launchpad API write operations (comments, status changes, unsubscribing) explicitly prompt the user for a `[y/N]` confirmation in the console.
* **Rationale:** While in the active iteration and development phase, it prevents the bot from making unilateral, destructive actions on real bugs and MPs. It keeps the developer "in the loop" while still automating the read/triage logic.

## 7. Dropping Legacy Bazaar Support for MPs
**Date:** 2026-06-29
* **Decision:** The deterministic checks for Merge Proposals only parse Git properties (e.g. `target_git_path`). Legacy Bazaar checks were removed.
* **Rationale:** Launchpad is phasing out support for bzr. Maintaining dual Git/Bazaar support logic adds unnecessary technical debt for a system that will soon be deprecated.

## 8. Handling Merge Proposal Queue Semantics
**Date:** 2026-06-29
* **Decision:** The bot does *not* attempt to `unsubscribe()` the sponsor team from Merge Proposals. Instead, it relies on Launchpad's native queue mechanics (changing an MP to `Needs fixing`, `Merged`, or `Rejected` naturally drops it from the sponsor queue).
* **Rationale:** Unlike Bug Tasks, the Launchpadlib API does not provide a direct method to arbitrarily unsubscribe teams from an MP review request. Attempting to force an unsubscribe caused errors, and it is architecturally cleaner to let Launchpad's status transitions handle queue visibility automatically.

## 9. Structured LLM Verdicts with Fail-Safe Parsing
**Date:** 2026-06-29
* **Decision:** The LLM reviewer asks opencode to end its reply with a fenced `yaml` block (`verdict: pass|fail`, `reason:`) and parses that, instead of string-matching prose for `PASS`. Parsing fails safe: any missing/malformed block, a non-`fail` verdict, or a `fail` without a reason routes the item to a human (`READY_FOR_HUMAN`) — only an explicit, well-formed `fail` with a reason triggers an automated rejection.
* **Rationale:** Agent output is chatty and non-deterministic; `startswith("PASS")` mis-fires and, worse, failed *toward* rejecting contributors. Mirrors pmtriage's YAML-block extraction. The bug description is also fenced as untrusted data. The agent only ever produces a *recommendation*; it never holds Launchpad write credentials (the orchestrator executes writes), so injection cannot act on the real tracker.

## 10. Facts-Based Re-Triage (replaces conclusive DONE)
**Date:** 2026-06-29
* **Decision:** Per URL we store a `facts` snapshot of the *contributor-controlled* signals our checks key on (MP target branch, diff identity, conflicts; bug description, tags, task statuses) and (re-)triage only when those change. The old "`DONE` → skip forever" logic is gone; `status` is now informational.
* **Rationale:** "Needs fixing" MPs stay in the sponsoring queue, so the bot re-sees them every run. Conclusive `DONE` meant a contributor who fixed their MP was never re-reviewed. The snapshot deliberately **excludes bot-mutated fields** (e.g. an MP's `queue_status`) — otherwise the bot would detect its own action and nag forever. This is the sponsoring-bot equivalent of pmtriage's `facts.yaml` change-detection.

## 11. Explicit Write Modes (resolves cron vs interactive contradiction)
**Date:** 2026-06-29
* **Decision:** Three explicit write modes: `--dry-run` (default; log intended writes, do nothing), `--interactive` (`[y/N]` prompt), `--yes` (unattended). Interactive with no TTY refuses to write rather than calling `input()`.
* **Rationale:** Decisions #2 (cron) and #6 (interactive `[y/N]`) contradicted: under cron there is no TTY and `input()` raises `EOFError`. Modes make the intent explicit and safe-by-default, and close the crash path.

## 12. Launchpad as the Source of Truth for Comment Dedup
**Date:** 2026-06-29
* **Decision:** Before posting, compare the comment's author to the bot's own account (`self.lp.me`, the `~ubuntu-sponsoring-bot` identity) and skip only when an **identical** comment by the bot already exists. No marker text; no reliance on local state.
* **Rationale:** Local SQLite is not durable across machines or `state.db` loss. Checking Launchpad itself prevents re-spamming. Matching on identity + exact content (not "ever commented") preserves legitimate back-and-forth where a changed request leads to a new, different comment.

## 13. Admin Check Scoped to the Relevant Ubuntu Series
**Date:** 2026-06-29
* **Decision:** The "already fixed" check ignores upstream/Debian tasks and looks only at the Ubuntu tasks for the request's `source_package` (threaded from the queue JSON). It unsubscribes only when every relevant Ubuntu-series task is closed (`Fix Released`/`Fix Committed`, or `Won't Fix`/`Invalid` for untargeted series) **and** at least one actually landed.
* **Rationale:** The old code unsubscribed if *any* single task was `Fix Released` — an upstream fix or one landed series would wrongly drop the whole bug off the queue while other series still needed sponsoring.

## 14. Tests and an Audit Trail
**Date:** 2026-06-29
* **Decision:** A `pytest` suite (matching pmtriage's layout) covers verdict parsing, the facts lifecycle, write-mode/TTY gating, comment dedup, and the admin-check matrix. Every write attempt — including dry-run and skips — is appended to an `audit.jsonl` log (timestamp, url, action, target, mode, outcome).
* **Rationale:** The bot mutates a public community tracker; `print` is not a record and one-shot manual checks are not regression protection. `LPClient` accepts injected `lp`/`audit` so the suite runs without authenticating to Launchpad.

## 15. Launchpad Auth via a Persisted Credentials File
**Date:** 2026-06-29
* **Decision:** `LPClient` authenticates with `Launchpad.login_with(..., credentials_file=..., launchpadlib_dir=...)`, persisting the OAuth token to `~/.cache/ubuntu-sponsoring-bot/credentials` (env-overridable via `SPONSORING_BOT_LP_CREDENTIALS` / `SPONSORING_BOT_LP_CACHE`). Matches pmtriage and ubuntu-sponsoring.
* **Rationale:** The default `login_with` persists via the system keyring; in a headless container the keyring backend is `fail`, so the token is never stored and every run re-prompts for browser authorization — fatal for unattended/cron operation. A credentials file means authorize-once, then non-interactive. (Token is stored unencrypted at mode 0600, the accepted trade-off for a bot account, as in the sibling services.)

## 16. MP Conflict Detection via `preview_diff.conflicts`
**Date:** 2026-06-29
* **Decision:** Merge-conflict state is read from `preview_diff.conflicts` (a string listing conflicting files; empty means none), in both `checks.check_mp_conflicts` and `facts.build_facts`.
* **Rationale:** A read-only smoke test against a real MP showed there is no `has_conflicts` attribute on a `branch_merge_proposal`. The previous `getattr(lp_obj, 'has_conflicts', False)` therefore always returned `False`, silently disabling the conflict check. Unit tests shared the same wrong assumption, so only hitting production surfaced it — which is why the smoke-test gate exists.

## 17. Bouncing a Bug Sets It Incomplete (and Keeps Sponsors Subscribed)
**Date:** 2026-06-29
* **Decision:** When the LLM bounces a bug as `INCOMPLETE` (SRU/sync), `main` now sets **every open Ubuntu task** to `Incomplete` (`LPClient.set_bug_tasks_incomplete`) in addition to commenting. It no longer unsubscribes `~ubuntu-sponsors` — sponsors stay subscribed for visibility. Already-resolved tasks (Fix Released/Committed, Won't Fix, Invalid) and already-Incomplete tasks are skipped.
* **Rationale:** `Incomplete` is the canonical Launchpad status for "waiting on the submitter" (and Launchpad auto-expires stale Incomplete bugs). Previously the bug status was untouched and only the bot's internal state recorded the bounce.
* **Fix #2 tie-in:** task statuses are part of the bug fingerprint, and the bot now mutates them. So `set_bug_tasks_incomplete` returns the tasks it changed and `main` folds them into the persisted facts via `facts.apply_task_status_changes` — the bot's own status write is not mistaken for a contributor change on the next run. Only a later *contributor* status change re-triggers triage.

## 18. Sync Request Triage Sub-Flow (DONE)
**Date:** 2026-07-01
* **Decision:** A sync request is always a bug matching `_is_sync` (never an MP — a sync is a source-package copy, there is no code to review). Implemented in `llm_reviewer._triage_sync`/`_parse_sync_title` (called from `triage_bug`) plus the archive-lookup module (`archive_lookup.py`, see #21), `LPClient.set_bug_tasks_fix_released`, and a new `SYNCED` conclusive status in `main.py`. Tests: `tests/test_archive_lookup.py`, `tests/test_sync_triage.py`, `tests/test_synced_status.py`. Sub-flow, captured in `sync_triage.dot`:
  1. **Delta detection:** the currently published Ubuntu version's revision containing `ubuntuN` means there is a delta; `buildN` (no-change rebuild) does not count.
  2. **No delta →** (1.a) Ubuntu archive state against `$devel`/`$devel-proposed`: if the requested-or-newer version is already there, set the matching Ubuntu task(s) to `Fix Released` and comment — "matching" means the task with no series target, or the one nominated to `$devel` if a human targeted it (syncs only ever land in `$devel`). (1.b) Otherwise the Debian archive: the requested version must be in `unstable`, or `experimental` if the title/description says so. If it's not found in the stated pocket, an LLM check reads the description for a specific justification (e.g. an unusual case) before deciding: justified → leave for human, no write; unjustified → comment + `Incomplete`.
  3. **Has delta →** (2.a) reuse the existing `review_sync_request` LLM check (delta explained and justified as droppable) — this already existed but was previously fired unconditionally for every sync-titled bug instead of gated on delta actually being present. (2.b, backlog) verify "this is already in Debian" delta claims are actually true, rather than trusting the submitter's word.
* **Rationale:** Mirrors the fail-safe stance used elsewhere (LLM only asked to judge things Python can't determine deterministically; ambiguity routes to a human, never an auto-reject). The archive-lookup primitives are the same ones the target-branch check will use ([[mp-target-branch-rules]]), so both checks should eventually share one small helper.
* **Version comparison:** uses `apt_pkg.version_compare` (python3-apt), not shelling out to `dpkg --compare-versions` — same C library, no extra process, and it's what `main.py`'s CI now installs `python3-apt` for. `apt_pkg` is a compiled extension tied to the *system* Python, so it isn't pip-installable; CI (`.github/workflows/ci.yml`) had to stop using `actions/setup-python`'s isolated interpreter and install dependencies against the runner's system python3 instead.

## 19. Feature Freeze Exception for Sync Requests (BACKLOG)
**Date:** 2026-07-01
* **Decision:** After a cycle's Feature Freeze, a sync request that brings in a new feature (not just a bug fix) needs a FeatureFreezeException (FFe) before it can be sponsored — see https://ubuntu.com/project/docs/release-team/freezes/ for what Feature Freeze means (that page has no dates; it's a process-definition page only). For now, `release_schedule.py` holds `FEATURE_FREEZE` as a hand-maintained `datetime.date` constant (currently `2026-08-20`, confirmed by seb128; `None` fails safe to "no freeze in effect" if ever left unset) plus `is_after_feature_freeze()`. **Not yet wired into `_triage_sync`** — two pieces are still needed and explicitly deferred:
  1. Sourcing `FEATURE_FREEZE` from an online release schedule automatically instead of hand-editing it every cycle.
  2. Determining whether a given sync actually introduces a new feature (vs. a bug fix) — deferred to future shared-skill work (seb128: "we are working on shared skills for that that we will leverage"), not a bespoke LLM prompt here.
* **Rationale:** Recording the constant and the branch now (in the diagram and this journal) so the shape of the check is visible before its two prerequisites land, without guessing at either the freeze-detection heuristic or a specific freeze date I'm not certain of.

## 20. `check_target_branch` Is Wrong (DONE)
**Date:** 2026-07-01, implemented 2026-07-02/03
* **Problem:** `checks.check_target_branch` (`checks.py`) bounced **any** MP targeting `ubuntu/devel` with "should target `debian/sid` (LP #1976112)". This false-rejects legitimate contributions: the correct target is a function of the **contribution type**, not a blanket `debian/sid`. Caught live: MP #507686 (a plain fix, branch `fix-lp2155031`) was bounced with this message, which is wrong — it's not a merge.
* **Correct mapping (confirmed by seb128, 2026-07-01):**
  - Merge based on Debian **unstable** → target `debian/sid`
  - Merge based on Debian **experimental** → target `debian/experimental`
  - **SRU** upload → target `ubuntu/<series>` (e.g. `ubuntu/jammy`), NOT `ubuntu/devel`
  - **Ubuntu-only** change on devel → `ubuntu/devel` is legitimate (the old check false-rejected this)
* **The real gap wasn't sid-vs-experimental, it was merge-vs-not:** the original design (below) assumed we'd already know an MP was a merge and only needed to pick sid vs. experimental. What actually broke was more basic — the code had **no notion of "is this MP a merge at all"**, so it applied the merge-only debian/* rule to every MP. seb128 proposed four candidate signals for that classification: (a) changelog text "Merge with Debian"/"Remaining changes", (b) source branch name contains "merge-", (c) target branch is already `debian/*` (circular — that's the field in question), (d) a linked bug titled "merge $sourcepackage".
* **Validated live** (seb128 + assistant, 2026-07-02) against the real `~ubuntu-sponsors` queue (52 open MPs) and specific examples (`#507686` fix, `#506637`/plocate, `#506104`/sudo, `#506826`/gnutls28 merges): **(b) is a clean, empirically 100%-accurate signal on its own** — every merge MP's `source_git_path` contains "merge" (`merge/4.7.1-2`, `merge-lp2153358-stonking`, `merge-1.24-1.23-stonking`, ...); every fix MP's doesn't. It's also free — `source_git_path` is already on the MP object, no extra API call. (d) was independently confirmed too (e.g. bug #2153346 linked to the plocate MP is titled "Merge plocate from Debian for stonking cycle") but in every sample checked it was redundant with (b) — same bug number embedded in the branch name either way.
* **Implemented (`checks._is_merge_proposal`, `checks.py`):**
  1. Primary: `"merge" in source_git_path.lower()` (case-insensitive substring, free).
  2. Fallback (only when (1) doesn't match, costs one extra API call): `lp_obj.bugs` — merge MP if any linked bug's title matches `^(please\s+)?merge\b`. Catches merge MPs that don't follow the branch-naming convention.
  3. Neither signal → not a merge → `ubuntu/devel`/`ubuntu/<series>` is legitimate, `check_target_branch` returns `False` (no bounce). This is the fix for #507686-style false positives.
  4. Merge MP confirmed, target isn't `debian/*` → bounce (unchanged comment/status-change path).
* **(a) not implemented:** the changelog-text signal wasn't needed once (b) proved 100% accurate on live data; kept as a documented fallback option if (b)/(d) ever prove insufficient, not built speculatively.
* **Sid vs. experimental (implemented 2026-07-03, `checks._debian_target_suite`):** once a merge MP is confirmed mistargeted, the bounce comment now names the specific branch rather than a generic "either one":
  1. **Diff-context (primary, no extra I/O beyond the diff fetch itself):** confirmed live against `preview_diff.diff_text` for both #507686 and the real sudo merge #506104 (with the bot's authenticated session — the earlier 401 was specific to an *anonymous* session; `preview_diff.diff_text` needs `launchpad.View`, which any logged-in session, including the bot's, has). A merge prepends the new Ubuntu changelog entry to the top of `debian/changelog`; the first *context* line just below the added block is the header of the Debian entry the merge is based on — same version modulo the trailing `ubuntuN`, and its suite (unstable/experimental) is exactly the suite to target. `checks._changelog_diff_lines` isolates the `debian/changelog` hunk from the raw diff text; `_debian_target_suite` walks it for the first post-added-block context line matching a changelog-header regex.
  2. **archive_lookup fallback (only if (1) is inconclusive):** derives the Debian version from the proposed Ubuntu version — read from the diff's own added changelog header, not re-fetched — strips the trailing `ubuntuN`, and checks which of `unstable`/`experimental` holds *exactly* that version via `archive_lookup.debian_versions(pkg)` (package name parsed from the MP's own URL, `.../+source/<pkg>/+git/...`). Ambiguous (both/neither match) → `None`, same as diff-context failing.
  3. Neither resolves → falls back to the original generic phrasing ("`debian/sid` (or `debian/experimental`, matching the Debian suite you uploaded to)"). Never guesses.
  4. No live example to validate the full bounce-with-precise-suite path against: every merge MP in the live queue is already correctly targeted (see the #507686/#506104 checks above), so this specific combination (merge + mistargeted + suite resolvable) only exists in synthetic tests, built from the real diff shapes captured from #506104/#507686.
* **Fail-safe stance (unchanged, and extended to the new merge-detection and suite-detection heuristics):** only bounce when the MP is positively identified as a merge **and** the target clearly mismatches; only name a specific suite when it's positively resolvable, otherwise fall back to the generic phrasing rather than guess. A false-negative (missed bounce, or generic instead of specific phrasing) is safe; a false-positive isn't.
* **Explicitly out of scope for this check:** SRU is a bigger case than just target-branch — an SRU also needs a bug with a valid SRU template and to be fixed in newer series too (no regression on release upgrade), etc. Deferred, see #19-style backlog entry when that gets designed.
* **Tests:** `tests/test_mp_checks.py` — merge MP mistargeted (bounced), fix MP on `ubuntu/devel` (not bounced, the regression case), SRU-shaped MP on `ubuntu/<series>` (not bounced), merge detected via linked-bug-title fallback, unrelated bug title doesn't trigger a bounce, `_is_merge_proposal` fails safe (returns not-a-merge) when `lp_obj.bugs` raises, `_debian_target_suite` from diff-context (both suites), from the archive_lookup fallback, ambiguous-archive-lookup → `None`, nothing-resolvable → `None`, and the bounce comment reflecting a resolved vs. generic suite phrase. `tests/fakes.py` gained `FakeHostedFile` (stands in for `HostedFile.open().read()`) and `FakeDiff(diff_text=...)`.

## 24. `--verbose` Decision-Step Logging (DONE)
**Date:** 2026-07-02
* **Problem:** the bot's output only ever showed the action taken when a check *fired* (e.g. "incorrectly targets ubuntu/devel..."); when a check silently returned `False`, nothing was printed. Debugging why check_target_branch fired wrongly for #507686 required re-deriving the logic path by hand instead of reading it off a run.
* **Decision:** standard-library `logging`, not a bespoke flag threaded through every function. Each module (`checks.py`, `llm_reviewer.py`, `main.py`) gets a module-level `logger = logging.getLogger(__name__)`; every decision branch (both "fired" and "skipped") gets a `logger.debug(...)` call describing what was evaluated and the result. `main.py`'s new `--verbose` flag just calls `logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING, ...)` once at startup — no parameter-passing through the call chain, and existing `print()` calls (the "an action was taken" messages) are untouched and still always shown.
* **Coverage:** `main.triage_url` logs each of the four deterministic checks' fired/skipped result; `checks.py` logs the *why* inside `check_administrative_state` and the new `_is_merge_proposal`/`check_target_branch`; `llm_reviewer.py` logs every branch of `_triage_sync`'s decision tree (delta detected?, already synced?, found in Debian?) and `triage_bug`'s SRU/sync routing decision.
* **Not covered yet:** `llm_reviewer.triage_mp` (still a stub, #4 in `STATUS.md`) and the SRU/sync LLM prompt-and-verdict calls themselves only log via existing `print()`/`WARNING` lines, not new `logger.debug` — revisit if `--verbose` output for those paths turns out to be needed too.

## 21. Archive Lookups Moved off `rmadison`/`distro-info` (DONE)
**Date:** 2026-07-01
* **Decision:** `rmadison.py` (the sync-triage archive-lookup module from #18) is replaced by `archive_lookup.py`, which drops the `rmadison`/`distro-info` CLI dependency entirely:
  - **Ubuntu versions & devel series** (`ubuntu_versions`, `devel_codename`) now come straight from the Launchpad API (`distributions["ubuntu"].current_series`, `archive.getPublishedSources(...)`) via the `lp` object `LLMReviewer` is now constructed with (`main.py` passes `lp_client.lp`) — reuses the bot's already-authenticated launchpadlib session rather than a second (anonymous) login.
  - **Debian versions** (`debian_versions`) now come from `https://qa.debian.org/madison.php?text=on&package=<pkg>[&s=<suites>]` over plain `urllib.request`, instead of shelling out to `rmadison -u debian`. Same madison-format text output (`pkg | version | suite | archs`), so the existing parser (`_parse_madison`, ex-`_parse`) is unchanged.
  - `has_ubuntu_delta`/`is_at_least` (`apt_pkg`-backed) are unchanged.
  - Fixed a latent bug while touching this: madison output keys a requested suite *alias* under its actual codename (e.g. asking for `unstable` gets a result keyed `sid`), so `_triage_sync`'s Debian lookup now takes `next(iter(debian_versions.values()), None)` instead of `debian_versions.get(target_suite)` — it already filtered to exactly one suite, so this doesn't need the key to match what was asked for.
* **Rationale (seb128):** questioned whether `rmadison` was the right source, suggesting Launchpad for Ubuntu and `qa.debian.org/madison.php` for Debian. Confirmed via live queries that madison.php is the *same* madison data `rmadison` itself queries (same freshness, just reachable over HTTP) — not fresher or staler; that staleness turned out to matter (see #22, #23).
* **Net effect:** no local `devscripts`/`distro-info` packages needed anywhere (dev machine or CI); CI's `python3-apt` install is still required (unrelated — `apt_pkg` is the version comparator, not an archive-query tool). Validated against real data (`archive_lookup` functions + `LLMReviewer()._triage_sync`, read-only, no writes) — see the bug used for #18's original validation.

## 22. Debian Publish-Lag Grace Window for Sync Requests (REVERTED — see #23)
**Date:** 2026-07-02
* **Problem:** madison (via #21, or the old `rmadison`, doesn't matter — same underlying archive data) reflects the Debian archive only *after* the publisher runs, which can lag a fresh upload by up to ~6h. Filing a sync request right after uploading to Debian is the normal workflow, not a bogus one — but `_triage_sync`'s 1.b branch would see "not found in Debian" and ask the LLM for a justification the submitter has no way to give (they didn't do anything wrong, the archive just hasn't caught up), leading to an unwarranted bounce.
* **Options considered:** (1) find a faster-updating upload-log source, e.g. `tracker.debian.org/pkg/<pkg>/news/` (shows accepted uploads before the publisher runs); (2) a deterministic age-based grace window using the bug's own creation time. Chose (2) at the time: no new dependency (`bug.date_created` is a field we already get), and it fit the bot's existing fail-safe pattern directly.
* **What was built (now reverted):** `llm_reviewer._DEBIAN_PUBLISH_GRACE = timedelta(hours=6)`; `_triage_sync(title, description, date_created=None)` skipped the LLM-justification check and routed straight to `READY_FOR_HUMAN` when the bug was younger than the grace window and the version wasn't found in Debian.
* **Why reverted:** seb128 checked with Gemini and got a better answer to the *actual* problem (madison's data source, not the bot's tolerance for staleness) — see #23. A live-data source makes the grace window's premise (archive is unavoidably ~6h stale) false, so the workaround is unnecessary complexity once the root cause is fixed instead.

## 23. Debian Versions From the Live FTP-Master `madison` Endpoint (DONE)
**Date:** 2026-07-02
* **Decision:** `archive_lookup.debian_versions` now queries `https://api.ftp-master.debian.org/madison` instead of `https://qa.debian.org/madison.php`. Both are plain-text madison-format endpoints (`_parse_madison` is unchanged), but they read from different backends: `qa.debian.org` (and the `rmadison` CLI's default `debian`/`qa` hosts, and mirrors generally) reflect the archive only *after* the nightly-ish dinstall/publisher run rewrites the public mirror indexes — up to ~6h of lag. `api.ftp-master.debian.org/madison` reads straight from `dak`'s own database (`projectb`), which the FTP-master team updates the instant an upload is accepted — no publisher-run lag at all.
* **Validated live:** queried both endpoints for `delve` right after seb128 flagged that `1.27.0-1` had been uploaded ~20 minutes earlier. `qa.debian.org/madison.php` still showed the previous version (`1.26.1-2`) as the newest in `unstable`; `api.ftp-master.debian.org/madison` already showed `1.27.0-1` in `unstable`. Confirms the lag is real and the fix works.
* **Net effect:** removes the actual problem #22's grace window was working around, so #22 was reverted rather than kept alongside this — no bug filed right after a real Debian upload will spuriously fail the "found in Debian" check anymore, without needing to special-case bug age at all. `_triage_sync` is back to its #18/#21 shape (no `date_created` parameter).
* **Credit:** the specific fix (point `rmadison`/madison lookups at the FTP-master live endpoint instead of the mirror-index-backed default) came from seb128 checking with Gemini; verified independently here against live data before adopting.

## 25. MP Review Votes Replace Direct Status Writes (DONE)
**Date:** 2026-07-03
* **Problem:** every MP-bouncing check (`check_mp_conflicts`, `check_target_branch`, `check_empty_diff`) called `lp_client.set_status(lp_obj, "Needs fixing"/"Merged")`, i.e. `lp_obj.setStatus(status=...)` — writing `queue_status` directly. seb128 confirmed this doesn't work: git-ubuntu MPs don't accept direct `queue_status` writes (a known limitation of the git-ubuntu system, not a bug in this bot). The bot had never actually been run with `--yes`/`--interactive` against a real MP to notice.
* **Decision:** Launchpad's actual mechanism for flagging an MP for attention is a *review vote* attached to a comment (`BranchMergeProposal.createComment(content=..., vote=...)`), not a status write. Confirmed the exact accepted values from the live API's WADL (`vote` param, `IBranchMergeProposal.createComment`): `Approve`, `Needs Fixing`, `Needs Information`, `Abstain`, `Disapprove`, `Needs Resubmitting`.
* **Implemented:** `LPClient.comment(lp_obj, message, vote=None)` — `vote` is passed through to `createComment` for MPs (ignored for bugs, which have no vote concept); dedup/audit logic unchanged, just carries the vote through into the audit `detail` line (`[vote=Needs Fixing] ...`). `LPClient.set_status` is deleted entirely — after this change nothing calls it anywhere in the codebase (it was MP-only in practice despite a generic bug-task fallback path that was never exercised).
* **Call-site changes:** `check_mp_conflicts` and `check_target_branch` now call `lp_client.comment(lp_obj, comment, vote="Needs Fixing")` instead of `comment(...)` + `set_status(..., "Needs fixing")`. `check_empty_diff` (previously set status to `"Merged"`, which has no corresponding vote) now just posts the comment with no vote at all (seb128's call, 2026-07-03: comment-only here, since there's nothing in the vote enum for "this looks merged/landed" — a human still has to close it out manually).
* **Net effect:** the bot's MP-bounce actions actually work now (they'd have silently failed — or been silently swallowed by `set_status`'s broad `except Exception` — every real run until this fix). `write_gate.dot`'s entry-point list should be read as `comment(vote=...) / comment / unsubscribe_sponsors / set_bug_tasks_incomplete` now, not `set_status`.
* **Tests:** `tests/test_write_modes.py` gained direct `LPClient.comment(..., vote=...)` coverage (vote passed through / no vote when omitted); `tests/test_mp_checks.py`'s fake `_LP.comment` now records `(message, vote)` pairs instead of a separate `set_status` call, and assertions check `lp.votes == ["Needs Fixing"]` instead of `lp.statuses`. `tests/fakes.py`'s `FakeMP.createComment` takes a `vote` param and records `created_votes`; `FakeMP.setStatus`/`FakeTriageClient.set_status` were deleted as genuinely dead code (nothing calls them).

## 26. Changelog LP Bug Reference Sanity Check (DONE)
**Date:** 2026-07-03
* **Problem (seb128):** a git-ubuntu changelog entry commonly cites an LP bug, e.g. `(LP: #1234567)`. Nothing checks that bug number is actually real for this package — a copy-paste/typo'd number would ship into the released changelog permanently. Ask: "if the changelog lists a launchpad bug, can we check that the reference is correct? easy check is to verify that the bug is against that package (the bug page can list several packages, it is enough to ensure the package is listed)."
* **Decision:** `checks.check_changelog_bug_reference` (Check 5, after `check_empty_diff`, before the LLM phase). Applies to any MP (not merge-specific, unlike Check 2) with a readable `debian/changelog` diff:
  1. `_source_package_from_mp` (reused from #20) gets the package name.
  2. `_lp_bug_numbers_from_new_changelog_entry` extracts LP bug numbers cited in the *new* entry only (`LP:? *#\d+`, colon optional — real examples use both `(LP: #123)` and `- foo (LP #123)`/`LP#123` forms in "Remaining changes" bullets).
  3. For each cited bug, `lp_client.lp.bugs[number]` is fetched and checked for any task whose `bug_target_name` is exactly the package or starts with `"{package} ("` — matches an Ubuntu, Debian, *or* any other task naming the package, per seb128 ("the bug page can list several packages, it is enough to ensure the package is listed").
  4. Any bug number with no matching task → comment (only the mismatched numbers are listed, not all cited ones) + `vote="Needs Fixing"` (see #25 for why a vote, not a status write). Severity confirmed by seb128 (2026-07-03): treat like the other deterministic bounces, not an FYI-only comment.
* **Fail-safe surface:** no bug reference cited, unreadable diff, undeterminable package, or a per-bug lookup failure (bug not found / no access) → skip that part rather than guess a mismatch. Only warns on a positive, checked mismatch.
* **A real bug found while validating, not built deliberately:** the naive first version scanned *every* `+`-prefixed line in the whole `debian/changelog` diff for bug references. Live-tested against real merge MP #506104 (sudo): the diff for that merge had **1472 of 1697** `debian/changelog` diff lines prefixed `+` — git-ubuntu's merge diff can show most of the file as "added" (git can't produce a small diff against sufficiently diverged history), not a clean top-of-file insert. The naive version picked up `LP: #1915250` from an entry several merges back that has nothing to do with this contribution — a false positive. Fixed by bounding the scan to the *first* changelog stanza only (stop at the second entry-header line seen among the added lines) — this works correctly whether the diff cleanly isolates just the new entry (the common case) or dumps most of the file as "+" (git-ubuntu merges). Regression test: `test_lp_bug_numbers_ignore_older_entries_swept_up_by_a_wholesale_diff`, built from this exact real-world shape.
* **Validated live** against both #507686 (xmltooling fix) and #506104 (sudo merge) post-fix: sudo's four cited bugs (`#2153358`, `#2026888`, `#2111419`, `#2115781`) are all genuinely against `sudo` → no warning (correct: this is the maintainer's own accurate delta documentation). xmltooling's `(LP: #2155031)` → **flagged**, and independently confirmed as a real mismatch: bug #2155031 is titled "xmlsec1: FTBFS with openssl 4.0" with tasks only against `xmlsec1` (a related but different package), not `xmltooling` — very plausibly copy-pasted from a sibling package's FTBFS bug while adapting the same OpenSSL-4.0 fix. Exactly the class of error this check is meant to catch.
* **Tests:** `tests/test_mp_checks.py` — match (no warning, both Ubuntu- and Debian-task cases), mismatch (warns, vote, correct package/bug number in the message), no-bug-cited (skip), lookup-failure (fail-safe skip, not a false mismatch), partial mismatch (only the actually-mismatched number listed), undeterminable package (skip), and the wholesale-diff regression test above.

## 27. Proposed Version vs. Archive Sanity Check (DONE, MPs only)
**Date:** 2026-07-03
* **Problem (seb128):** nothing checked whether the version an MP proposes is actually still ahead of the archive. Two failure modes slip through unnoticed: (a) someone else's upload landed with a higher version while this MP sat in the queue (stale), or (b) an upload with the exact same version already exists — either this MP's own change (already uploaded, just needs closing) or a genuinely different upload that reused the version number (needs a rebase). seb128 also flagged this is wanted for bug-attached patches too, not just MPs, but asked to start with MPs and put the bug/patch case in the backlog (reading a proposed version out of an attachment is a different extraction problem than reading it out of an MP diff).
* **Decision:** `checks.check_stale_version` (Check 6, after `check_changelog_bug_reference`, before the LLM phase). For any MP with a readable `debian/changelog` diff:
  1. `_proposed_changelog_entry` (new helper, shares the same first-stanza-only bound as #26's `_new_changelog_stanza_lines` — refactored into one shared helper both now call) reads the proposed version and the full text of the new top stanza from the diff.
  2. Compare against what's currently published for this package in the *current Ubuntu devel series*, checking `<devel>-proposed` first and falling back to `<devel>` (Release pocket) — per seb128's framing ("what is in $devel-proposed / $devel (use proposed if there is a version there otherwise $devel)"). Not per-target-branch: even a merge MP (which targets `debian/*`, not an Ubuntu series) is compared against devel, since that's where a sponsored upload actually lands. SRU MPs targeting an older series aren't handled correctly by this yet — consistent with SRU being deferred everywhere else in this bot (see #20's `mp-target-branch-rules` note).
  3. `archive_lookup.version_compare` (new; `is_at_least` now built on top of it) does the three-way comparison:
     - proposed newer → nothing to do.
     - proposed older → bounce: "The proposed version is older than the one in the archive and needs to be rebased" + `vote="Needs Fixing"`.
     - proposed equal → fetch the archive publication (`archive_lookup.published_source`, new — `getPublishedSources(..., version=..., status="Published")`) and its changelog text (`archive_lookup.changelog_text`, new — resolves `SourcePackagePublishingHistory.changelogUrl()` then fetches it over plain HTTP), extract its first stanza (`_first_changelog_stanza_text`), and compare content against the proposed entry (`_normalize_changelog_entry` — whitespace-tolerant): matching content → "this change was already uploaded, the MP can be closed" (comment only, no vote, informational like #25's empty-diff case); different content → "an upload with the same version and different content already exists, needs a rebase" + `vote="Needs Fixing"`.
* **Return value deviates from every other check in this module:** since a fired result maps to two different conclusive states (`WAITING_ON_CONTRIBUTOR` for the two "needs fixing" cases, `DONE` for "already uploaded, matching content"), `check_stale_version` returns `"needs_fixing"` / `"done"` / `False` instead of a plain bool, and `main.py`'s Check 6 branches on the string rather than treating any truthy return as one fixed outcome. This is a deliberate, documented exception to the bool-returning convention, not an oversight — kept to a single check rather than splitting into two (which would double the archive/network lookups on every "same version" MP for no benefit). Two more outcomes were added the same day: `"pending"` (see the grace-period bullet below) and `None` (see #28) — both bullets below.
* **Grace period for case 3a (seb128, same day):** git-ubuntu's own importer notices when a merge has landed in the archive and auto-closes the MP itself, but this can take a while. Commenting "this can be closed" immediately risks doing so right as (or just before) Launchpad closes it on its own — noisy and potentially confusing. Fix: in the matching-content (3a) branch, check the publication's `date_published`; if younger than `_RECENT_UPLOAD_GRACE` (24h), return `"pending"` instead of commenting. `main.py` handles `"pending"` by recording a `PENDING_ARCHIVE_IMPORT` status **without** passing `facts=new_facts` to `update_status` — deliberately, since `StateManager.update_status` only touches the stored `facts` column when a caller passes one; omitting it leaves the previous snapshot (or lack of one) untouched, so the top-level facts-unchanged gate can't skip this URL, and every subsequent run retries until either the grace period elapses or `check_administrative_state` (Check 1) catches the MP once Launchpad auto-closes it. Fails safe to *not* deferring (comment as normal) if `date_published` is missing or a comparison raises — never gets stuck refusing to comment forever over an unreadable date. Only applies to 3a: 3b (different content at the same version) always needs a rebase regardless of upload recency, since there's nothing for git-ubuntu's importer to reconcile there. **Live-validated** against real MP #506927 (svxlink) twice on 2026-07-03: first run found the archive publication (53 min old at the time) and correctly returned `"pending"` with no comment; a prior run (before the grace period was implemented) had briefly shown what the premature "already uploaded" comment would have looked like.
* **`changelog_text` fetch: deliberately plain, not routed through the authenticated session.** Considered signing the request via the bot's launchpadlib session instead of raw `urllib.request.urlopen` — traced how launchpadlib itself fetches file content (`HostedFileBuffer` in `lazr.restfulclient/resource.py` calls `hosted_file._root._browser.get(url)`, an authenticated GET against an arbitrary URL, which is what `preview_diff.diff_text.open().read()` uses under the hood elsewhere in this bot). seb128 confirmed the standard tooling pattern for `changelogUrl()` specifically is a plain unauthenticated `urlopen` — it points at a publicly readable librarian file, not a permission-gated one — so the original plain-`urllib` implementation was correct as written; no change made.
* **Live-validated, 2026-07-03**, against real MP #506927 (svxlink): `--dry-run --verbose --force` end to end. Correctly walked through all 6 checks (svxlink's `(LP: #2154883)` reference matched the bug's own task, `2154883` — fix MP, not a merge, so check 2 correctly skipped it) and `check_stale_version` correctly resolved case 3a: proposed `25.05.1-4ubuntu1` == the published `stonking-proposed` version, `changelogUrl()` → `urlopen()` fetched the archive changelog with no auth issue, content matched, and it produced "this change was already uploaded, the MP can be closed" (comment only, no vote — dry-run, nothing actually posted). Confirms the fetch mechanism works against real Launchpad, not just fakes; the "not yet live-validated" caveat below no longer applies.
* **Backlog, not built:** the same comparison for a bug's attached patch (extract the proposed version from the patch's `debian/changelog` hunk instead of an MP diff — see STATUS.md item 10). Also backlog: actually setting the MP's `queue_status` to `Merged` in the 3a ("already uploaded") case instead of just commenting, once it's confirmed whether git-ubuntu MPs' status-write rejection (#25) applies to every status or just the ones this bot had been trying to write — needs live investigation into what the bot's account can actually do, flagged as a `TODO` in `checks.check_stale_version` itself.
* **Tests:** `tests/test_archive_lookup.py` gained `version_compare`, `published_source` (found/not-found/lookup-failure), and `changelog_text` (fetches resolved URL / URL unresolvable / fetch failure) coverage, all against fakes — no real network or Launchpad call. `tests/test_mp_checks.py` gained newer/older/`-proposed`-takes-precedence/matching-content/different-content cases plus lookup-failure/structural-false coverage for every step (devel series unknown, nothing published, lookup failure, publication record missing, changelog unfetchable, diff unreadable) and a non-MP resource type, plus the grace-period deferral cases (recent upload defers; old upload doesn't; the grace period only applies to 3a, not 3b; missing/unparseable `date_published` fails safe to not deferring).

## 28. Lookup Failures Must Not Be Cached as "Nothing to Flag" (DONE)
**Date:** 2026-07-03
* **Problem, found live:** re-running the bot against real MP #506927 (svxlink) hit a genuine network timeout fetching the archive changelog (`archive_lookup.changelog_text`, added in #27) — a transient infrastructure failure, not a real "nothing wrong" result. Before this fix, every check that wraps an external lookup in a fail-safe `try/except` (by design, per this bot's whole philosophy — see #20, #25, #26, #27) returned a plain `False` on *any* failure, indistinguishable from "checked thoroughly, genuinely nothing to flag." Since the pipeline fell through to the LLM phase's `READY_FOR_HUMAN` branch, which unconditionally called `state_manager.update_status(url, ..., facts=new_facts)`, a transient failure got permanently cached: the top-level facts-unchanged gate in `triage_url` would skip re-triaging that URL on every subsequent run until the contributor changed something — meaning a check that failed due to a network blip would never get a second chance to actually run. Flagged by seb128 directly in response to seeing this happen live, generalized proactively ("better earlier than later, we will eventually need to deal with that") beyond just `check_stale_version` to every check with this shape.
* **Decision:** every check that can fail an external lookup now returns three values instead of two, using `None` (not `False`) for "couldn't determine":
  - `False` = definitively checked, nothing to flag. Stable, safe to cache.
  - truthy (`True` / `"needs_fixing"` / `"done"` / `"pending"`) = fired, as before.
  - `None` = an external lookup/fetch raised — genuinely undetermined, not a confirmed clean pass. Retriable, must not be cached.
* **Where this applies, concretely:**
  - `_is_merge_proposal`: the `lp_obj.bugs` fallback call failing now returns `None`, not `False` ("not a merge"). `check_target_branch` propagates it.
  - `check_changelog_bug_reference`: `_lp_bug_numbers_from_new_changelog_entry` returning `None` (diff genuinely unreadable, a fetch failure) is now distinct from returning an empty set (diff read fine, nothing cited — a stable fact, whether because there's no changelog section at all or the entry just doesn't mention a bug). Per-bug lookup failures are tracked separately from confirmed mismatches: a *confirmed* mismatch still fires even if some *other* cited bug's lookup failed (we already have a definite problem to report); zero confirmed mismatches plus at least one lookup failure returns `None` rather than the previous "skip silently."
  - `check_stale_version`: every archive/diff lookup failure (diff unreadable, devel series lookup failed, `ubuntu_versions`/`published_source`/`changelog_text` failed) now returns `None`. Structural non-applicability (URL doesn't parse to a package, diff read fine but has no changelog section or an unparseable header, genuinely nothing published yet for this package/series) still returns `False`.
  - The shared diff-reading helpers (`_changelog_diff_lines`, `_new_changelog_stanza_lines`, `_proposed_changelog_entry`) had to adopt the same None(=unreadable)/False(=readable-but-empty) split internally so callers three levels up could tell the difference without re-deriving it. `_changelog_diff_lines`'s "no debian/changelog section" fallthrough changed from `None` to `False` for this reason — a small breaking change to a private helper's contract, not to any public check's behavior.
* **`main.py`:** `triage_url` now tracks an `inconclusive` flag, set whenever any of the 6 checks returns `None` (checked via `is None`, so `None` and `False` are never conflated even though both are falsy for the existing `if fired:` dispatch — no changes needed to that half of the logic). All three LLM-phase terminal branches (`SYNCED`, `INCOMPLETE`, `READY_FOR_HUMAN`) now pass `facts=None if inconclusive else new_facts` instead of unconditionally `facts=new_facts`. `SYNCED`/`INCOMPLETE` are bug-only outcomes and none of the bug-facing checks (only `check_administrative_state` applies to bugs, and it has no external-lookup surface) can currently produce `None`, so this is future-proofing for those two branches rather than fixing an active bug there — but `READY_FOR_HUMAN` is reachable by MPs today and this is exactly the path that was silently swallowing the svxlink-style timeout.
* **Follow-up, same day, now DONE:** `check_mp_conflicts` and `check_empty_diff` read `preview_diff` attributes with no `try/except` at all — a lazily-fetched attribute access (first touch of `.preview_diff` on a real launchpadlib object) could itself raise on a network failure, and that would propagate all the way out of `triage_url` uncaught, likely killing an entire `--all` run mid-queue. This is a different problem from the rest of #28 (crash-safety, not cache-correctness), initially left as a backlog item, then fixed right after: both functions now wrap the `preview_diff` fetch and its `conflicts`/`diff_lines_count` attribute reads in a `try/except`, returning `None` on any exception (same convention as everywhere else in this module) instead of letting it propagate. `main.py`'s Check 3/4 dispatch already handled `None` uniformly (it was added defensively for all 6 checks when #28 was built, even though checks 1/3/4 couldn't produce `None` at the time), so no `main.py` change was needed here. `check_empty_diff` previously had no dedicated unit tests at all; picked up basic True/False coverage alongside the new None-on-failure test while touching it.
* **Tests:** `tests/test_mp_checks.py` — `_is_merge_proposal`/`check_target_branch` return `None` when the bugs fallback raises (renamed from a "fails safe to False" test to reflect the new expectation); `check_changelog_bug_reference` returns `None` on diff-unreadable and on every-cited-bug-lookup-failing, but still fires on a confirmed mismatch even with a co-occurring lookup failure; `check_stale_version` returns `None` (not `False`) for every lookup-failure branch, with new structural-`False` tests added specifically to prove the distinction survives (nothing published yet — a `{}` result, not a lookup failure; diff readable but touches only `debian/control`). `tests/test_state_facts.py` gained an end-to-end test, `test_inconclusive_check_does_not_persist_facts_so_next_run_retries`, that runs `main.triage_url` twice against the same inconclusive MP and asserts (via captured stdout) that the second run actually re-executes the full pipeline rather than being silently skipped — proving the fix at the integration level, not just unit-testing the three-value return contract in isolation.

## 29. Warn Upfront When `opencode` Isn't Installed (DONE)
**Date:** 2026-07-03
* **Problem, found live:** seb128 moved the bot into a container to keep the host system clean and hadn't installed `opencode` there yet — and was surprised nothing complained loudly. `llm_reviewer._query_llm` already caught `FileNotFoundError` and printed `WARNING: 'opencode' command not found...` (#9's fail-safe-to-human design meant this was never a crash), but that warning only appears once triage reaches the LLM phase for an SRU/sync-shaped bug, buried per-item in a long `--all` run's output — easy to miss entirely if the queue's first several items don't happen to need the LLM phase, and even when visible it reads like a per-item hiccup, not "the LLM phase is disabled for this entire run."
* **Decision:** `main()` now checks `shutil.which("opencode")` once at startup, before authenticating to Launchpad, and prints one prominent, unmissable warning if it's absent: LLM review is disabled, every item reaching that phase fails safe to `READY_FOR_HUMAN` (never a real qualitative check), and the bot is running in degraded (checks-only) mode until `opencode` is installed/configured. The existing per-call warning in `llm_reviewer._query_llm` is unchanged — still useful in `--verbose`/debugging — this is additive, not a replacement.
* **Rationale:** the fail-safe behavior itself (never crash, never silently pass — fall through to human review) was already correct per #9; the gap was purely *visibility*. A user should know immediately, not partway through a long queue scan, that an entire review phase is offline.
* **Net effect:** deterministic checks (1–6) are entirely unaffected — they have no `opencode` dependency and keep working exactly as before, so the bot is still useful (and correctly conservative) with `opencode` missing. This warning exists so that fact is obvious, not just true.

## 30. A Permanently-Missing `preview_diff` Must Not Loop Forever (DONE)
**Date:** 2026-07-03
* **Problem, found live:** the first real `--interactive` prep run flagged MP #503471 (plymouth) as `inconclusive` (see #28). Investigating with `--verbose` showed `lp_obj.preview_diff` was cleanly `None` — not an exception, Launchpad genuinely has no diff for this MP — and the MP was created **~3 months** earlier (`date_created` 2026-04-10, checked live 2026-07-03). seb128 confirmed diff generation normally isn't slow (the human-facing yellow "Launchpad is generating the diff" box on the MP page clears within minutes), so this is a stuck/failed Launchpad job that was never retried, not a transient state.
* **Two separate bugs this uncovered:**
  1. `check_mp_conflicts`/`check_empty_diff` treated a cleanly-`None` `preview_diff` as "no conflicts"/"not empty" (`False`, silently cached as clean) — wrong, since there's no data to have checked at all.
  2. `_changelog_diff_lines` (used by checks 5/6) correctly returned `None` for the same condition, but with *no* age awareness, that's `None` **forever** for an MP like this — `inconclusive` stays `True` on every run indefinitely, re-invoking the LLM phase pointlessly on every `--all` pass (now a real `opencode` call, not just a skipped one, since #29).
* **Decision:** new `checks._diff_missing_is_still_generating(lp_obj)`, checked wherever `preview_diff` is cleanly `None` (`check_mp_conflicts`, `check_empty_diff`, `_changelog_diff_lines`): compares `lp_obj.date_created` against `_MISSING_DIFF_GRACE = timedelta(hours=1)`. Within the grace period → `None` (retriable, matches the existing "still generating" assumption). Past it → `False`, same bucket as "diff exists but has no debian/changelog section" / "no conflicts" / "not empty" — a stable, cacheable fact, not a lookup failure. Missing/unparseable `date_created` fails safe to "still generating" (`True`/`None`), the more conservative assumption, mirroring `check_stale_version`'s `date_published` grace-period handling (#27).
* **Why caching a permanently-missing diff as `False` is safe:** `facts.build_facts` already fingerprints `diff_id` (`preview_diff.self_link`), `diff_lines_count`, and `has_conflicts`, all `None`/`False` when `preview_diff` is `None`. If Launchpad ever does generate a real diff later, those fields change, the top-level facts-unchanged gate in `triage_url` detects it, and the MP gets properly re-triaged with real diff data — the same mechanism that already makes the whole facts-based re-triage design (#10) safe.
* **Live-validated, 2026-07-03:** before the fix, MP #503471 triaged as `inconclusive` on every run. After: `check_mp_conflicts`, `check_empty_diff`, `check_changelog_bug_reference`, and `check_stale_version` all resolve to `False` consistently, reaches `READY_FOR_HUMAN`, and (unlike before) persists cacheable facts — confirmed via a real `--dry-run --verbose --force` run against the live MP.
* **A real regression caught before shipping, not by the unit suite:** to stop the WARNING printing once per affected check (up to 4× per stuck MP per run), `_diff_missing_is_still_generating` was briefly wrapped in `functools.lru_cache`, keyed on `lp_obj` identity. This crashed immediately against the *real* MP (`TypeError: unhashable type: 'Entry'` — launchpadlib's `Entry` objects aren't hashable) but every one of the 150 unit tests still passed, because `tests/fakes.py`'s `FakeMP` is a plain object with default (hashable) identity — another concrete case of this project's running theme (#16, #20 §validation, #26, #27, #28) that fakes can silently diverge from real API object behavior, and only a live run catches it. Reverted rather than fixed with an `id(lp_obj)`-keyed dict, since `id()` reuse after garbage collection across a long `--all` run could cause an incorrect cache hit for an unrelated object — not worth the risk for a purely cosmetic dedup. Left as a documented, low-priority backlog note in the function's own docstring; the repeated print is harmless.
* **Backlog, explicitly not built (seb128's idea, worth doing later):** a "notify service maintainer" path — post to a Matrix (public) or Mattermost (private) channel when the bot hits a Launchpad-side problem a *contributor* can't fix (a stuck diff generation like this one; also a natural fit for #25's git-ubuntu `queue_status`-write rejection, so infra-capable people learn about permission/API problems without it ever reaching or confusing the contributor). Deliberately not built now — needs a new notification backend/API token, out of scope for this session. `_diff_missing_is_still_generating`'s existing `print(...)` is the natural spot to eventually route into it.
* **Tests:** `tests/fakes.py`'s `FakeMP` gained `date_created` and `no_diff` constructor params (the latter forces a genuinely-`None` `preview_diff`, distinct from the default-`FakeDiff` behavior of leaving `diff` unset). `tests/test_mp_checks.py` gained: missing-diff-but-fresh-MP → `None` and missing-diff-past-grace → `False` for both `check_mp_conflicts` and `check_empty_diff`; missing `date_created` fails safe to "still generating"; the same past-grace → `False` propagation through `check_changelog_bug_reference` and `check_stale_version` (via `_changelog_diff_lines`).

## 31. Aggregated Findings Model: `closing` / `incomplete` / `question` (DONE -- implemented 2026-07-06, see #44)
**Date:** 2026-07-03
* **Problem:** `triage_url`'s dispatcher is strict first-fire-wins — the moment any check fires, it posts its own comment/vote and returns, so later checks in the list never run *this* pass. An MP with two simultaneous problems (say, a bad changelog bug reference **and** a stale version) only ever hears about the first one; the contributor fixes it, waits for the next bot run (or worse, the next human sponsor pass, which can be a week+ away per seb128), and only then learns about the second. Also, deterministic-check bounces and the LLM phase's own verdict currently post as separate comments, which reads as two unrelated bots talking instead of one coherent review.
* **Decision (seb128):** every check outcome now has one of three severity tiers — named `closing`/`incomplete`/`question` specifically to avoid colliding with the pre-existing, unrelated `inconclusive` (a check returned `None`, a lookup failed — see #28, [[check-lookup-failure-vs-nothing-to-flag]]). A naming collision here was caught and avoided during design, not after.
  - **`closing`** — the item is already resolved; no review is needed. Still short-circuits exactly as today: further checks don't run, and the comment is a terse, situation-specific message (not the shared template below). Current members: `check_administrative_state`, `check_empty_diff`, `check_stale_version`'s `done` outcome, and (once folded in) the LLM phase's `SYNCED` outcome.
  - **`incomplete`** — a hard requirement; the contributor must act before this can be sponsored. Unlike today, checks in this tier no longer stop the pipeline on first fire — every remaining check still runs, so all simultaneous `incomplete` findings surface in the same pass. Current members: `check_target_branch`, `check_mp_conflicts`, `check_changelog_bug_reference`, `check_stale_version`'s `needs_fixing` outcome, and (once folded in) the LLM phase's `INCOMPLETE` outcome.
  - **`question`** — non-blocking, advisory. Never changes status/vote and never stops the pipeline; the run proceeds exactly as if it hadn't fired. No existing check produces this tier yet — it's reserved for future soft findings (an SRU-rule nitpick, an LLM-noticed style issue that isn't a blocker) so they don't have to be forced into `incomplete` just because that was previously the only bounce tier available.
  - **Priority for the one status/vote a run ends with:** `closing` > `incomplete` > `question` — only the highest tier present drives the outcome, but lower tiers still contribute their message text to the comment.
* **One templated comment, not one per check.** Intro line, posted once regardless of which sections follow: *"Thanks for your contribution! The automated review spotted the following points:"* Then up to two sections, each omitted entirely if it has no findings:
  - **"Needs fixing before this can be sponsored:"** — bullet list of every fired `incomplete` finding's message.
  - **"Nice to have (non-blocking):"** — bullet list of every fired `question` finding's message, e.g. *"None of these block the upload, but you may want to address them now — before a sponsor reviews this, or in a future contribution."*
  A run with zero findings in either tier posts no comment at all, same as today's silent `READY_FOR_HUMAN` (no "all clear!" noise on every clean item). `closing` outcomes never reach this template — they keep their own terse message.
* **LLM phase folds into the same pool, not a separate write path.** `llm_reviewer.triage_bug`/`triage_mp` stop returning a ready-to-post `(status, comment)` pair to write directly; instead they contribute findings (tier + message) into the same collection the deterministic checks feed, and the render step described above is the *only* place a comment actually gets built. `SYNCED` stays `closing`-tier and bypasses the template, same as the deterministic closing checks — it's "already resolved," not "here's feedback." The LLM is explicitly allowed to emit `question`-tier findings, not only `incomplete` — a technically-acceptable-but-improvable SRU justification shouldn't have to be forced into a hard blocker just because that used to be the only option.
* **Vote mapping (per #25, unchanged in kind):** `closing` → no vote, or the existing situation-specific handling (`check_empty_diff` already has no vote, nothing in the enum fits "looks merged"). `incomplete` → `vote="Needs Fixing"` on the one aggregated comment, regardless of how many `incomplete` findings contributed to it. `question`-only → no vote; a question never blocks, so there's nothing for a review vote to signal.
* **Interactive mode UX:** explicitly deferred — seb128: "let's talk as needed before moving to next steps." Working assumption during design was a single `[y/N]` approving the whole aggregated comment (not one prompt per finding, since the reviewer is approving one coherent verdict, not auditing sub-rules independently), but this isn't locked in; revisit when actually building the write path.
* **Addendum: `inconclusive` must gate posting the aggregated comment, not just facts persistence (seb128).** Spotted while live-validating #33's timeout work: today's per-check bounce comments are self-contained ("your version is stale, please rebase") and never claim to be a complete review, so an inconclusive sibling check just means reduced coverage for that pass, not wrong content. That stops being true once #31 ships — the whole point of the aggregated comment is that a contributor can treat it as *the* complete list of what to fix this round. If one contributing check timed out while others fired normally, posting the aggregate as-is implicitly claims a completeness it doesn't have: the contributor fixes what's listed, then next run turns up something the bot could have caught this time but didn't, because of an unlucky lookup failure — worse than staying silent, since it *looks* authoritative. Rule: a pass with any `None` (inconclusive) result must not post the `incomplete`/`question` aggregate at all — same "don't cache, retry next run" treatment `inconclusive` already gets for facts persistence (#28), now extended to gate the write itself, not just what gets cached about it. `closing` is unaffected — it short-circuits on its own terse, situation-specific message before other checks even run, so it's never a partial aggregate in the first place.
* **Status: DESIGNED only, not implemented.** This is a genuine refactor of every check's return contract (bool/three-value → tier + message findings) and the `main.py` dispatcher, plus the `llm_reviewer` integration — foundational enough (same shape as #10, #20) to record the design before writing code, per this project's usual practice.

## 32. Per-Check Timing, and `print()` → `logging` Throughout (DONE)
**Date:** 2026-07-03
* **Problem 1 — no visibility into where a triage run's time goes.** An earlier partial `--all --dry-run` scan averaged ~57s/item, but that was a guess (see [[interactive-run-resume-point]]'s "unresolved side question") with no real per-step data to back it up.
* **Fix:** `triage_url` now wraps its actual body in `_triage_url`, called from a thin `try/finally` in `triage_url` itself so a `[timing] TOTAL for <url>: Xs` line logs regardless of which of the many return paths fired. Inside, a `checkpoint(label)` closure (`time.monotonic()` deltas, `logger.debug`) is called after `load_url`, `build_facts`, `get_facts`, each of the 6 deterministic checks, and the LLM phase — so `--verbose` now shows exactly how long each step took, not just what it decided.
* **Live-validated against MP #507686 (xmltooling, `~ravi-sharma`):** total 7.5s for a single item, dominated by two checks that do live external lookups — `check_stale_version` (3.67s: archive/madison version query) and `check_changelog_bug_reference` (1.41s: linked-bug fetch). Nothing pathological — this is network latency serialized across 6 checks, not a stuck/hanging check. Confirms the ~57s/item average from the unresolved side question was plausible and not a red flag, though a real `--all` run's per-item number will vary with which checks a given item actually reaches.
* **Problem 2, found while reading that first verbose capture:** the `[verbose]` (via `logging`, → stderr) and plain `print()` (→ stdout) lines interleaved out of true execution order in captured/piped output (e.g. "Authenticating to Launchpad..." printed *after* several checks' timing lines, despite running first) — an artifact of stdout/stderr being separately buffered streams, not a real ordering bug, but confusing to read.
* **Decision:** route every `print()` in `main.py`, `checks.py`, `llm_reviewer.py`, `launchpad_client.py`, and `archive_lookup.py` (59 call sites) through `logging` instead — `logger.info(...)` for narration that was always shown, `logger.warning(...)` for failure/degraded-mode messages that used to be hand-prefixed `"WARNING: ..."` strings. `launchpad_client.py` and `archive_lookup.py` didn't have a module logger yet; added one to each (matching the existing `main.py`/`checks.py`/`llm_reviewer.py` pattern). `main()`'s `logging.basicConfig` level changed from `WARNING` (verbose-only) to `INFO` default / `DEBUG` under `--verbose`, so today's always-visible narration stays visible without `--verbose`; the `[verbose] <module>: ...` prefix is now conditional on `--verbose` too, so default output still reads exactly like the old bare `print()` output. Net effect: one stream, correctly ordered, with the same default visibility as before.
* **`--log`/`--logdir` considered, deliberately not added.** Once everything is `logging`-based this is a small addition later (another `Handler` on the root logger) rather than a design decision — holding off until there's an actual need (e.g. `--all` running unattended via cron and wanting persisted logs beyond `audit.jsonl`).
* **Test fallout:** `tests/test_state_facts.py`'s `test_inconclusive_check_does_not_persist_facts_so_next_run_retries` asserted on `capsys`-captured stdout text ("Skipping (nothing to do)" / "Moving to LLM review"); switched to `caplog` (`caplog.at_level(logging.INFO)`, asserting on `caplog.text`) since those messages now go through `logging`, not `print`. No other test depended on captured print output. All 150 tests pass.

## 33. Launchpad Session Timeout + Fail-Safe Per-Item/Login Error Handling (DONE)
**Date:** 2026-07-03
* **Problem, found live:** the #32 timing work's first real `--all --dry-run --verbose` run against the live queue sat for **1h33m wall-clock** with the log silent for the last 27+ minutes, stuck mid-`check_stale_version` on item 45/90. `ss` showed one idle `ESTABLISHED` TCP connection to Launchpad's API — the process was genuinely parked waiting on a response that would never come, not merely slow. Root cause: `launchpad_client.LPClient` calls `Launchpad.login_with(...)` with no `timeout=`, so every launchpadlib call (this session is reused for the whole run) waits forever by default. `archive_lookup.py`'s two raw `urllib` calls already pass `timeout=15`, but the far more frequently used launchpadlib path had no equivalent.
* **Fix 1 — bound the session:** new `_LP_TIMEOUT_SECONDS = 30`, passed as `Launchpad.login_with(..., timeout=_LP_TIMEOUT_SECONDS)`. Traced (not guessed) what this actually does: it becomes a raw `socket.settimeout(30)` on the underlying `httplib2` connection (`RestfulHttp` subclasses `httplib2.Http`, which passes `timeout` straight to the socket). On expiry this raises a bare `TimeoutError`/`socket.timeout` — not one of `lazr.restfulclient.errors`' HTTP-error classes, since those model real HTTP responses, not connection failures. Confirmed no retry logic exists anywhere in `httplib2`/`lazr.restfulclient`/`launchpadlib` for this exception (read `Browser._request_and_retry`, `Http._conn_request`, `Http.request`'s exception handler directly — all either re-raise immediately or only retry on `502`/`503` HTTP *responses*, never on a socket timeout).
* **Important caveat, also confirmed live, not assumed:** `socket.settimeout(N)` bounds *each individual blocking call* (connect/send/each `recv`), not the request as a whole. A slow-trickling response or a redirect hop (Launchpad commonly serves hosted files like a diff via a redirect to `launchpadlibrarian.net` — a second sequential request with its own fresh allowance) can each individually stay under 30s while the operation as a whole takes several multiples of it. Live-validated in the #33 clean `--all` run itself: `check_changelog_bug_reference` on one item took 102.52s, `check_stale_version` on another took 165.29s — both well past "30s" but each explainable as ~3 individual near-the-limit reads/hops rather than one call exceeding the bound. `_LP_TIMEOUT_SECONDS` is therefore a soft per-syscall guard against the *original* problem (an indefinitely stuck connection), not a hard per-check wall-clock ceiling. A true hard deadline would need out-of-band cancellation (e.g. a worker thread abandoned at a deadline, since Python has no clean way to force-kill a blocked syscall) — considered and deliberately not built; the existing fail-safe (`None`/retriable, see #28) already produces a correct outcome once a call does eventually fail, just not always a fast one.
* **Fix 2 — per-item catch-all in `main.triage_url`:** several launchpadlib attribute reads have no `try/except` of their own (`facts.build_facts`'s `resource_type_link`/`preview_diff`/`description`/`tags`/`bug_tasks`; `checks.check_administrative_state`'s `queue_status` and `_relevant_ubuntu_tasks`'s `bug_tasks`/`task.status`; `checks.check_target_branch`'s `target_git_path`) — unlike the lookups in `archive_lookup.py`, which already fail safe internally (§27/§28). Once a timeout bound existed, a stall in any of these would raise straight out of `_triage_url`, propagate through `process_queue`'s loop, and abort the entire `--all` run at that item — silently skipping every later queue item for the rest of that run. `triage_url` (already split into a thin wrapper + `_triage_url` for #32's timing) now also wraps the call in `except Exception: logger.exception(...); return None` — full traceback logged (nothing hidden for debugging), but the run continues to the next item. Nothing gets persisted for a caught failure, so the URL is retried from scratch next run, consistent with every other retriable-failure path in this codebase.
* **Fix 3, found live during testing, not anticipated in the original design:** the per-item catch-all does **not** cover `LPClient(...)` construction in `main()` — that runs once at startup, before any `triage_url` call. Confirmed live by temporarily hacking `_LP_TIMEOUT_SECONDS` to 1 and clearing the local launchpadlib WADL cache (`SPONSORING_BOT_LP_CACHE`) to force a genuine network round-trip instead of a cached hit: the process died with a 60-line raw `TimeoutError` traceback and exit code 1, entirely outside any of this bot's own logging. Fixed by wrapping the `LPClient(...)` call in `main()` in its own try/except: `logger.error("Failed to authenticate to Launchpad: %s", e)` then `sys.exit(1)` — same non-zero exit for cron/monitoring to notice, but one clean line instead of a raw traceback. Re-verified live with the same forced-timeout setup: clean single-line error, `EXIT_CODE=1`. There is no per-item fallback possible here (no session, nothing this run can do), so exiting is correct — unlike the per-item case, there is no "next item" to move on to.
* **Live-validated end to end, a full `--all --dry-run --verbose` run against the real queue (90 items) after all three fixes:** exit code 0, all 90 items completed, zero unexpected errors, zero hangs. Total ~23.1 min wall-clock (sum of sequential per-item times), median item 8.84s, mean 15.41s (skewed by a handful of slow items — `check_stale_version` and `check_changelog_bug_reference` alone account for ~60% of total run time across all 90 items, consistent with #32's single-item finding that these two live-lookup checks dominate cost). Slowest single item: 269.62s (`rust-sequoia-sqv` #502068) — traced to `check_changelog_bug_reference` and `check_stale_version` **each independently re-fetching the same MP diff content from scratch** (no memoization between checks within one `triage_url` call — see the backlog note below) and each separately hitting the slow-trickle/redirect soft-timeout behavior described above. No item in this run got stuck the way item 45 did in the pre-fix run; every item that hit a real Launchpad problem failed safe (`None`, logged, retried next run) and the run kept moving.
* **Outcome breakdown from the same clean run (not just timing — what the triage actually found), worth recording since this is the first full-queue pass with all fail-safes in place:** 90 items = 50 MPs + 40 bugs (7 of the 40 had no Ubuntu task the admin check could match, falling straight through to human review). Deterministic checks 1–6 fired: `check_stale_version` 28× (23 `needs_fixing`/stale, 4 `done`/already-uploaded, 1 duplicate-version), `check_mp_conflicts` 4× (clustered in ROCm/HIP packages — `firmware-sof`, `hipcub`, `hiprand`, `hipblas` — real conflicts, not the old `has_conflicts`-vs-`preview_diff.conflicts` false-positive bug from #16), `check_administrative_state` 2× (bug already resolved). **Zero** `check_target_branch` wrong-target bounces and **zero** `check_changelog_bug_reference` mismatches this run — the first is a good sign #20's merge/fix/SRU classification isn't over-bouncing plain fixes anymore (the bug #20 exists to fix), the second is either genuinely clean data or just this run's luck, one pass isn't enough to call a trend. 56 items reached the LLM phase (all 6 checks clean): 53 `READY_FOR_HUMAN`, 3 `INCOMPLETE` (bugs 2139024, 2148318, 2144629 — inadequate SRU template). Of the 38 bugs `triage_bug` classified: 20 SRU, 1 sync request, 17 neither. 2 items were `inconclusive` — one of them, `google-osconfig-agent` MP #504883, is a live real-world instance of exactly the scenario #31's addendum exists for: an earlier check failed to determine its result on that item, *and* `check_stale_version` still fired and posted its own bounce independently afterward. Harmless today (bounce comments are self-contained, per the addendum's reasoning) but concretely confirms the addendum isn't a hypothetical.
* **A red herring during this investigation, worth recording so it isn't re-chased later:** an earlier `--all` run (before this one) showed 77/90 items failing with `sqlite3.OperationalError: no such table: requests`. Initially looked like it might be related to the parallel single-URL timeout experiments run alongside it. Root-caused precisely: those experiments were harmless (`StateManager.__init__`'s `CREATE TABLE IF NOT EXISTS` is idempotent even under concurrent access) — the actual cause was running `rm -f state.db` as a "cleanup" step while that `--all` run was still active in the background. `StateManager` opens a fresh `sqlite3.connect(path)` per call rather than holding one connection open, so the next call after deletion silently created a brand-new, schema-less file at that path. Confirms Fix 2 works well even for a completely unrelated failure mode (data loss under an active run, not a network timeout): the affected items still ran their full check + LLM pipeline correctly and only failed at the final persist step, caught cleanly by the same catch-all.
* **Backlog, not built (seb128, considered and explicitly deferred):**
  - In-process retry (e.g. 3 attempts with backoff) for a check that hits `None`. Deliberately rejected: today's failures are slow *degrading* struggles (100s+), not fast clean timeouts, so an immediate retry risks hammering an already-struggling endpoint and multiplying one slow item into several times slower — worse on exactly the days it matters. The existing "retry via next cron run" is free, already correct, and gives Launchpad real recovery time a same-process retry wouldn't.
  - Per-item diff-content memoization (the redundant-fetch cause of the 269.62s outlier above): `_changelog_diff_lines` is called independently from `check_target_branch` (via `_debian_target_suite`, bounce-message path only), `check_changelog_bug_reference`, and `check_stale_version`, with no caching. Under today's dispatcher, only checks 5 and 6 ever co-occur in one pass (check 2 short-circuits on fire), so the real overlap is just those two. Fix considered: a lazy, per-item cache closure created fresh in `_triage_url` (not `functools.lru_cache` keyed on `lp_obj` — already tried and reverted in #30, real launchpadlib `Entry` objects aren't hashable; a closure avoids hashing/keying `lp_obj` at all). Open question resolved during design-only discussion: a cached failure (`None`) should be reused too, not just cached successes — otherwise the second caller re-attempts independently and reintroduces the exact compounding this would fix. Not implemented; a real signature change across several `checks.py` functions plus `_triage_url`, deferred as "interesting but not needed right now."
* **See also:** the #31 addendum above (`inconclusive` must gate the aggregated comment) was prompted directly by this investigation.

## 34. First Real `--interactive` Write, End to End (DONE)
**Date:** 2026-07-04
* **What ran:** `python3 main.py --verbose --interactive --url <MP #507575, grub2, ~sharkcnnnnnn>`. All 6 deterministic checks ran; `check_stale_version` found the proposed version (`2.14-2ubuntu3`) already published in the archive with different content, hit the `[y/N]` gate with the real comment text shown up front, seb128 approved (`y`), and `launchpad_client` posted the comment + `vote="Needs Fixing"` for real.
* **Verified, not just trusted:** `audit.jsonl`'s new entry shows `"outcome": "performed"` against the correct MP URL, and seb128 independently confirmed the comment actually landed on the MP on Launchpad itself. This is the first real write this bot has ever made outside a smoke test — closes out STATUS.md item 3, open since the 2026-06-29 hardening pass.
* **Incidental finding on the way there, not a bot bug:** getting auth working in the fresh container this was run from surfaced that `webbrowser.get()` resolves to a `GenericBrowser` (text-mode, e.g. lynx) in this environment — launchpadlib's first-time OAuth flow faithfully opened that instead of a desktop browser, which read as a confusing "blue text screen" until recognized for what it was. Root-caused via source, not guessed: `Launchpad.login_with` -> `credential_store.load(...)` is a pure file-existence/parse check for the file-based store (no network, no browser) when a valid `credentials_file` is already present; it only falls through to the browser-based authorization engine when that file is missing in the current environment, which was the actual situation (a fresh container without the previously-established token). Confirmed unrelated to any code change this session -- `launchpad_client.py`'s auth call is untouched apart from #33's `timeout=` addition. Workaround: quit the text browser (`:q` in lynx) and open the still-printed authorize URL in a real browser manually; the token then saves normally (`credentials_file` mtime confirmed updated right after).
* **Second real write, same session:** MP #507756 (hiprand, `~igorluppi`, one of the ROCm/HIP conflict cluster from #33's outcome breakdown) — `check_mp_conflicts` fired for real this time (not `check_stale_version`), same `[y/N]` gate, approved, comment + `vote="Needs Fixing"` posted. Confirmed via `audit.jsonl`'s new entry (`outcome: "performed"`, correct MP target). Two different checks now confirmed working end to end through a real write, not just one.

## 35. Suppress Bounces Once a Human Is Already Engaged (DESIGNED, not built)
**Date:** 2026-07-04
* **Problem (seb128, found by manually checking items from a fresh full-queue dry run):** the bot's whole purpose is *early* feedback, before a human sponsor spends time on an item. Today it has no concept of "a human already commented here" at all — it'll happily post its own bounce on an item a sponsor is actively reviewing, which is redundant at best and confusing (two different "reviewers" talking) at worst.
* **Core rule, agreed:** skip posting a finding if a comment from anyone other than the submitter (and not the bot itself) exists on the item. Explicitly **not** restricted to `~ubuntu-dev`/uploader comments — seb128: new/non-core contributors sometimes leave real review feedback too, and that should count just as much as a core-dev comment. (Checked `~/hacking/sponsoring/ubuntu-sponsoring/ubuntu_sponsoring/sponsors_page.py`'s `htmlify_name` for precedent — that script only ever *displays* the last commenter, bold/italic by `~ubuntu-dev` membership + `person_can_upload`; it doesn't filter anything, so there's no existing logic to reuse here, only the comment-fetch pattern.)
* **Must exclude the bot's own account.** Non-negotiable — without this the bot would see its own first bounce comment and permanently skip itself on every later run. `launchpad_client._already_posted` (line 135) already fetches `lp_obj.messages` (bugs) / `lp_obj.all_comments` (MPs) keyed against `self.lp.me.self_link` for the existing comment-dedup logic; this reuses the same fetch and identity check.
* **Other bot/service accounts (git-ubuntu's importer, janitor, etc.) are explicitly deferred, not solved now.** A comment from one of those would count as "human engaged" today (a false negative — the bot goes silent even though no human actually looked), which isn't quite right, but seb128 agreed this is fine to accept for v1 rather than build an exclusion list preemptively. Revisit if it causes real problems in practice.
* **Scope: only suppresses `incomplete`/`question`-tier output, never `closing`-tier.** This is the one correction that came out of discussion, and it matters: seb128 pointed out the common real path to closing an MP is a sponsor commenting "looks good, uploading" *before* the actual upload/close happens. If the human-engaged rule blocked everything unconditionally, an MP could sit forever skipped even after the archive genuinely gets the matching upload, should git-ubuntu's auto-close not fire for some reason (see backlog note below). So the rule only ever suppresses a check's `incomplete`/`question` output; a `closing` outcome always still fires, comments, and acts, regardless of who said what. This maps directly onto #31's tier taxonomy rather than being a separate mechanism:
  - **`closing`, never suppressed:** `check_administrative_state`, `check_empty_diff`, `check_stale_version`'s `done` outcome (this is literally "does what's in the archive match the MP", `checks.py` line ~778 — the `proposed == archive version, content matches` branch).
  - **`incomplete`, suppressible:** `check_target_branch`, `check_mp_conflicts`, `check_changelog_bug_reference`, `check_stale_version`'s `needs_fixing` outcome (both the stale-rebase and duplicate-version cases).
  - Since today's dispatcher is still #31's not-yet-built tiered model, in practice this means: `check_empty_diff` and `check_stale_version` must always run to completion regardless of human engagement (their closing-vs-incomplete split isn't known until they've done the work), and only their *incomplete*-flavored result gets suppressed; `check_target_branch`/`check_mp_conflicts`/`check_changelog_bug_reference` have no closing case at all, so those can bail out early once human-engagement is known, which is a real efficiency win for `check_changelog_bug_reference` specifically (the expensive diff-content fetch).
* **Efficiency/ordering (worked through with seb128 by reading `facts.py`/`checks.py` directly, not guessed):** `check_administrative_state` and `check_mp_conflicts`/`check_empty_diff` cost nothing extra beyond what `build_facts` already fetched (`queue_status`, `bug_tasks`, `preview_diff.conflicts`/`diff_lines_count`); `check_changelog_bug_reference` (diff content + per-bug lookups) and `check_stale_version` (archive + madison lookups, plus a redundant second diff fetch per #33's backlog) are the genuinely expensive ones. The new human-engaged check itself costs one new call (`lp_obj.messages`/`all_comments`, not fetched anywhere else today). Best ordering: `build_facts` → facts-unchanged gate → `check_administrative_state` (cheap, closing, and correctly takes priority — no reason to even ask about comments if the task's administratively done) → the new human-engaged check → remaining checks. This avoids paying for the comments-fetch on the ~2% of items `check_administrative_state` already resolves for free.
* **Since-current-diff scoping, MP side decided, bug side still open.** A comment should only count if made *after* the item's current revision, not ever in the whole thread — otherwise one stale human comment on an old push would silently suppress the bot forever on a completely new, unreviewed push. For MPs: `preview_diff.date_created` (already read for #30's grace-period logic) is a clean anchor — a fresh push generates a new diff with a new timestamp. For bugs there's no equivalent: no diff, and the natural candidate (an attached patch's `date_created`) is blocked by the same lpcli attachment-visibility gap noted in #30 (canonical/lpcli#23/#24). Bugs mostly change via description edits (the SRU/sync template), already fingerprinted by `facts.build_facts`, not repeated pushes — so "since current diff" may not even be the right frame for bugs. **Left open, needs a decision before implementing the bug side** — MPs can proceed without waiting on this.
* **Facts persistence:** a suppressed pass should persist facts, same as a clean outcome — this is a stable, determined state (not a lookup failure), so the existing facts-unchanged gate correctly avoids redundant re-checks next run, and correctly resumes real checking the moment a genuinely new push changes the diff identity.
* **Interaction with the LLM phase:** symmetric treatment — the LLM's `INCOMPLETE` tier is suppressible under the same rule, `SYNCED` (closing) isn't. ~~A suppressed finding still short-circuits the rest of the pipeline exactly as an unsuppressed one would~~ **AMENDED 2026-07-04, see the addendum below — suppressed findings must NOT short-circuit.**
* **Amendment (2026-07-04, seb128 + assistant design review): suppressed findings do not short-circuit.** The original bullet above contradicted the closing-tier exemption: with today's check order, a suppressed `check_mp_conflicts` (check 3) stopping the pipeline means `check_stale_version` (check 6) never runs — so the archive-matches-MP `done`/closing outcome this design specifically protects would be missed, and a human-engaged MP whose upload landed would sit in the queue forever. Worked example: sponsor comments "fix the conflict and I'll sponsor", then uploads the fix themselves and forgets to close the MP; the bot suppresses the conflict bounce (correct) but also never notices the item is done (wrong). Two fixes were considered: reordering the checks so closing-capable ones run first (rejected — the guarantee would live implicitly in call order, which the first added/reordered check silently breaks; making it explicit requires per-check tier metadata, at which point you've built half of #31 anyway), vs. **suppression silences output but never skips evaluation**: when a suppressible finding fires on a human-engaged item, the pipeline keeps running the remaining checks (their suppressible findings silenced too), so closing-capable checks always get their turn. seb128's call, explicitly preferring robust-and-simple over order-dependent: "I prefer a robust and simple code which is a bit slower/hits the service more than something that might go wrong or be complicated to maintain." This converges with #31's keep-evaluating tiered dispatch — **#35 should be implemented on top of #31's machinery, not bolted onto today's first-fire-wins dispatcher.** The efficiency claims earlier in this entry (early bail-out for checks with no closing case) are superseded accordingly.
* **Backlog side-note, swept in (seb128):** when `check_stale_version` finds a version+content match on an `ubuntu/*`-targeted MP (not a Debian merge — doesn't apply there), git-ubuntu's importer should auto-close the MP once it processes the upload. If the 24h grace period (#27) elapses and that hasn't happened, that's a signal something's wrong on git-ubuntu's side, not the contributor's — the same "notify a service maintainer via Matrix/Mattermost" hook already noted as backlog in #30 (stuck diff generation) and relevant to #25 (git-ubuntu rejecting direct status writes). A third concrete trigger for that same not-yet-built notification path, not a new idea.
* **Status: DESIGNED only.** MP-side rule is fully specified; bug-side "since current diff" anchor is an open question to resolve before or during implementation. Not yet touching code.
* **Scope note (seb128):** MPs (git-ubuntu) are the immediate focus, but this is explicitly wanted for bugs too, not an MP-only feature -- the bug-side anchor question above is deferred work still on the roadmap, not a "won't do." The mechanics will differ (no diff/push concept for bugs, per the open question above), but the same underlying rule (don't bounce over an engaged human, closing-tier still always wins) should end up applying to both.

## 36. Facts Persist Only When Writes Actually Took Effect (DONE)
**Date:** 2026-07-04
* **Problem, found in a design review, then confirmed in the live `state.db`:** when a check fired, the *write* was correctly gated by the write mode (`--dry-run`/`[y/N]`/`--yes`), but `main._triage_url` persisted `facts=new_facts` unconditionally on that branch. So a `--dry-run` pass -- the normal validation workflow -- cached every bounce-worthy item as "handled": a later `--interactive`/`--yes` run skipped them all at the facts-unchanged gate, and the bounces would silently never be posted (except via `--force` per URL). The same applied to a declined `[y/N]`, a no-TTY refusal, and an errored write. Confirmed real, not theoretical: before the fix, `state.db` held cached facts for ~86 items whose bounces existed only as dry-run audit entries -- the entire fresh 90-item dry run (#33) had poisoned the state for any future real run.
* **Fix:** `LPClient` now tracks write outcomes per item (`start_item()` resets, every `audit.record` call site also appends the outcome via `_record_write`); `all_writes_effective()` is true only when every attempted write ended `performed` or `skipped-duplicate` (the latter counts as handled -- the identical bot comment already exists on Launchpad, e.g. after a `state.db` loss). `main._triage_url` calls `start_item()` after the facts gate and persists via a `persistable_facts()` helper on every terminal branch: returns `None` (leave stored facts untouched, re-triage next run) when any write was dry-run/declined/no-TTY/errored, or when the pass was `inconclusive` (#28).
* **Semantic choice, flagged to seb128:** a declined `[y/N]` means "not handled, re-prompt next run", not "drop forever". Safe default; revisit if re-prompting proves annoying.
* **Also folded in while here:** the `inconclusive` gate now applies to the deterministic-check terminal branches too, not just the LLM-phase ones (#28 only wired it into the latter, since a fired check short-circuits -- but an *earlier* check's `None` was being cached away by a *later* check's fired branch, the exact google-osconfig-agent co-occurrence #33 observed live). Harmless cost: a re-triage next run, where comment dedup suppresses any repeat posting.
* **State repair:** one-off script nulled the `facts` column for every row with no `performed` write in `audit.jsonl` -- 86 cleared, only grub2 #507575 and hiprand #507756 (the two real #34 writes) kept their snapshots.
* **Live-validated:** fwupd MP #503632 (a real stale-version bounce) dry-run twice in a row -- both passes re-triaged fully and logged "Facts not persisted; this URL will be re-triaged next run"; grub2 #507575 still correctly skips on facts-unchanged. Tests: `tests/test_state_facts.py` gained dry-run/declined/skipped-duplicate persistence coverage; `tests/fakes.py`'s `FakeTriageClient` mirrors the outcome tracking (configurable `write_outcome`). 154 tests pass.

## 37. Archive Version Joins the Facts Fingerprint (DONE)
**Date:** 2026-07-04
* **Problem, found in the same design review as #36:** `check_stale_version`'s verdict depends on archive state, but the facts fingerprint was purely contributor-controlled -- so once an item's facts were persisted, a later archive upload (someone else's newer version making this MP stale, or this very change getting sponsored so the MP could be closed) never re-triggered triage. Check 6 effectively only ever worked on an item's *first* look. This also quietly undercut #35's closing-tier exemption: "the bot will later recognize the archive got the matching upload" was never true, because the gate skipped the item before any check ran.
* **Decision (seb128):** never cache information that might not reflect the archive state -- the lookup is cheap ("the sponsoring queue isn't long enough to DoS launchpad"). `facts.build_facts` (MPs only) now records `archive_version`: the package's currently published version in the devel series, `-proposed` pocket winning over release, mirroring check 6's own rule (`facts._archive_version`, one `getPublishedSources` call per MP per run, ~2s observed live). An archive upload changes the fingerprint → full re-triage immediately. This is a documented, deliberate exception to the "contributor-controlled only" facts rule -- the original exclusion rationale (#10) was about fields the *bot* mutates (feedback loops), which third-party archive state is not.
* **Three-value convention carried through:** `""` = nothing published / no package parseable from the URL (stable, cacheable); `None` = lookup failed (retriable). `main` treats a `None` fingerprint value as `inconclusive` for the whole pass -- two consecutive lookup failures would otherwise compare equal at the gate and freeze the item, the exact #28 failure mode in new clothing. `build_facts` grew an optional `lp` parameter (omits the field entirely when absent, e.g. in isolated unit tests); `main` passes `lp_client.lp`.
* **Migration for free:** existing snapshots lack the new key, so every previously-cached MP re-triages once, then re-persists under the new schema -- comment dedup (`skipped-duplicate` counting as effective per #36) makes that silent for already-bounced items. Confirmed live with hiprand #507756: fingerprint-schema re-triage → conflict check re-fired → dedup caught the real comment posted in #34 → facts re-persisted with `archive_version: 7.2.4-1~exp1` → next run skips.
* **Live noise worth recording:** grub2 #507575 wouldn't re-persist during validation -- not the new code: `check_stale_version`'s diff-content fetch timed out on Launchpad's side on every attempt (`The read operation timed out`) while check 5's fetch of the *same diff* succeeded seconds earlier in the same run. Correct behavior (inconclusive → retry next run), but a live argument for #33's deferred per-item diff-content memoization: the redundant second fetch doubles the exposure to librarian slowness.
* **Tests:** `tests/fakes.py` gained `FakeArchive`/`FakePublication` (+ `FakeDistribution.main_archive`/`getSeries`, `FakeTriageClient(lp=...)`); `tests/test_state_facts.py` covers the archive-change-triggers-retriage lifecycle end to end, lookup-failure-is-inconclusive, and `_archive_version`'s proposed-wins/nothing-published/failure cases. 160 tests pass.

## 38. Unreadable Comment History Skips the Write (DONE)
**Date:** 2026-07-04
* **Problem:** `_already_posted` (the Launchpad-side comment dedup, #12) swallowed a history-read failure and fell through to posting. Under `--yes`/cron -- no human watching -- a transient fetch failure could therefore double-post the same comment to a public tracker. The failure costs were asymmetric: a duplicate bot comment is public and looks spammy, while a skipped write is a one-cron-cycle delay nobody sees (and since #36, guaranteed to retry -- facts stay unpersisted).
* **Decision (seb128):** always skip, in *every* mode, not just `--yes` -- explicitly rejecting the offered "prompt the human in interactive mode" variant: "I still don't really understand why we would want to go to a decision/prompt if we hit an infra error... if there is a glitch, instead of making things complex or unreliable we just skip and see if it works better on the next run." Same principle as #28 (an incomplete picture is not a basis for acting) and the #36 retry semantics, now applied uniformly to the write path.
* **Implemented:** `_already_posted` returns `True`/`False`/`None` (the codebase-wide three-value convention); on `None`, `comment()` records a `skipped-dedup-unavailable` audit outcome and returns without writing. That outcome is not in `_EFFECTIVE_WRITE_OUTCOMES`, so facts stay unpersisted and the item retries next run. Test: `test_unreadable_history_skips_the_write_even_under_yes`.

## 39. Per-Item Diff-Content Memoization (DONE)
**Date:** 2026-07-04
* **The #33 backlog item, promoted by fresh live evidence:** during #37's validation, grub2 #507575 repeatedly showed `check_changelog_bug_reference` fetching the diff content fine and `check_stale_version`'s independent re-fetch of the *same diff* timing out seconds later -- the redundant fetch both doubled the time of the two slowest checks (~60% of a full `--all` run per #33) and doubled the exposure to librarian slow-trickle failures, keeping the item permanently inconclusive.
* **Implemented:** `checks._changelog_diff_lines` is now a memoizing wrapper around the renamed `_changelog_diff_lines_fetch`, with a **one-entry** module-level cache keyed on the preview diff's `self_link`. Design choices, each deliberate:
  - **Key = `self_link` string**, not the launchpadlib object: `Entry` is unhashable (#30's reverted `lru_cache`) and `id()` risks GC reuse (#30's rejected alternative). The link is stable, hashable, and changes exactly when it should -- a contributor push creates a new diff with a new link.
  - **One entry only:** checks for the same item run consecutively, so a single slot suffices; memory stays bounded on a long `--all` run and cross-item reuse is structurally impossible (belt: `main._triage_url` also calls `reset_diff_lines_cache()` per item, next to `start_item()`).
  - **Failures (`None`) are cached too** -- resolving #33's open design question as designed there: the second check re-attempting a fetch that just failed is exactly the compounding this removes; the item is inconclusive either way and retries next run (#28).
  - **Test isolation:** real MPs never share a diff link, but the fakes reuse `/d/1` across tests -- `conftest.py` gained an autouse fixture resetting the cache, without which one test's cached content (or cached failure) would leak into the next. Another instance of the fakes-diverge-from-reality theme (#16, #30).
* **Live-validated on the very MP that motivated it:** grub2 #507575 -- check 5 fetched the diff (2.78s), check 6 logged "reusing already-fetched diff content" and, for the first time across many attempts, ran to completion instead of timing out: correctly resolved `needs_fixing` (duplicate version `2.14-2ubuntu3`, different content), dedup caught the identical #34 comment (`skipped-duplicate`, effective per #36), and facts finally persisted with the #37 `archive_version` field. Tests: fetch-once-across-checks, new-diff-invalidates, failure-cached-then-reset-retries (`FakeHostedFile` gained an `opens` counter). 163 tests pass.

## 40. "Already Uploaded" Comment Links to the Publication (DONE)
**Date:** 2026-07-05
* **Request (seb128), from a real `--force --dry-run` run against MP #503576 (ipu6-drivers, `~vicamo`):** check 6's case-3a comment ("this change was already uploaded to the archive as `pkg version`, so this MP can be closed") names the version but gives no link -- asked to link it, e.g. `https://bugs.launchpad.net/ubuntu/+source/<pkg>/<version>`.
* **First attempt (`pub.web_link`) failed against real data, caught before shipping:** reading the publication's own `web_link` seemed like the obvious source -- but a live check against the real `SourcePackagePublishingHistory` for this exact MP showed the attribute simply doesn't exist on the real launchpadlib object (`getattr(pub, 'web_link', 'NO ATTR')` → `'NO ATTR'`). This kind of record has no canonical page of its own in Launchpad's object model -- the page belongs to the package+version combination, not the publishing-history record. Another instance of this project's running theme (#16, #20, #26, #27, #28, #30, #39): don't trust an attribute's existence without checking it against a real object.
* **Fix:** `archive_lookup.published_source_url(package, version)` constructs the URL directly: `https://launchpad.net/ubuntu/+source/<pkg>/<version>` (not `bugs.launchpad.net`, which hosts bug pages -- seb128's example used the wrong subdomain). `urllib.parse.quote(version, safe="~+:")` keeps common Debian-version characters (`~`, `+`, and `:` for an epoch) unescaped and readable, only percent-encoding anything genuinely unsafe in a URL path.
* **Rendering choice:** Launchpad's comment markup doesn't support Markdown link syntax (`[text](url)` would render literally, backticks elsewhere in this codebase's comments are just visual quoting, not markup), but it does auto-linkify bare URLs -- so the link is appended as a new paragraph, not embedded inline.
* **Live-validated twice:** an unauthenticated `HEAD` request against the constructed URL for the real ipu6-drivers publication returned `200 OK`; then a full `--force --dry-run` run against the real MP showed the finished comment with the link appended, matching what seb128 originally asked for.
* **Tests:** `tests/test_archive_lookup.py` gained `published_source_url` coverage (basic case + special-character preservation); `tests/test_mp_checks.py`'s case-3a test now asserts the link appears in the comment. 166 tests pass.

## 41. `check_stale_version` Compares Against the Targeted Series, Not Always Devel (DONE)
**Date:** 2026-07-05
* **Problem, found live by seb128 (MP #504085, gce-compute-image-packages, `~kajiya`):** the MP proposes `20260116.00-0ubuntu1~24.04.0`, targeting `noble` (visible in both the changelog entry and the MP's target branch). `check_stale_version` compared it against `stonking`'s (the current *devel* series) published version `20260116.00-0ubuntu1` and bounced it as "older... needs to be rebased" -- wrong, because devel was never the right series to compare against for an SRU. The check had always compared every MP against devel unconditionally, regardless of what series it actually targets -- design #27 explicitly flagged this as a known gap ("SRU MPs targeting an older series aren't handled correctly by this yet") but it hadn't been hit live until now.
* **Decision:** new `checks._target_ubuntu_series(lp_obj, lp)` resolves the actual target series from `target_git_path`: git-ubuntu's per-series branches are named `ubuntu/<series>-devel` (e.g. `ubuntu/noble-devel` for an SRU) -- `_TARGET_SERIES_RE` strips the `-devel` suffix to get `noble`. A bare `ubuntu/devel` (the real devel-tracking branch) or any non-`ubuntu/*` target (a Debian merge MP not yet retargeted, still landing via devel per #27) falls back to `archive_lookup.devel_codename(lp)`, preserving the existing behavior for every non-SRU case.
* **Also fixed, same root cause:** the old code only checked two hardcoded keys (`<devel>-proposed`, `<devel>`), missing `updates`/`security` pockets entirely -- irrelevant for devel (which rarely has those pockets populated) but essential for a stable series, where any of updates/security/proposed can be the one currently ahead. New `checks._max_published_version(versions)` takes the highest version across every pocket `archive_lookup.ubuntu_versions` returns for the target series, not just a fixed two-key lookup.
* **`facts._archive_version` (#37) shared the same bug and got the same fix**, for the same reason #37 exists: the fingerprint must track the same archive state the check itself reacts to, or an SRU's facts would freeze on the wrong series' state, same as #37's original problem.
* **Live-validated on the motivating MP:** after the fix, `check_stale_version` resolves `target_series=noble`, finds `noble-proposed` already at the exact proposed version (`20260116.00-0ubuntu1~24.04.0`) with matching content -- the correct verdict is `done` ("already uploaded, can be closed"), the opposite of the false "needs rebase" bounce it produced before. The MP was never stale; it was already sponsored into `noble-proposed`, comparison against devel was just comparing it to the wrong thing entirely.
* **Tests:** `tests/test_mp_checks.py` gained direct `_target_ubuntu_series` coverage (SRU branch, bare devel, Debian-merge fallback, devel_codename failure -> `None`), `_max_published_version` coverage (multi-pocket max, empty -> `None`), and two `check_stale_version` integration tests using a fake `ubuntu_versions` that returns different data depending on which series is actually requested -- asserting the check calls it with `["noble"]`, never `["stonking"]`, for an SRU-shaped MP. 174 tests pass.

## 42. `--verbose` Logs the LLM Prompt, Reply, and Token Usage/Cost (DONE)
**Date:** 2026-07-05
* **Request (seb128):** log what's actually sent to and received from the LLM, plus token consumption, under `--verbose` -- useful for judging LLM cost/behavior without re-running by hand.
* **The blocker: `_query_llm` invoked `opencode run` with its default pretty-printed output**, just the final answer text -- no structured usage data exists in that format at all. `opencode run --help` showed `--format json` (NDJSON event stream); a live test confirmed each turn ends with a `step_finish` event carrying `tokens` (`total`/`input`/`output`/`reasoning`/`cache.read`/`cache.write`) and `cost` in USD.
* **Implemented:** `_query_llm` now always requests `--format json`. New `LLMReviewer._parse_ndjson_reply(stdout)` (a `@staticmethod`, pure parsing, easy to unit test without mocking `subprocess`) walks the event stream: concatenates every `text` event's content (usually just one, but stays correct if opencode ever streams a reply in parts) and sums every `step_finish` event's tokens/cost (ditto, for a multi-step tool-using reply). `_query_llm` then logs, all at `DEBUG` (so default output is unaffected): the full prompt sent, the raw reply text, and a one-line token/cost summary.
* **Fail-safe, same convention as everywhere else in this bot:** an unparseable line is skipped, not fatal (`json.loads` wrapped per-line, not around the whole stream). If no `text` event is found at all (an unexpected/older opencode output shape), `_parse_ndjson_reply` returns the raw stdout as the text (never guesses, never returns empty and silently discards diagnostic content) and `usage` is `None` -- `_query_llm` logs "no token-usage data found" instead of fabricating zeros.
* **Incidental cleanup:** this also removes the old ad hoc ANSI-escape-stripping regex in `_query_llm` -- JSON text content has no terminal escape codes to strip in the first place, one less thing to maintain.
* **Live-validated** against real `opencode` (`review_sru_template` with a deliberately weak SRU description): the verbose log showed the exact prompt sent, the LLM's full prose + fenced YAML reply, and `token usage: total=8461 input=3 output=302 reasoning=0 cache_read=7605 cache_write=551 cost=$0.0089` -- verdict parsing (`_extract_verdict`) worked unchanged against the extracted text.
* **Tests:** new `tests/test_llm_query.py` -- `_parse_ndjson_reply` (text extraction, multi-event concatenation, multi-step summing, unparseable-line skipping, no-text-event fallback) and `_query_llm` end-to-end with `subprocess.run` mocked (command includes `--format json`, prompt/reply/usage all appear in `caplog` under `DEBUG`, nonzero exit and `FileNotFoundError` fail-safes unchanged). 183 tests pass.

## 43. `check_stale_version`'s cmp<0 Case Checks History Before Bouncing (DONE)
**Date:** 2026-07-05
* **Problem, found live by seb128 (MP #505086, backport-iwlwifi-dkms, `~vicamo`):** proposed `1:0~103.14464-git67e06629-0ubuntu1`, archive's current max is `1:0~104.14579-git7841db56-0ubuntu1` (newer) -- `check_stale_version` bounced it as "older... needs to be rebased" (case 2, unchanged since #27). seb128 checked the package's `+changelog` page on Launchpad and noticed the *exact proposed version* had itself been published at some point, then superseded by the newer one -- meaning this MP's own change already landed; "please rebase" is the wrong message, "already uploaded, can be closed" is (exactly case 3a's outcome, just reached from the cmp<0 branch instead of cmp==0).
* **Root cause:** case 2 (`cmp < 0`) always assumed "someone else's upload landed with a higher version" without checking whether the proposed version itself had ever existed in the archive at all -- `archive_lookup.published_source` only ever looked up `status="Published"` (the currently active state), so a since-superseded record for the exact proposed version was invisible to the check.
* **Decision:** `archive_lookup.published_source` gained a `status` parameter (default `"Published"`, unchanged for every existing caller); passing `status=None` searches every publication status at once (Published, Superseded, Deleted, ...) and -- since several statuses can match one version -- prefers a still-registered record over a `Deleted` one (a deleted publication's changelog may not be readable). Live-confirmed via a direct query against the real MP's package: the exact proposed version showed up twice, `Superseded` (Release pocket) and `Deleted` (Proposed pocket) -- the sort picks the `Superseded` one.
* **`check_stale_version`'s cmp<0 branch** now looks up the proposed version this way before bouncing. Found (any status) -> run the *same* content-comparison logic as case 3 (now factored into a shared `_classify_against_publication` helper, used by both cmp==0 and this new cmp<0 path): matching content -> `"done"` (comment only, subject to the same 24h `_RECENT_UPLOAD_GRACE` deferral as case 3a, though moot in practice for an already-superseded record); different content -> `"needs_fixing"` phrased as a duplicate-version conflict (case 3b's message), still correct even though this version isn't the current archive max -- a version collision is a version collision regardless of what superseded it. Not found at all (no history, any status) -> unchanged, falls through to the original "needs a rebase" bounce (the common, expected case for a genuinely stale MP).
* **Refactor, not just an addition:** the case-3 "given a publication, compare content and post" logic (~120 lines: changelog fetch, content comparison, the grace-period defer, the "done"/"needs_fixing" comment text and the publication-link from #40) was pulled out of the `cmp == 0` branch into `_classify_against_publication(url, lp_obj, lp_client, package, version, proposed_entry, pub)`, called from both branches -- avoids duplicating the whole block for the new cmp<0 path, and guarantees the two paths can never drift in wording.
* **Live-validated on the motivating MP:** re-running shows `target_series=stonking`, `cmp=-1`, then the historical lookup finds `status=Superseded`, content matches -> `check_stale_version -> done`, with the correct "already uploaded... can be closed" comment (including the #40 publication link) instead of the previous "needs to be rebased" bounce.
* **Tests:** `archive_lookup.published_source` gained `status=None` coverage (finds a Superseded-only record, prefers non-Deleted among several matches) -- required fixing `tests/test_archive_lookup.py`'s fake archive, whose `getPublishedSources` had defaulted its own `status` parameter to `"Published"`, which doesn't mirror the real API (confirmed live: omitting the parameter entirely returns every status, so the fake's default had to become `None` too). `tests/test_mp_checks.py` gained the exact scenario (older proposal, matching historical content -> `done`), the different-content variant (-> `needs_fixing`, duplicate-version phrasing), the no-history case (falls through unchanged), and a changelog-fetch-failure case (-> `None`, inconclusive, never guesses). `_patch_archive`'s `published_source` fake gained a `historical_pub` parameter (defaults to `None`, preserving every pre-#43 test's behavior unchanged). 189 tests pass.
* **Real write, same day:** seb128 ran `--interactive` for real against this MP; the comment (with the link) posted as shown above. seb128 then set the MP to Merged manually via a separate role account with dedicated git-ubuntu access (not available to their normal account or the bot's) -- see #25's addendum below for what this clarifies about the queue_status-write limitation.

**Addendum to #25, 2026-07-05 (found via the same ipu6-drivers write):** the git-ubuntu `queue_status`-write rejection is a **permission** gap, not a hard API rejection independent of who's asking. seb128's normal account (same access tier as the bot's) can't set `queue_status`, but a role account with dedicated git-ubuntu merge-proposal access can, via the web UI -- confirmed live by using it to mark this exact MP Merged right after the bot's comment posted. So the fix path is "authenticate as an account holding the right grant" (ties to STATUS item 2, the `~ubuntu-sponsoring-bot` switch), not "this can never work over the API." Launchpad-side work to resolve the permission gap more broadly is in progress. Until the bot's own account has it, `check_stale_version`'s case-3a `TODO` (checks.py) now points at the Matrix/Mattermost admin-notification backlog (#25/#30/#35) as the practical stopgap: the bot already detects the archive-matches-MP "done" case, it just can't close it out itself yet.

## 44. Design #31 Implemented: Findings Aggregation (DONE)
**Date:** 2026-07-06
* **What shipped:** the #31 design, essentially as written. `checks.Finding` (NamedTuple: `tier`, `message`) is the new return value for a fired incomplete-tier check -- `check_target_branch`, `check_mp_conflicts`, `check_changelog_bug_reference`, and `check_stale_version`'s two needs-rebasing outcomes no longer call `lp_client.comment()` themselves and no longer stop the pipeline. `main._triage_url` collects every fired Finding across checks 2/3/5/6 plus the LLM phase (an `INCOMPLETE` verdict becomes one incomplete-tier Finding whose message is the LLM's comment text), then `checks.render_findings_comment` builds the single templated comment: one intro line, a "Needs fixing before this can be sponsored:" bullet section, an optional "Nice to have (non-blocking...)" section (`question` tier -- plumbed through the renderer but nothing produces it yet, as designed), and one closing "please let us know!" line (only when something blocks). One comment, one `Needs Fixing` vote (MPs only -- votes don't exist on bugs, matching the old INCOMPLETE path's behavior).
* **Wording consequence:** each check's message lost its own "Thanks for your contribution!" opener and "please let us know!" closer -- those live in the template now, once, so a multi-finding comment doesn't repeat them per bullet. Message bodies are otherwise the same text as before, just bullet-shaped.
* **Closing tier drops collected findings (seb128, explicit):** check 1, check 4, and check 6's `done` keep their terse own-comment short-circuit; when one fires *after* earlier checks already collected findings, those findings are dropped, not posted. Rationale: if the change already landed, there's no point nitpicking packaging details a sponsor either already pointed out or decided didn't matter -- the goal is saving contributor and sponsor time, not completeness for its own sake.
* **`pending` also suppresses everything (seb128):** during the 24h grace window ("version+content match, published recently, git-ubuntu's importer will probably auto-close") the bot now stays quiet about collected findings too, not just its own "can be closed" comment -- same already-landed reasoning. Unchanged: no facts persisted, so every later run re-evaluates from scratch until the window resolves one way or the other.
* **Future switch, agreed with seb128:** the post-grace-window "already uploaded, can be closed" MP comment is a stand-in for the not-yet-built admin-notification backend (Matrix/Mattermost, see #25/#30/#35's notes). Once that exists, the already-uploaded case goes fully silent on the MP and the signal becomes an admin message ("git-ubuntu didn't auto-close this MP") instead -- an importer failure is an admin problem, not contributor feedback.
* **#31's addendum enforced, and slightly extended:** an inconclusive pass (any check returning None, or a failed archive-version fingerprint lookup) now posts NO aggregate at all and returns before the LLM phase -- previously the pipeline continued and the LLM could still act. The extension (skipping the LLM) is deliberate: its finding would be gated by the same addendum anyway, so running it would only spend tokens on a pass that can't act. Closing outcomes are unaffected (they short-circuit before the gate, per the addendum's own reasoning).
* **Interactive UX (the question #31 explicitly deferred):** one `[y/N]` for the whole aggregated comment -- it's a single `lp_client.comment()` call, so the existing write-mode machinery (prompt, dedup, audit, write-outcome tracking from #36/#38) applies unchanged. seb128: approve the plan as a whole; iterate if it doesn't work in practice.
* **Deferred to a follow-up (seb128 OK'd):** LLM-emitted `question`-tier findings -- needs restructuring the LLM prompt/response format (today it returns one status + one comment), out of scope for this refactor round.
* **Live-validated:** firmware-sof MP #504187 produced a real two-finding aggregate in `--dry-run` -- merge conflicts AND a changelog bug reference (LP: #2111228) not filed against the package. Under first-fire-wins the contributor had only ever been told about the conflicts; the bad bug reference had been sitting invisible behind it, which is precisely the multi-round round-trip #31 exists to kill. Also validated: hiprand #507756 (single-finding aggregate renders correctly), backport-iwlwifi-dkms #505086 (closing tier still short-circuits at check 1, now Merged).
* **Tests:** new `tests/test_findings_aggregation.py` (renderer: sections/bullets/closing-line rules, multi-line bullet indentation; end-to-end: two simultaneous findings in one comment+vote, closing-after-findings drops them, pending stays fully quiet, inconclusive posts nothing and never invokes the LLM). Existing check tests updated: fired incomplete-tier checks now assert on the returned Finding and on `lp.comments == []`. `tests/fakes.py` gained `CLEAN_DIFF_TEXT` (a readable diff touching no changelog) because end-to-end bounce tests now need checks 5/6 to be *conclusively* False -- with the old unreadable default diff the pass is inconclusive and correctly posts nothing, which is itself one of the new tests. 196 tests pass.

## 45. Design #35 Implemented: Human-Engaged Suppression (DONE, MP side)
**Date:** 2026-07-06
* **What shipped:** design #35 exactly as specified (including its 2026-07-04 amendment), built on #31/#44's tiered keep-evaluating dispatch as planned. New `checks.check_human_engaged(lp_obj, lp_client)` returns True/False/None: True when any `all_comments` entry is authored by someone other than the MP's `registrant_link` and the bot's own account (`lp.me`), dated after `preview_diff.date_created`.
* **Placement -- lazy, at the very end of the pass:** `main.py` consults it only inside `if findings:`, right before rendering the aggregate. This gets every #35 property for free: closing-tier outcomes (checks 1/4, check 6's `done`/`pending`, LLM `SYNCED`) all `return` earlier, so they are structurally un-suppressible; every check and the LLM have already run (the amendment's "suppression silences output, never skips evaluation"); and the one extra comments fetch is only paid when there is actually something to suppress. The design's old per-check early-bail efficiency ideas stayed superseded.
* **Suppressed outcome:** no comment, no vote, no bug-task change; status `READY_FOR_HUMAN` with a "N finding(s) suppressed: a human reviewer is already engaged" detail, and facts ARE persisted (a determined, stable state) -- the facts-unchanged gate keeps the item quiet until a genuinely new push changes the diff fingerprint, at which point the anchor moves too and old comments stop counting.
* **None path:** unreadable comment history follows #28/#31 -- post nothing, persist nothing, retry next run. (Same failure mode `_already_posted` would hit one call later anyway.)
* **Anchor edge case:** a diff with no `date_created` counts any qualifying comment (err toward staying quiet); in practice a missing diff makes checks 4/6 inconclusive long before this gate.
* **Bug side: not implemented, by design.** `check_human_engaged` returns False for anything that isn't an MP -- the "since current submission" anchor question from #35 is still open. Bugs keep today's behavior unchanged.
* **Known v1 caveats carried over from the design, unchanged:** other service accounts (git-ubuntu importer, janitor) count as "human engaged" (accepted false-negative); and while the bot still runs as seb128's personal account (the account switch is separate backlog), seb128's own manual review comments are excluded as "the bot" -- self-resolves when `~ubuntu-sponsoring-bot` lands.
* **Live-validated, with a satisfying twist:** firmware-sof MP #504187 -- #44's two-finding showcase from *yesterday* -- is now suppressed: juliank commented on the current revision (`check_human_engaged -> True`, "suppressing 2 finding(s)"). Exactly the redundant/confusing double-review #35 was written to prevent, caught before any live write happened there. Control: hiprand #507756 (submitter-only thread) still produces its aggregate + Needs Fixing vote in dry-run.
* **Tests:** new `tests/test_human_engaged.py` (10 tests): unit -- reviewer-after-diff counts, submitter/bot don't, stale comment on an older push doesn't, missing anchor errs quiet, broken fetch -> None, bugs -> False; end-to-end -- engaged reviewer suppresses the aggregate (no comment/vote, facts persisted), closing tier still fires despite an engaged reviewer, broken fetch posts+persists nothing, submitter-only control still bounces. `tests/fakes.py`: `FakeMP.registrant_link`, `FakeDiff`/`FakeMPComment` gained `date_created`. 206 tests pass.
* **Addendum (2026-07-06): service-account skip list added** -- `checks.SERVICE_ACCOUNTS`, a frozenset of Launchpad usernames whose comments never count as engagement, closing the design's accepted v1 false-negative. Before hardcoding names we checked reality: across ALL 52 tracked MPs' `all_comments`, not one comment comes from a service account (seb128 didn't remember git-ubuntu ever posting on MPs, and he's right -- git-ubuntu auto-closes via a status change, which `all_comments` never sees; ~janitor posts on bugs, not MPs). So the list is future-proofing, not a bug fix: `~ubuntu-sponsoring-bot` is the entry that matters (post-account-switch, the bot's pre-switch comments stop matching `lp.me`), and `~janitor` becomes load-bearing when the bug side of #35 ships ("This bug was fixed in the package ..." must not read as a human reviewer). Also seeded: `~git-ubuntu-bot`, `~git-ubuntu-import` (both verified to exist). Maintained by editing the constant -- no config machinery for something that changes maybe yearly.

## 46. Nothing to Sponsor: No Patch, or the Review Lives on a Linked MP (DONE)
**Date:** 2026-07-06
* **Problem (seb128, first interactive run of the #31/#45 pipeline, bug #2139024):** the bot bounced an llvm-toolchain-19 bug over its missing SRU template -- but the bug had (a) no patch attached at all and (b) a linked merge proposal that had already been reviewed by a human (~rr). Three issues fell out: the LLM bullet duplicated the template's greeting/sign-off; a patch-less bug has nothing to sponsor in the first place; and when a bug's fix is up as an MP that has ~ubuntu-sponsors as reviewer or was already reviewed, the bug is a duplicate queue entry -- the MP is the better review venue and the one to keep.
* **Fix 1 -- wording:** the three LLM INCOMPLETE wrappers (SRU template, sync delta, sync version justification) lost their own "Thanks..."/"let us know when it's ready!" lines; they render as bullets inside the aggregated comment, whose template already carries both.
* **Fix 2+3 -- new `check_nothing_to_sponsor` (closing tier, bugs only),** wired in as check 1b right after the administrative check, before anything expensive (notably: before the LLM, so a patch-less SRU bug is no longer LLM-reviewed at all):
  - **"mp_review":** any linked MP not Rejected/Superseded whose votes name `~ubuntu-sponsors` as requested reviewer OR carry at least one actual review (a vote with a comment) -> comment linking to the MP ("the review continues on the merge proposal") + unsubscribe ~ubuntu-sponsors from the bug -> DONE. A linked MP with *neither* signal proves nothing (it may not be in the queue at all) -> left for a human, untouched.
  - **"no_patch":** no linked MP and no patch attachment (Launchpad's patch flag, or a `*.debdiff`/`*.diff`/`*.patch` filename for submitters who forgot to tick the flag) -> "nothing for the sponsors team to review at this point" comment + unsubscribe, inviting re-subscription once a fix exists -> DONE. **Sync requests are exempt** -- they legitimately carry no patch (reuses `llm_reviewer._is_sync`; checks.py now imports llm_reviewer, no cycle since llm_reviewer doesn't import checks).
  - Lookup failure -> None -> inconclusive pass, per the #28 convention.
* **Facts fingerprint extended (the consistency half of the fix):** bug facts now include attachment self_links and `linked_mps` entries of the form `self_link|queue_status|reviewer:reviewed,...`. Without this, a bug closed as "nothing to sponsor" would sit at the facts-unchanged gate forever even after the contributor attaches a debdiff and re-subscribes sponsors; now the attachment (or a new/reviewed MP) changes the fingerprint and re-triage resumes. Covered by an end-to-end test that closes a patch-less bug, attaches a fake debdiff, and asserts the re-run reaches READY_FOR_HUMAN.
* **Test fixture fallout, both legitimate:** the SRU-bounce end-to-end fixture needed a patch attachment (a patch-less SRU bug is now correctly closed instead of bounced -- template review only matters once there is something to sponsor); the SYNCED fixture's title "Sync foo" didn't actually match the real `_is_sync` detection and became the realistic generated form. New `tests/test_nothing_to_sponsor.py` (13 tests); fakes gained `FakeAttachment`, `FakeVote`, `FakeMP.votes`/`web_link`, `FakeBug.attachments`/`linked_merge_proposals`. 220 tests pass.
* **Live-validated (dry-run, bug #2139024):** `check_nothing_to_sponsor -> mp_review`, proposed comment links to +merge/506860, unsubscribe queued, LLM never invoked.

## 47. LLM Review for Merge Proposals (triage_mp)
**Date:** 2026-07-07
* **Problem:** the LLM phase is one-sided. Bugs get qualitative review (SRU template, sync delta/version justification); MPs -- the majority of the queue, ~33 open right now -- get only the deterministic checks and then `triage_mp`'s stub returns "not fully implemented yet". Nothing, human or LLM, ever looks at MP *content*: whether the new changelog stanza describes the change, and whether the diff matches what the stanza claims. That's the biggest functional gap in the bot (STATUS.md has said so for a while).
* **Scope -- what the LLM judges (round one, deliberately narrow):**
  - **Changelog stanza quality:** does the new (top) `debian/changelog` stanza actually describe the change -- meaningful bullets, not "update package"/"fix bug"; for merges, are the remaining changes listed.
  - **Changelog-vs-diff consistency:** does the diff contain roughly what the stanza claims, and nothing substantial the stanza doesn't mention.
* **Deny-list -- what it must NOT judge,** written into the prompt explicitly (same philosophy as the SRU/sync prompts): anything a deterministic check owns (target branch #20, conflicts, empty diff, LP bug-reference accuracy #26, version staleness #27), code correctness/style in the upstream part of the diff, formatting nitpicks, and no speculative "did you consider..." advice. The deterministic checks have already run by this point; the LLM re-litigating them can only produce contradictions.
* **Tier: `question` (advisory) for everything, round one.** Both judgments are fuzzy; a wrong `incomplete` finding votes Needs Fixing and bounces a contributor over an LLM's opinion. `question` findings render in the aggregate's "nice to have" section, never block, never vote, and the item still lands READY_FOR_HUMAN -- the sponsor sees the observation and makes the call. Promotion of clearly-content-free stanzas to `incomplete` is a later decision, after live accuracy is observed. Side effect: this is the first producer of the `question` tier, exercising renderer/main paths that have been plumbed-but-dead since #44.
* **Interface:** `triage_mp` keeps the `(status, comment)` shape but gains a new status value `ADVISORY` -> `main.py` appends `checks.Finding("question", comment)`. A clean review returns the usual `READY_FOR_HUMAN` with no finding. Fail-safe: a missing/malformed verdict block means NO finding (silence), not noise -- an advisory tier must earn its bullets.
* **Diff plumbing -- reuse the #37 memo, refactored:** `checks._diff_lines_cache` currently caches only the extracted changelog *section*, so the LLM phase would pay a second librarian fetch (the slowest, flakiest call we have, #33/#37). Refactor: memoize the full `diff_text` instead (`checks.diff_text(lp_obj)`, same one-entry/self_link-keyed/None-cached semantics), with `_changelog_diff_lines` extracting from it. Bonus alignment: if the diff was unfetchable, checks 5/6 already went inconclusive and the LLM phase is never reached -- so `triage_mp` can treat "no diff text available" as a plain skip (no finding, no retry semantics of its own).
* **Prompt content:** the new changelog stanza (always complete, never truncated) + the `debian/` portion of the diff + a generated diffstat-style file list for the non-debian/ remainder, capped (~30KB) with an explicit "the diff was truncated" note so the LLM doesn't flag "missing" changes it wasn't shown. Rationale: for merges/fixes the `debian/` part is the review surface; upstream-tarball churn (libdfx's 69KB) is noise for these two judgments. Untrusted-data BEGIN/END markers as everywhere else. One LLM call for both judgments (one verdict block, `reason` carries the bullet text).
* **Third judgment, added by seb128 at design review: Feature Freeze classification.** Per https://ubuntu.com/project/docs/release-team/freezes/ ("developers stop introducing new features, packages, and API/ABI changes, and instead concentrate on fixing bugs"), the LLM also classifies whether the change introduces a feature by that definition (a `feature: yes|no` field in the verdict block; the `reason` field became an `observations` list at the same time). Wiring, round one: the classification is logged always, but only becomes a question-tier bullet ("will need an FFe") when `release_schedule.is_after_feature_freeze()` -- before FF a feature is compliant by definition and saying so would be noise. This is the foundation for the fuller #19 FFe check ("if it needs an FFe, does it reference a compliant FFe bug"), which stays backlog.
* **Edge cases from the live queue scan:** rust-cargo-c #507285 has a 0-byte preview diff -> skip quietly (check 4/6 semantics already decide what that means; the LLM has nothing to review). MPs with no new changelog stanza in the diff (possible for follow-up pushes) -> still reviewable for consistency? No -- round one skips those too; a missing stanza is check-5 territory (it currently tolerates it) and judging a diff with no claimed intent is exactly the open-ended review we're avoiding.
* **Validation plan:** unit tests with fakes (prompt assembly, truncation, ADVISORY->question wiring, malformed verdict -> silence); live `--dry-run --verbose` on speech-dispatcher #507552 (small merge, textbook stanza -- tests "correctly says this is fine" as much as fault-finding; seb128 can grade it authoritatively, the previous merges are his), libdfx #507588 (69KB -- truncation path), rust-cargo-c #507285 (empty diff -> quiet skip).

## 48. Operator Notifications via Mattermost Webhook
**Date:** 2026-07-07
* **Problem:** the bot detects Launchpad/git-ubuntu-side anomalies that neither it nor the contributor can fix, and today it only whispers them into the verbose log where nobody looks. Three earlier entries independently asked for the same missing piece -- a service-maintainer notification channel: #30 (preview diff never generated: rust-cargo-c #507285 stuck 12+ days, MP #503471 stuck ~3 months), #43's backlog side-note + #25's addendum (git-ubuntu's importer failed to auto-close an already-uploaded MP), and #43's agreed future switch (once notifications exist, the "already uploaded, can be closed" MP comment becomes an admin message instead -- an importer failure is an admin problem, not contributor feedback).
* **Audience clarified (seb128, this design's review):** this is an *operator/admin* channel, NOT a sponsor-facing one. Notifying on READY_FOR_HUMAN would just mirror the sponsoring queue into Mattermost -- sponsors already have the queue page. The trigger is "the bot hit an anomaly it can't act on", never "an item reached a status".
* **Transport:** a Mattermost incoming webhook (seb128 created one on chat.canonical.com; verified with a manual curl). One `urllib.request` POST of `{"text": ...}`, bounded timeout. New module `notify.py`.
* **Config -- secret stays out of the VCS:** `~/.config/ubuntu-sponsoring-bot/config.ini` (`[notifications] webhook_url = ...`), read with stdlib configparser; `SPONSORING_BOT_CONFIG` env var overrides the path (same override style as the credentials path). Missing file or key -> notifications disabled, everything else works untouched -- tests and fresh checkouts need zero setup. Follows the existing convention that per-user secrets/state live outside the tree (OAuth token in ~/.cache, state.db gitignored).
* **Round-one triggers, both live-observed:**
  1. **Stuck diff generation (#30's TODO in `_diff_missing_is_still_generating`):** fired from main.py's MP LLM phase when `checks.diff_text(lp_obj)` is False -- a single per-MP point (the checks-level WARNING fires up to 4x per run, exactly why checks.py's TODO said the notification must be threaded from above). Message: MP URL + how long the diff has been missing + "a human should look at this MP directly".
  2. **Importer failed to auto-close (#43's switch):** `check_stale_version`'s "done" case -- version + content already in the archive, past the 24h grace, MP still open. When notifications are configured the MP comment is dropped (per #43: fully silent on the MP) and the operator message carries package/version/publication URL/MP URL instead. When NOT configured, current behavior (MP comment) is kept -- the signal must land somewhere.
* **Dry-run semantics:** no posts in dry-run; log `[dry-run] would notify: ...` instead. main passes `enabled=(mode != "dry-run")` -- interactive/yes runs notify without prompting (it's operator-facing telemetry, not a contributor-visible write, so the [y/N] gate would be asking the operator for permission to talk to themselves).
* **Dedup across runs comes free from the facts gate:** both triggers sit on paths that persist facts (stuck-diff MPs settle into READY_FOR_HUMAN; importer-failure MPs go DONE), so the next run skips the URL at the facts-unchanged gate and the message fires once per anomaly, not per run. `--force` re-notifies -- acceptable, forcing is a deliberate operator act.
* **Failure mode -- best-effort, deliberately NOT wired into write-effectiveness (#36):** a failed webhook POST logs a warning and the pass otherwise proceeds (facts persist, the alert is lost). Wiring it into `all_writes_effective` would re-run the whole pipeline (LLM included) to retry a ping about an anomaly that's still visible on the MP itself. Accepted as a round-one limitation.
* **Validation plan:** unit tests with an injected poster fake (config parsing/missing-config no-op, dry-run suppression, both trigger wirings, webhook-failure tolerance); live: rust-cargo-c #507285 (`--url --force`, non-dry-run) should produce one real message in the channel.
* **Live-validated 2026-07-07 (seb128's run):** rust-cargo-c #507285 with the real webhook configured -- exactly one message landed in the channel ("Launchpad never generated the preview diff for ... missing since 2026-06-24 ... a human should look at the MP directly"), nothing posted on the MP. Trigger 2 (importer failure) validated by unit tests only so far -- no live instance in the queue right now.

## 49. Rich-History Diagnosis for Uploaded-but-not-Autoclosed MPs
**Date:** 2026-07-07 (design; seb128's feature idea)
* **Problem:** when a sponsor uploads an MP's change, git-ubuntu is supposed to import the upload preserving the MP's actual git commits ("rich history") and auto-close the MP. #48's trigger 2 detects the failure symptom (MP still open, version+content already in the archive) but not the cause. The interesting causes are human-fixable: the sponsor uploaded without the rich-history metadata, or uploaded a different commit than the MP proposed -- in both cases the contributor's git history is silently dropped ("wasting work which will likely need to be redone next time", seb128) and nobody learns why. Intent: understand when/why rich history gets dropped, and tell the people who can change it.
* **Where it hooks in:** entirely inside `check_stale_version`'s "done" branch (version + changelog content match the archive, past the 24h grace). Rare path, so more expensive work (including, in round two, a git clone) is affordable.
* **The diagnosis sequence (cheapest first):**
  1. **Read the uploaded version's `.changes`** via `changesFileUrl()` on the SourcePackagePublishingHistory the check already holds; parse the git-ubuntu rich-history keys `Vcs-Git`, `Vcs-Git-Commit`, `Vcs-Git-Ref`. One HTTP GET, no git needed.
     - **(2a) keys missing** -> the upload carried no rich-history metadata; the importer *cannot* graft the MP's commits. Root cause identified: the sponsor's upload tooling.
     - **(2b) `Vcs-Git-Commit` present but != the MP's tip commit sha** (free from the API) -> the sponsor uploaded something other than the proposed commit. Also warn.
  2. **Classify the target branch state** (round two, needs git): shallow-fetch the MP's source and target refs (`git fetch --depth=1`, anonymous https, scratch dir, timeout, cleanup).
     - **(1a) target behind** (upload not imported at all, upload >1 day old) -> importer lag/failure; operator-channel diagnosis (enriches the existing #48 trigger-2 ping, no new ping).
     - **(1b) target has the version but as an `Imported using git-ubuntu import.` synthetic commit** -> rich history confirmed dropped; produce a source-vs-target `git diff`, posted on the MP truncated to ~100 lines.
* **Audience split (seb128, amending #43/#48's silence decision):** the MP silence in #48 was right "while we had nothing interesting to share" -- a bare "can be closed" is admin housekeeping. The diagnosis IS worth sharing: an **informational MP comment** teaches the sponsor to use tooling that sets the Vcs-Git keys and tells the contributor their history didn't land; a **terser, more to-the-point channel message** gives the operator the central view of how often/why history gets dropped. Both posts, not either-or. Wording to be workshopped with seb128 before anything is committed.
* **Round split:** round one = the `.changes` key checks (2a/2b) + enriched channel message + MP comment, no git infra. Round two = the clone-based branch classification and truncated diff (1a/1b). Round one alone already answers "why was history dropped" for the header-related causes, which seb128 expects to be the common ones.
* **Open questions:** exact detection string for the synthetic import commit; whether the diff in 1b should be the debian/-only portion (consistent with #47's cap philosophy); does `changesFileUrl()` require authentication for the librarian fetch (test live).
* **Audience confirmation (seb128):** the MP comment informs the sponsor and uploader; the channel notifies the git-ubuntu maintainers, who are not subscribed to every MP. Both fire for the same event, different readers.
* **Case B redesigned around ancestry (seb128, design review):** hash equality `Vcs-Git-Commit == MP tip` is the WRONG test -- a sponsor legitimately takes the contributor's branch, stacks a fixup commit, and `git ubuntu prepare-upload` pushes to their own ~sponsor repo with the Vcs keys pointing there; history is preserved and the MP autocloses even though the hashes differ. The real question is containment: is the MP's tip commit (`preview_diff.source_revision_id`) an ancestor of the upload's `Vcs-Git-Commit` in the `Vcs-Git` repo? Three outcomes: **B1** ancestor -> nobody did anything wrong, isolates a pure importer/autoclose bug -> MP comment telling the contributor it's a bug ("...likely an import problem; the git-ubuntu admins have been notified of the issue" -- that last clause only when a webhook is actually configured, never claim a notification that didn't happen) + channel ping for the maintainers; **B2** not an ancestor -> upload has valid rich history that doesn't build on the contributor's commits -> wording to be provided by seb128, falls through undiagnosed until then; **B3** unfetchable/undeterminable -> undiagnosed #48 fallback. The proposed-vs-uploaded *content* diff was considered and dropped: in the stacked-commit case the fixup is already visible as a proper commit in the imported history, and in the recreated case the diff can be tiny/empty while the history loss is total -- ancestry answers the actual question, a diff mostly adds noise.
* **Round two PARKED (seb128 + review, 2026-07-08):** with A/B1/B2 done, inspecting the target branch would only replace inference with observation (confirm case A's synthetic commit; split B1 into "imported fine, autoclose failed" vs "didn't import despite good metadata") at the cost of git-fetch machinery against the target repo -- and the source-vs-target diff comment falls to the same "diffs answer the history question badly" argument that dropped B2's content diff. Not backlog anymore: build only if live B1/undiagnosed pings turn out frequent enough that the admins need the finer split.
* **B2 IMPLEMENTED 2026-07-08 (wording approved by seb128 as drafted, incl. the three review notes: neutral attribution -- we see THAT the histories diverged, not why; no doc link for the sponsor advice since no page covers "base the upload on the contributor's branch", prose instead; the closure line stays in the comment):** not-an-ancestor -> MP comment ("Note: the upload carried its own git history (Vcs-Git-Commit `X`), which doesn't include the commit proposed here (`Y`)... For sponsors: basing the upload branch on the contributor's proposed commits (rather than recreating the changes) preserves their git history and lets the merge proposal autoclose.") + channel ping (":warning: rich history diverged: ..."). B3 (undeterminable) confirmed as silent fall-through to the undiagnosed #48 ping, no wording of its own. All of #49's diagnosed cases are now: A (no Vcs keys), B1 (ancestor -> importer bug), B2 (diverged); only round two's target-branch classification remains.
* **B1 IMPLEMENTED 2026-07-07:** new `git_history.commit_contains(repo_url, tip, candidate, ref=)` -- sandboxed scratch clone (tempfile dir, rmtree in finally), 120s timeout per git call, anonymous https only; tries a commits-only partial fetch (`--filter=tree:0`) of the bare sha first, falls back through unfiltered and ref-target fetches (Launchpad may refuse arbitrary-sha wants); a full fetch's missing candidate genuinely means "not in this history" -> False; missing tip (ref moved past the recorded commit) -> None. Unit-tested against real local repos (which conveniently refuse bare-sha fetches, exercising the fallback chain). This pulls round two's git scaffolding forward, as accepted at design time.
* **Round one IMPLEMENTED 2026-07-07 (case A only, wording by seb128):** `archive_lookup.changes_file_vcs_keys(pub)` fetches the publication's `.changes` (`changesFileUrl()`, plain librarian GET, same pattern/caveat as `changelog_text`) and line-scans the three Vcs keys; returns dict (possibly empty = keys genuinely absent) or None (unfetchable = can't diagnose). In `_classify_against_publication`'s "done" branch, missing `Vcs-Git-Commit` -> MP comment ("Thanks... can be closed" + "Note for sponsors: the .changes uploaded didn't include the needed Vcs headers..." + the ubuntu.com handle-git-ubuntu-uploads doc link) AND the terse channel ping (":warning: rich history dropped: pkg ver was uploaded without Vcs-Git-* headers -- <url> did not autoclose..."). Keys present (case B: commit match/mismatch -- details to be discussed) or .changes unfetchable -> unchanged #48 behavior. 8 new tests (parsing incl. PGP-irrelevant line scan + all four done-branch outcomes); 260 total. Not yet live-validated -- needs a real uploaded-not-autoclosed MP to show up.


## 50. needs-packaging Bugs: PPA/Git Links Are Not "Nothing to Sponsor"
**Date:** 2026-07-08
* **Problem (seb128, live dry-run):** `check_nothing_to_sponsor`'s "no_patch" case (#46) wrongly auto-closed two needs-packaging bugs -- #2129955 and #2142921 -- that had no patch attachment or linked MP, but DID have a PPA and/or git repository link in a comment (e.g. "I have it building within a PPA at .../+archive/ubuntu/ub-packaging. The sources to this are present at .../+git/vulkan-profiles"). For an ordinary bug, no patch really does mean nothing to review yet. For needs-packaging, it's structurally different: there is by definition no existing package/branch to attach a patch or debdiff to, so a PPA (the build) and/or a git repo (the source) IS the normal, expected shape of a proposed contribution.
* **Scope, deliberately cautious (seb128):** rather try to guess and risk closing a valid contribution, the check should skip (leave for a human) when in doubt. Restricted to needs-packaging bugs specifically -- the same link on an ordinary bug is unusual enough that guessing "reviewable" there risks more false positives than it prevents. `_is_needs_packaging(bug)`: any task with `bug_target_name` exactly `"ubuntu"` (no package, no series -- Launchpad's shape for "doesn't exist in Ubuntu yet", confirmed in STATUS.md's residual-edges note; the bug title also conventionally carries "needs-packaging", per seb128, but the task-target check is the more reliable structural signal so that's what's used).
* **Detection:** `_PROPOSED_SOURCE_LINK_RE`, a regex scan (not a fetch/build/verification of anything) over the bug's description and every comment, for Launchpad PPA/git-repo URL shapes plus github.com/salsa.debian.org as common non-LP hosting. Deliberately broad and best-effort: a false negative (unusual hosting) just means the bug closes as before; a false positive (a dead link) just means a human looks and closes it anyway -- the cost of being wrong is asymmetric, so the check leans toward not closing.
* **Outcome, round one:** just `return False` (leave for a human) -- no comment, no unsubscribe, no judgment on whether the link is any good. No LLM involved: `check_nothing_to_sponsor` runs deliberately before the LLM phase specifically to avoid spending calls on patch-less bugs, and a cheap deterministic regex keeps that property. A richer response (a question-tier note pointing the sponsor at the link, or an LLM read of whether the link looks legitimate) is a natural round two once we've seen this doesn't over-trigger live.
* **Implemented same day:** `_is_needs_packaging`/`_has_proposed_source_link` in checks.py; wired as an extra guard before the no_patch close. 5 new tests (description link, comment link, needs-packaging-without-a-link still closes as before, an ordinary bug with the same link still closes -- confirms the scoping, comment-read failure degrades to description-only rather than propagating as inconclusive). 278 tests total.
* **Re-verified live, 2026-07-09:** re-ran both #2129955 and #2142921 individually (`--url ... --dry-run --verbose --force`) against the fixed code (the original dry-run had started before the fix landed, so it only showed the old behavior). Both now log "needs-packaging bug references a possible PPA/git repo; leaving for a human instead of closing as no_patch" and land READY_FOR_HUMAN. Confirmed fixed.

## 51. Log Readability: URL at Conclusion + Blank-Line Separator
**Date:** 2026-07-09
* **Problem (seb128, first `--interactive` run):** scrolling a long `--all` log to find which URL a given item's output belongs to meant scrolling back up to the "--- Starting triage for: ... ---" line, and items ran together with no visual break.
* **Fix:** `triage_url`'s existing `finally` block (already the single place a per-URL timing line always fires, regardless of return path) also now logs `"--- Finished triage for: %s ---\n"` -- the URL restated at the end, plus a blank line before the next item's "Starting" line. One-line change in main.py, no behavior change, no new tests needed (pure logging).

## 52. Skip the Feature-Freeze Classification Question Pre-Freeze
**Date:** 2026-07-09
* **Problem (seb128):** `triage_mp`'s prompt always asked the LLM to classify the change for Feature Freeze purposes (design #47's third judgment), even though the resulting bullet is only ever surfaced when `release_schedule.is_after_feature_freeze()` is true (pre-freeze, "yes" and "no" are both compliant, so there's nothing to say). Every MP in the queue was paying prompt tokens/latency for a question whose answer could never matter until 2026-08-20.
* **Confirmed in scope:** the diff and "files changed outside debian/" note are NOT FF-specific -- they're needed for question 2 (stanza/diff consistency) regardless of freeze status. Only the FF paragraph and the `feature:` yaml field are freeze-gated.
* **Fix:** `check_feature = release_schedule.is_after_feature_freeze()` computed once per call; the FF instruction paragraph and the `feature:` yaml field are both built as empty strings when `not check_feature`, and the post-response `if feature:` gate reuses `check_feature` instead of re-querying. Existing tests already covered both before/after-freeze paths and still pass.

## 53. MP Review: Split `question` Tier into "verify" vs "advisory", Fix YAML-Comment Bug
**Date:** 2026-07-09
* **Trigger bug (seb128, live rust-sudo-rs MP #508055):** the LLM correctly found a real stanza/diff mismatch (changelog claimed a Depends was removed; diff showed it was still present), but the posted comment showed garbage: `* {'The stanza claims LP': None}`. Root cause: the LLM's raw observation text wasn't quoted, and YAML parses `LP: #2156983 ...` as a mapping key (`LP:`) whose value starts with `#`, which YAML treats as a **comment** -- the rest of the sentence is silently discarded, and `yaml.safe_load` hands back a dict instead of a string for that list item; `str()`-ing it produced the garbage bullet.
  - **Fix:** the prompt now tells the model to double-quote every bullet (quotes make `:` and `#` literal characters to YAML), and `_extract_mp_review` (renamed to a shared `_clean_bullet_list` helper) defensively drops any list item that isn't a plain string instead of stringifying it, logging a warning.
* **Separate design question the bug surfaced (seb128):** is a stanza/diff mismatch really a "non-blocking" nice-to-have, same as a vague stanza bullet? Discussed and rejected wording it as a soft "non blocking" framing, since the LLM is confidently asserting a factual mismatch, not offering a style opinion.
  - **Resolved distinction (seb128):** "non-blocking" is for findings we're confident really don't matter (e.g. a terse-but-adequate changelog bullet). "Please verify" is for findings that WOULD be blocking if true, but the check (an LLM judgment) isn't confident enough to vote/bounce on automatically -- report it prominently and let the human decide. This reclassifies the Feature-Freeze-Exception bullet (#47's third judgment) into "verify" too, not "advisory" -- if the FF classification is right, an FFe really is required.
  - Considered and rejected reusing the shared "Nice to have (non-blocking)" header for everything (would blur the distinction for genuinely soft stanza-quality nitpicks) and considered a structural split by finding *type* rather than *confidence* (rejected -- confidence is the actual axis seb128 cared about, and it generalizes to future `question`-tier checks that aren't from `triage_mp` at all).
* **Implementation:** `checks.Finding` gains a `kind: str = "advisory"` field (only meaningful within `question` tier; `"verify"` is the other value). `render_findings_comment` now renders up to three sections in severity order: "Needs fixing" (incomplete) → "Please verify (not confirmed -- if any of these are real they'd need fixing, but the automated review isn't confident enough to block on them)" (question/verify) → "Nice to have (non-blocking)" (question/advisory). `triage_mp`'s YAML schema splits into two lists -- `observations` (question 1, stanza quality, stays advisory) and `mismatches` (question 2, stanza/diff consistency, now verify) -- both instructed to double-quote bullets; `_extract_mp_review` returns `[(kind, bullet), ...]` instead of a flat list, and `main.py`'s `ADVISORY` branch threads `kind` through to each `Finding`.
* **Live-verified same day** against the trigger MP (#508055): the model correctly emitted two properly-quoted `mismatches` (including a second real mismatch about a test-skip flag the LLM found on this pass), no more garbage bullets; comment wasn't posted only because `check_human_engaged` correctly detected seb128 had already commented and suppressed the review (unrelated, working as designed). 282 tests total, lint clean.

## 54. MP Review Question 2: Scope Down to "What Changed", Not "How It Works"
**Date:** 2026-07-09
* **Problem (seb128, live qca2 MP #507745):** the LLM flagged a `mismatches` finding because a changelog stanza named a patch and its general purpose ("upstream fix for constified X509 accessors and opaque ASN1_STRING") without also describing an internal SSL v3 version guard the same patch happened to contain. seb128: "I think we should restrain from reviewing if the changelog description of a patch is an accurate summary of that patch. Usually changelog [entries] are concise and focus on describ[ing] the visible effect or the bug referenced. It's not meant to be a complete and accurate summary of the change."
* **Fix:** tightened question 2's prompt instruction. The consistency check is now explicitly about *what changed* (a whole file, a distinct fix, an entire additional patch present in the diff but unmentioned) vs *how it works internally* (implementation details, code paths, guards inside a change the stanza already correctly names and attributes) -- only the former is in scope. Added "the technical completeness or accuracy of a named patch's internal description" to the existing out-of-scope list alongside code correctness/style.
* **Live-verified same day** against the trigger MP: same diff, now `verdict: pass`, `mismatches: []` -- the model explicitly reasoned that the SSL v3 guard "is also part of OpenSSL 4 compatibility" and didn't need separate mention. 282 tests (prompt-only change, no test assertions depended on the exact wording).

## 55. SRU Already Uploaded: Check the Series Upload Queue Before Spending an LLM Review
**Date:** 2026-07-10
* **Problem (seb128, live libp11 MP #507660):** an SRU whose upload had already been made (sitting in noble's **Unapproved** queue, waiting for an SRU-team reviewer) sailed through every deterministic check and got a full LLM review concluding "ready for a sponsor" -- but there's nothing left to sponsor; the MP comments even said so. The gap: a queued upload is invisible to every publication-based lookup the bot does (`getPublishedSources`, madison/rmadison), which only see published versions, so `check_stale_version` saw noble at `0.4.12-1.1build2`, the proposed `0.4.12-1.1ubuntu1` compared newer, and the check concluded "clean".
* **Fix:** new `archive_lookup.upload_in_queue(lp, package, series, version)` -- tri-state (True/False/None-on-lookup-failure) query of `distro_series.getPackageUploads(name=..., version=..., exact_match=True)` across the **Unapproved** (checked first; it's where SRUs wait), **New**, and **Accepted** (covers the acceptance-to-publication window) queue statuses. `check_stale_version`'s `cmp > 0` branch (proposed newer than anything published -- previously an unconditional "clean") now consults it and returns a new `"queued"` outcome when the exact proposed version is already waiting in the target series' queue.
* **Outcome semantics -- deferred, not closed:** `"queued"` behaves like `"pending"` (design #41's grace period): main.py sets `PENDING_UPLOAD_QUEUE`, posts nothing, skips the LLM phase, and deliberately persists no facts, so every subsequent run re-triages the URL. Rationale: the MP isn't resolved (a queue rejection would make it a sponsoring item again), and once the SRU team accepts and the version publishes, the existing `cmp == 0` "done" path closes the MP out through the machinery that already exists -- queue presence is just an earlier phase of the same lifecycle. Round-two backlog: a one-time informational comment ("already uploaded, waiting in the <series> queue") would help human sponsors reading the queue, but needs its own dedup/fingerprint story since this path persists no facts.
* **Cost note:** this adds up to three `getPackageUploads` calls per MP per run on the previously-free clean path. Accepted: correctness first, and the statuses are ordered so the common SRU hit short-circuits after one.
* **Also this session (SRU backlog, discussed not built):** an SRU bug-template check ([Impact]/[Test Plan]/[Where problems could occur] in the linked bug -- a real "needs fixing" for sponsors), a version-collision check against later series (`ubuntu1` vs conventional `ubuntu0.1`-style suffixes -- fine here only because questing is already at 0.4.13), and skipping the FF question for SRU-targeted MPs regardless of date (FF is a devel concept; #52's gate is date-only).
* **Live-verified same day** against the trigger MP: `upload_in_queue` found `0.4.12-1.1ubuntu1` in noble's Unapproved queue (Proposed pocket), the check returned `queued`, and the run ended before the LLM phase (~9s, zero tokens, vs ~17s + $0.04). Also exercised the real tri-state need live: the first run of the session had a diff-fetch timeout correctly go inconclusive-and-retry. 284 tests, lint clean.

## 56. Queue Hit ≠ This MP's Upload: Compare Changelog Content Against the Queued .changes
**Date:** 2026-07-10
* **Problem (seb128, reviewing #55):** #55 treated "the proposed version is in the upload queue" as "nothing left to sponsor". But SRU version increments are convention-fixed (`ubuntu0.1` etc.), so an independent SRU racing this MP would pick the *same* version number -- in that case the right message is "someone raced you; rebase with a new version", not silence. Same distinction check_stale_version already draws for published versions via `_classify_against_publication`'s changelog comparison (#43); seb128: changelog matching is enough, no need to compare actual diffs -- if the description matches, it's this MP that got uploaded.
* **Fix:** `archive_lookup.upload_in_queue` now returns the PackageUpload entry itself (still tri-state); new `archive_lookup.queue_changes_text(upload)` fetches the queue item's `.changes` (`changes_file_url` attribute -- publicly readable even for the Unapproved queue, verified live) and decodes its `Changes:` field back to stanza form (strip the one-space continuation prefix, ` .` → blank line). The queued branch then compares it against the MP's proposed stanza with the existing `_normalize_changelog_entry`, after stripping the ` -- maintainer` trailer from both sides (new `_strip_changelog_trailer`; a Changes field never carries the trailer).
* **Outcomes:** match → `"queued"` (defer silently, as #55); differ → incomplete-tier Finding mirroring the published-collision wording ("same version, different content, already waiting in the <series> upload queue -- rebase with a new version number"); `.changes` unreadable → None/inconclusive (can't tell whose upload it is; retry next run, same fail-safe as the published path).
* **Live-verified same day** on libp11 MP #507660: fetched the real Unapproved-queue .changes, "matching content" → `queued`. 290 tests (queue race → bounce, unreadable .changes → inconclusive, Changes-field decoding incl. no-field/no-url/fetch-failure), lint clean.

## 57. Footnote on Every Bot Comment: Automated-Review Disclosure + Feedback URL
**Date:** 2026-07-10
* **Request (seb128):** every comment the bot posts should carry a footnote disclosing it's automated and pointing readers somewhere to complain (wording delegated: "I'm not that happy with the wording so feel free to fix it").
* **Implementation:** module-level `FOOTNOTE` constant in launchpad_client.py, appended in `LPClient.comment()` -- the one choke point all ten comment call sites (bugs and MPs) flow through -- *before* the dedup check, so `_already_posted` compares the same final text that gets posted. Wording: `-- ` signature separator (conventional plain-text marker; Launchpad doesn't render Markdown but auto-links bare URLs), then "This is an automated initial review of sponsoring requests. If this review seems wrong, please report it at https://bugs.launchpad.net/ubuntu-sponsoring" (the `ubuntu-sponsoring` LP project exists; `ubuntu-sponsoring-bot` does not -- checked).
* **Dedup interaction (discussed with seb128):** dedup is two layers -- (1) `_already_posted`: bot-authored + exact trimmed-text match against the live Launchpad history; (2) the #36 facts gate upstream, which is the load-bearing one. Comments posted before this change won't exact-match their footnoted regeneration, so an item that somehow re-reaches `comment()` with identical body text would double-post once (with the footnote); accepted -- rare, one-time, and the reposted version carries the disclosure.
* Operator notifications (notify.py/Mattermost) deliberately not footnoted -- operators know it's a bot.
* 291 tests (dedup fixtures updated to the footnoted form both sides, explicit footnote test), lint clean. Not yet observed on a live comment -- the next real write will show it.

## 58. SRU "Fix Newer Series First": Bug-Table Check With an LLM Escape Hatch
**Date:** 2026-07-10
* **Request (seb128, live libp11 bug #2158304):** SRU policy requires the fix to land in the development release first (task marked Fix Released), and by extension in every supported series newer than the SRU's target (for a noble SRU today: resolute, since questing just went EOL). Reference: https://ubuntu.com/project/docs/SRU/reference/requirements/#reference-what-is-acceptable-to-sru. Not a reject reason -- the ask is "make the bug reflect the status; if the fix hasn't been uploaded to newer series, it should be first."
* **Design (plan approved before implementation):**
  - New `archive_lookup.supported_series_ordered(lp)`: (codename, version) pairs for series in status Supported/Current Stable Release/Active Development, ordered by release version (devel last); tri-state (None on failure). Handles support-status changes (questing's EOL) automatically.
  - New `checks.check_sru_newer_series` (Check 7). SRU shape decided from the item itself before any Launchpad lookup: an MP targeting `ubuntu/<stable>-devel`, or a bug with an open series-specific task (`pkg (Ubuntu <Series>)`; the oldest open supported series is the target). For each newer series (devel + newer supported stables), the fix counts as **handled** when: its bug task is Fix Released/Committed, a linked active MP targets that series, or a patch attachment names it -- the common "one bug, three MPs" shape satisfies the requirement (seb128: the fix being prepared and in the pipeline is the practical reading of "prepared, ready and documented"). Evidence is unioned across every linked bug targeting the package.
  - **LLM escape hatch** (seb128's addition): task tables are often stale -- updating them needs privileges most submitters lack -- while the bug text frequently documents "newer series ship version X which has the fix". Only when some series is mechanically unhandled does `llm_reviewer.review_fixed_in_newer_series` get one focused question. `fixed` -> soft advisory ("please mark the tasks so the SRU status is clear"); `not-stated` -> full advisory citing the SRU requirements. Both question-tier/advisory: the LLM can only re-word a nudge, never block or vote. LLM invocation failure -> None (inconclusive, retry).
  - Runs in main.py AFTER the inconclusive gate (unlike checks 1-6): its escape hatch spends tokens, wasted on a pass that can't act. Its own None gets the gate's treatment (post nothing, persist nothing, retry).
* **Live iteration on the trigger MP (#507660, dry probes):** mechanical layer correct first try (devel handled via task table, unhandled=[resolute], ~zero cost when clean). The LLM initially answered `not-stated` because it had no idea "resolute" is Ubuntu 26.04 -- recent codenames postdate any model's training -- so "plucky 25.04+ carries the workaround" didn't read as covering it. Fixed by labeling each queried series with its release version (`resolute (Ubuntu 26.04)`, threaded from `supported_series_ordered`) and telling the prompt implicit coverage ("fixed in 25.04 and later") counts. The trigger bug's text remains genuinely borderline (names plucky and questing, never resolute, no "and later") and the verdict flips between runs -- accepted: both branches are advisory-tier and ask the human for essentially the same action.
* **Discussed, deliberately advisory-only:** requiring a task to exist for every newer supported series would fire on nearly every SRU (nominating needs privileges); intermediate stable series get the same handled-or-text-says-fixed treatment as devel rather than a hard requirement.
* 307 tests (16 new in test_sru_newer_series.py).

## 59. Skip the Feature-Freeze Classification for SRU-Targeted MPs
**Date:** 2026-07-11
* **Problem (seb128's SRU backlog from the libp11 deep-dive, journal #55/#58):** #52 made the FF classification question conditional on the date (`release_schedule.is_after_feature_freeze()`), but Feature Freeze is a devel-series concept -- an SRU targets an already-released series where FF doesn't apply, so an SRU MP reviewed during freeze would get a pointless "will need an FFe" question (and potentially a wrong verify-tier FFe bullet).
* **Fix:** new `LLMReviewer._targets_stable_series(lp_obj)`: parses the MP's target branch with `_MP_TARGET_SERIES_RE` (same shape as `checks._TARGET_SERIES_RE`, duplicated by hand since checks imports this module and can't be imported back). `ubuntu/devel`, unparseable targets (Debian merges), and an explicitly-named series that IS the current devel codename are all False; the devel-codename comparison uses `archive_lookup.devel_codename(self.lp)` and **fails toward True** (skip the question) when it can't be looked up -- an explicitly-named series target is almost always an SRU, and the only cost of a wrong True is skipping an advisory-only question. `check_feature` is now `after_freeze AND not SRU-targeted`.
* Symmetric belt-and-braces already existed: the FFe bullet is appended only `if check_feature`, so even a stray `feature: yes` in the model's reply can't produce an FFe finding on an SRU.
* 309 tests (2 new). No live trigger to verify against until Feature Freeze (currently pre-freeze, so the date gate skips the question everywhere anyway) -- the change is mechanically covered by tests.

## 60. Direct Upstream-Source Edits Must Be debian/patches Patches
**Date:** 2026-07-11
* **Request (seb128, live nux MP #508190):** a common feedback case the bot didn't handle -- the MP edited `NuxGraphics/IOpenGLFrameBufferObject.cpp` directly instead of adding a patch under debian/patches. Policy: https://ubuntu.com/project/docs/contributors/bug-fix/apply-the-fix/ ("changes must be managed via patches"). Notably the trigger MP also carried NO new changelog stanza, so the LLM content review skipped it and the whole pass was silent.
* **Design (plan approved):** new deterministic Check 8 `check_direct_source_edit`, incomplete tier (unambiguous written policy + deterministic evidence, per seb128). Detection reuses the memoized diff and `llm_reviewer._split_debian_diff`: any file outside debian/ = a direct source edit. Silent exemptions, each erring toward not bouncing:
  - **merge MPs** (`_is_merge_proposal`): importing upstream changes is their job;
  - **new upstream version**: the stanza's upstream component differs from the entry below it in the changelog hunk (new `_old_changelog_version` reads it from the context lines);
  - **native packages**: no Debian revision in the version (new `_upstream_component` -> None) -- from the new stanza when present, else from the version published in the target series (covers the trigger's no-stanza shape; archive lookup failure -> inconclusive). Proper nativeness classification via `debian/source/format` is **backlog** (seb128: "not common and a bit complicated").
* **Backlog added (seb128, same session):** a missing debian/changelog stanza on a fix MP is its own common-feedback gap -- the nux MP would today produce only the patches finding, nothing about the absent changelog entry. To design fresh (STATUS item 42).
* **Live-verified** against the trigger MP: fires with the right file named; `_is_merge_proposal` correctly said not-a-merge, nativeness fell back to the archive version. 320 tests (11 new in test_direct_source_edit.py).

## 61. Fix MPs Must Add a debian/changelog Entry
**Date:** 2026-07-11
* **Request (seb128, the "tomorrow" item from #60):** the nux trigger MP #508190 carried no changelog change at all -- Check 8 now bounces the direct source edit, but nothing tells the submitter they also need a changelog entry. Every upload needs one.
* **Design (plan + wording approved):** new deterministic Check 9 `check_missing_changelog_stanza`, incomplete tier, pre-gate alongside checks 1-6/8. Fires only when debian/changelog is **completely absent** from the diff: a touched changelog with no added header line (e.g. appending bullets to an existing UNRELEASED entry) is deliberately clean -- `_new_changelog_stanza` can't see those as a new entry and bouncing them would be a false positive, so we err toward silence. Merge MPs exempt (reviewed on their own terms, always end with a reconstruct-changelog step). Missing/empty diff stays check 4's problem.
* **Wording (seb128's, iterated in review):** "The merge proposal doesn't add a `debian/changelog` entry describing the changes. Please add a new changelog entry with an incremented version number[, including an `LP: #nnn` reference so the bug is closed when the package is published] -- see https://ubuntu.com/project/docs/contributors/updating/commit-changes/#write-the-changelog-entry". Deliberate choices: "entry" not "stanza" (seb128: "stanza" is uncommon and opaque to non-native speakers); explicit doc anchor; the `LP: #nnn` clause appears **only** when a bug is linked to the MP or referenced in its commit message/description (`_mp_bug_numbers`: linked bugs first, else an `LP: #\d+` regex over both fields) -- "changes don't always come with a bug... often a good idea but not mandatory". Multiple bugs get plural wording. A failed linked-bugs API call is None/inconclusive (posting the no-bug variant when a bug exists would both misword the ask and destabilize the aggregate's content fingerprint).
* **Live-verified** on nux #508190: fires, correctly picks the no-bug variant (no linked bug, no LP: reference in commit message/description -- confirmed by direct inspection). The MP now gets both the debian/patches and the changelog bounce in one aggregate, matching what a human reviewer would write. 332 tests (12 new in test_missing_changelog_stanza.py).

## 62. Bug-Attachment Content Foundation (+ Check 8 for Debdiffs on Bugs)
**Date:** 2026-07-11
* **Problem (STATUS item 44, consolidating items 42/43 and older gaps):** bug-side checks only ever read attachment *metadata* (Patch flag, filename); nothing reads content, so every content rule (direct source edits, stale versions, changelog bug references, Rule B's "does the new attachment address the bounce") had no bug-side counterpart. Agreed to build ONE shared foundation, plan approved first.
* **Corrections from seb128 during planning:** the old "lpcli can't fetch attachment bytes" framing was a red herring -- deterministic code is Python and uses launchpadlib anyway (where `attachment.data.open().read()` just works), and canonical/lpcli#23 was resolved 2026-07-10 regardless. Size cap: 1 MB on the *decompressed* content, skip anything over ("we will probably not miss much in practice" -- real debdiffs are small; new-upstream contributions arrive as MPs/PPAs/tarballs, not debdiffs). The cap doubles as the gzip-bomb guard (`GzipFile.read(cap+1)` bounds the output, never trusting the compressed size).
* **New module `attachments.py`** (leaf import -- checks.py imports it, `_PATCH_FILENAME_RE` moved there as `PATCH_FILENAME_RE`):
  - `patch_attachments(bug)`: Patch-flagged or patch-named attachments;
  - `attachment_text(att)`: bytes -> text, gunzip by magic, tri-state str/None(retriable fetch failure)/False(over cap, undecompressable, or not diff-shaped);
  - `classify_diff(text)`: format-tolerant splitter -- **debdiffs are NOT git diffs** (`diff -Nru pkg-1.2/... `, version-dir path prefixes), so `llm_reviewer._split_debian_diff` can't parse them; file boundaries are `---`/`+++` pairs, first path component stripped. Returns debian_paths/other_paths/changelog_lines;
  - `review_target(bug)`: the NEWEST usable diff attachment (superseded iterations ignored; SRU bugs with per-series debdiffs may need an all-candidates variant later -- seb128), memoized per item like `diff_text`, reset in main alongside `reset_diff_lines_cache`.
* **First consumer: Check 8 bug-side** (`_direct_source_edit_bug`, dispatched from `check_direct_source_edit` for bug/bug_task resources). Key classification the MP side didn't need: only **debdiffs** (diff touches debian/) are judged -- a plain patch touching no debian/ file is a normal contribution shape (it's expected to BECOME a debian/patches patch at upload) and is never bounced. Exemptions mirror the MP path (merge bugs by title, new upstream version, native version) except no archive fallback: a debdiff without a parseable changelog stanza is an unexpected shape (debdiffs inherently diff two changelogs) -> skip rather than guess. Message reuses the shared `_direct_edit_finding` with "The attached debdiff edits ..." wording, incomplete tier (seb128).
* **Live-verified** on bug #2158304 (libp11): fetch + gunzip-path + classify worked and Check 8 was correctly clean (all changes under debian/) -- and the probe caught a real parsing bug: that debdiff separates paths from timestamps with *spaces*, not the POSIX tab, so timestamps leaked into paths until `_norm_path` cut at first whitespace.
* **Old-changelog refactor:** `_old_changelog_version_from_lines` extracted so both the MP hunk and the attachment's changelog section share the "entry below the new stanza" parse.
* 351 tests (19 new in test_attachments.py; `FakeHostedFile` grew a fail switch and now backs `FakeAttachment.data` too -- default content is a harmless plain patch so metadata-only tests stay silent under the new content checks).
* **Still on the foundation's backlog:** stale-version for patches, changelog-bug-reference parity, Check 9 parity (debdiff missing a changelog entry -- plain patches legitimately have none), Rule B's attachment step, SRU multi-debdiff coverage.

## 63. Changelog Bug-Reference Check for Debdiff Attachments
**Date:** 2026-07-11
* **Second consumer of the #62 foundation (plan approved):** `check_changelog_bug_reference` (#25) verified `LP: #nnn` closers only on MPs; a typo'd closer in an attached debdiff sailed through -- and a wrong closer both ships permanently in the released changelog and auto-closes a stranger's bug on publication.
* **Build:** almost pure plumbing. `_lp_bug_numbers_from_text` extracted as the citation-parsing core; `_bug_reference_verdict` extracted as the shared verification tail (per-bug load, `_bug_targets_package`, the confirmed-mismatch-fires-despite-other-lookup-failures / no-mismatch-plus-failed-lookup-goes-None semantics, and the Finding -- now parameterized by a `where` phrase: "the changelog" vs "the attached debdiff's changelog"). The bug path reads the entry via `attachments.review_target` (memoized -- free after Check 8) + `llm_reviewer._new_changelog_stanza`; the package comes from the entry's own header (what would be uploaded). Plain patches skip naturally (no entry). No merge exemption, same as the MP side. `host_bug` short-cut: citing the bug under triage (the common case) is checked against the object already in hand, no API call.
* **Live-verified** on bug #2158304: extraction correct (header parsed, package libp11) and the debdiff's stanza genuinely cites no LP bug -> clean skip. That no-closer shape is precisely the deferred advisory idea ("publication won't auto-close this bug") -- deliberately NOT built (seb128 plan review); candidate follow-up.
* **Test hygiene find:** FakeBugs share a self_link, so the #62 attachment memo leaked across test modules until test_direct_source_edit's setup also called `attachments.reset_cache()`. 358 tests (7 new).

## 64. Plain Code Patches on Bugs Must Become Debdiffs
**Date:** 2026-07-11
* **Request (seb128, reframing the "Check 9 parity" backlog):** on a bug we want a *debdiff*. A plain code patch (including git format-patch output) is a nice step, but sponsors won't turn it into a package update themselves -- that means writing the changelog, doing the packaging change, verifying the patch applies. So the plain patch IS the bounce case, with guidance to prepare a debdiff. This subsumes the "debdiff missing a changelog entry" parity idea (which would have been a rare shape) -- the common shape gets bounced with wording that already asks for both debian/patches and the changelog entry. No distinction for format-patch headers (seb128: no reason to treat them differently).
* **Check 10 `check_patch_not_debdiff`** (incomplete tier, deterministic, pre-gate, bug-side only): `attachments.review_target` (free after Check 8) + `classify_diff`; fires when the newest usable diff attachment touches NO debian/ file. Debian-touching diffs are debdiff-shaped and judged by Check 8/#63 on their merits. Silent skips: merge bugs, sync requests, needs-packaging bugs (nothing to debdiff against, #50 territory), bugs with an active linked MP (the review lives there; Rejected/Superseded MPs don't shield). Wording (seb128-approved): "The attachment is a plain code patch. Thank you for working on a fix! To be ready for sponsoring it needs to be turned into a source package update (debdiff): include the patch under `debian/patches` and add a new `debian/changelog` entry with an incremented version number describing the change -- see https://ubuntu.com/project/docs/contributors/updating/work-with-debian-patches/".
* **Live sweep of the full sponsoring queue (42 bugs, read-only):** zero fires and zero inconclusives; 17 bugs had usable diff attachments, ALL correctly classified as debdiffs (varied real-world naming/formats) -- so the clean path is live-validated broadly, the firing path by tests only until a plain patch shows up in the queue. Side effect: one end-to-end fixture needed debdiff-shaped content (FakeAttachment's default content is a plain patch, which Check 10 now correctly bounces -- the new behavior, not a regression).
* 369 tests (11 new).

## 65. Stale-Version Check for Debdiffs Attached to Bugs
**Date:** 2026-07-11
* **Fourth consumer of the #62 foundation (plan approved):** Check 6 (proposed version vs archive/queue, #27/#41/#43/#55/#56) was MP-only; the identical comparison applies to an attached debdiff -- only the input sourcing differs (seb128: "it's just how we get the candidate version which is tiny different").
* **Refactor:** the input-independent core -- archive compare, upload-queue race (#55/#56), historical-publication rescue (#43) -- extracted to `_stale_version_verdict(url, lp_client, package, proposed_version, proposed_entry, target_series, classify)`; the MP path passes `_classify_against_publication`, behavior-identical (existing Check 6 suite green throughout).
* **Bug path (`_stale_version_bug`):** package/version/entry from the newest usable attachment's stanza header; **target series from the stanza's own suite field** (that's where an upload actually goes; pocket suffixes `-proposed/-updates/-security/-backports` stripped; unknown suite e.g. UNRELEASED -> skip, validated against `supported_series_ordered`).
* **`_classify_against_publication_bug`:** matching content -> comment ("nothing left to sponsor" + publication URL) + unsubscribe ~ubuntu-sponsors, return "done" **with NO grace defer** -- seb128: the MP defer exists because git-ubuntu's importer races us to auto-close; the bug equivalent (Launchpad closing the task over the changelog's `LP: #nnn`) only runs when the upload reaches the release pocket, "which could take weeks... we can unsubscribe directly if uploaded". No rich-history diagnosis either (#49 is a git-import concern; debdiffs carry no git history). Different content -> the same-version-collision bounce.
* **Live sweep (42 queue bugs, read-only): five hits, all verified genuinely correct** -- #2148798 gnocchi + #2146605 ethtool + #2152688 backport-iwlwifi-dkms already published with matching content (release/-proposed/-updates pockets: the every-pocket lesson from #41 paying off), #2145103 libfprint a real same-version collision (a different ~24.04.7 landed in noble-updates), #2150202 gnutls28 genuinely stale (3.8.12-2ubuntu2 vs 3.8.13-1ubuntu1). Three queue-cleanup closes + two bounces waiting for the next write run.
* 377 tests (8 new).

## 66. Rule B: the Stale-Bounce Sweep
**Date:** 2026-07-11
* **STATUS item 1, the oldest designed-not-built feature, finally built** (plan re-approved with the #62 foundation in the picture). After the bot bounces a bug the ball is with the contributor; nothing ever followed up. New `sweep.py` pass, run after every `--all` queue pass (and standalone via `--sweep`), over state.db rows in WAITING_ON_CONTRIBUTOR whose URL is a bug -- deliberately only bugs THIS bot bounced (we hold the bounce reason and the mandate; human-bounced bugs stay human territory). MPs excluded: their lifecycle is a new push changing the facts fingerprint.
* **Reference time is Launchpad's own `bug_task.date_incomplete`** (newest across the bug's Incomplete Ubuntu tasks) -- authoritative, survives a lost state.db. Smoke-tested live: the field exists and is populated (item 1's precondition). Attachments carry no date of their own; `attachment.message.date_created` is the timestamp.
* **Decision ladder per bug:** (1) no Ubuntu task Incomplete anymore -> someone moved it on, skip. (2) new attachment since the bounce that is a *usable diff* (foundation's `attachment_text`; a log/screenshot doesn't count) -> flip Incomplete tasks back to New (new gated+audited `LPClient.set_bug_tasks_new`) -- silently: the next queue pass re-triages the new attachment on its merits (checks 8/10/#63/#65), no judgment duplicated in the sweep. (3) new non-service-account comments -> `LLMReviewer.review_bounce_response(bounce_reason, comments)`: yes -> flip to New (seb128 approved the LLM-triggered write: "we will adjust if needed after real testing" -- a wrong yes only re-queues for human review); no -> timer; LLM failure -> leave + retry, even past the deadline (never sweep over an unjudged response). (4) >30 days (`STALE_BOUNCE_AGE`) with nothing -> final comment (seb128-approved wording: "...please address the feedback and subscribe ~ubuntu-sponsors again to get back in the review queue") + unsubscribe, state DONE. (5) else wait.
* **Plumbing:** `bounce_reason` column added to state.db (ALTER-TABLE migration like `facts`; update_status leaves it untouched unless passed -- same contract); the bounce path now stores the aggregated findings comment there. Pre-#66 bounces have none -> the LLM step is skipped, timer-only. `state.bounced_bugs()` filters `+merge/` URLs out. Per-bug catch-all so one broken bug can't kill the pass.
* **Live-validated (dry-run):** `--sweep` runs clean on the real state.db (0 bugs today -- all 14 WAITING items are MPs; bug bounces are LLM-driven and rare so far). A synthetic probe against a real Incomplete bug (#1242403) exercised the whole path: loaded, picked the newest date_incomplete (25d), scanned comments, correctly landed in "under 30 days, wait". First real trigger will come once a bug bounce ages.
* 391 tests (14 new in test_sweep.py).

## 67. LLM Prompt Over Stdin + Vendor-Aware Path-List Cap
**Date:** 2026-07-11
* **Live crash on rust-sequoia-sqv +merge/502068** (4665 vendored files): the whole LLM prompt was passed to opencode as a single argv string, and Linux caps one argument at 128 KiB (`MAX_ARG_STRLEN`) -> `OSError: Argument list too long`. The prompt now goes over stdin (`subprocess.run(..., input=prompt)`; verified live that `opencode run` reads a piped message) -- the right transport regardless of size.
* **The prompt itself was also a token burner** (seb128's catch): the debian/ diff was already capped at 30 KB, but the "files changed outside debian/" listing was unbounded -- hundreds of KB of `rust-vendor/...` paths carrying zero review signal. New `_MP_OTHER_FILES_CAP = 50`; when over it, paths containing "vendor" are collapsed to a count *first* (seb128's suggestion) so any interesting stray file still fits under the cap, then the rest is truncated with a count. The prompt states what was filtered ("plus N files under vendored directories...") and tells the LLM not to flag anything as missing based on unlisted paths -- mirroring the existing debian-diff truncation note.
* **Trade-off accepted:** a substantial unmentioned change hiding past the cap in a non-vendor path is invisible to the LLM's consistency question; Check 8 already bounces direct upstream edits deterministically, so the path list is corroboration, not the primary defense.
* Re-ran the crashing MP end-to-end in dry-run: full pipeline through the LLM phase, aggregate produced. 394 tests (3 new in test_triage_mp.py).

## 68. Check 7: "Bug Text Says Fixed" Now Skips Instead of Advising
**Date:** 2026-07-11
* First `--interactive` sighting of #58's soft advisory (bug #2148507, u-boot-nezha) showed it asks the submitter to update the newer-series task table -- but nominating a bug to a series is a restricted Launchpad action most contributors can't perform, and the bug text already documents the situation for reviewers. seb128: skip rather than comment. The `stated_fixed` branch now returns False (clean); the "no indication the fix landed in newer series at all" advisory is unchanged -- there the concern is the fix itself, not task bookkeeping.

## 69. Check 7: Removed-Package Exemption
**Date:** 2026-07-11
* Follow-up to #68, seb128's observation on the same bug (#2148507, u-boot-nezha): the package was removed after noble, visible in rmadison -- a deterministic way to know no fix can or need land in resolute/stonking, better than relying on the bug text mentioning it. Before the LLM escape hatch, `archive_lookup.ubuntu_versions` is queried for the target series + every mechanically unhandled one; an unhandled series with no current publication drops out.
* **Introduction guard (seb128):** absence only reads as removal when the package IS published in the SRU's target series -- a package being introduced to Ubuntu (rare in an SRU) would be absent from the target too. Lookup failure or target-absent -> exemption not applied, fall through to the existing LLM path (no new inconclusive path).
* All newer series exempt -> silent skip, no LLM call; partial -> only the remaining series reach the LLM and the advisory. Live-verified on the trigger bug: both series exempted deterministically, Check 7 -> False. 397 tests (3 new).

## 70. Deterministic Bug Bounces Now Set the Tasks Incomplete
**Date:** 2026-07-11
* Found live in the first `--interactive` run over #65's verdicts (bug #2145103, libfprint same-version collision): the bounce comment posted but the tasks stayed open. `set_bug_tasks_incomplete` was gated on the LLM's INCOMPLETE verdict only -- deterministic checks couldn't produce bug-side blocking findings until #62-#65, so the gap was invisible before. Now any blocking finding on a bug/bug_task item sets the open Ubuntu tasks Incomplete. Matters doubly since #66: Rule B's sweep clock is `date_incomplete`, so an un-transitioned bounce would never be swept (its ladder reads "not Incomplete" as "a human moved it on").
* **Follow-up (same session):** the aggregate's closing line on bugs now says the status is being set to Incomplete and asks the contributor to set it back to New once addressed (`render_findings_comment(for_bug=True)`) -- seb128 picked "back to New" over "reopened" (Incomplete isn't closed) and over restoring the previous status; it matches what Rule B's sweep does when it flips a bug itself. MPs keep "please let us know!".

## 71. The MP-Redirect Must Point at a Real Sponsoring Venue
**Date:** 2026-07-12
* Found live in the --interactive run (gnocchi bug #2148798): check_nothing_to_sponsor's "review lives on the linked MP" redirect fired on a **Merged** MP against `~ubuntu-openstack-dev`'s packaging fork (`refs/heads/master`) -- a team's internal workflow, never a sponsoring-queue entry. Outcome (unsubscribe) happened to be right, rationale wrong twice over.
* mp_review now qualifies an MP only when: not Merged (locally -- the shared `_INACTIVE_MP_STATUSES` stays Rejected/Superseded since Checks 7/10 legitimately treat Merged as "handled"); its target branch follows the git-ubuntu convention (`ubuntu/devel`, `ubuntu/<series>[-devel]`, or `debian/sid`/`debian/experimental` -- seb128: a merge MP is a devel venue too); and that series is still open on the bug (`_bug_open_ubuntu_series`: plain `(Ubuntu)` task = the devel ask, series tasks by codename; statuses in `_CLOSED_TASK_STATUSES` don't count). devel-codename lookup failure -> None (retry), non-qualifying MPs still shield the no_patch close (left for a human).
* **No pipeline reorder needed for the better rationale**: with the fork MPs disqualified, Check 6 (#65) reaches the attachment and closes with "already uploaded as `gnocchi 4.7.0+git...-0ubuntu2`, nothing left to sponsor" -- the exact conclusion seb128 asked for, live-verified in dry-run. 404 tests (6 new).

## 72. Bug-Side Human-Engaged + Security-Sponsors Awareness
**Date:** 2026-07-12
* Found live (mapserver security bug #2069291): the no_patch close was about to talk over an active conversation -- the fix was being worked out in the comments (PPA links, CVE patch lists) with sponsors participating. Two decisions from seb128:
* **Bug-side human-engaged (the anchor #35 left open, now closable via the #62 foundation):** `check_human_engaged` covers bugs -- submitter is the bug's reporter, the anchor is the newest usable diff attachment's upload date (`review_target` + `attachment.message.date_created`; a new debdiff resets the conversation like a new push), no attachment/date means any qualifying comment counts (err toward quiet). SERVICE_ACCOUNTS excluded as on MPs. **The split:** besides the findings aggregate (which main.py's existing consult now suppresses bug-side automatically), the no_patch close consults it too -- an engaged reviewer contradicts "nothing is happening here"; archive-fact closes (already uploaded/released, mp_review) stay unaffected. Consequence: an unreadable comment history now makes the no_patch close inconclusive (retry) instead of closing blind.
* **~ubuntu-security-sponsors items are triaged normally** (seb128: "security uploads are similar, if we spot anything wrong we should still mention it" -- posting and task statuses work fine, it's a normal bug). The one thing the bot can't do is unsubscribe that team (not a member); unsubscribe_sponsors now logs when the team is also subscribed so the operator knows the bug stays in the security queue. **Backlog: get ~ubuntu-sponsoring-bot added to ~ubuntu-security-sponsors once the bot has proven itself** (seb128 to arrange).
* Live-verified on the trigger bug: ~seth-arnold's comments detected, no_patch suppressed, aggregate suppressed, nothing posted. 409 tests (8 new).

## 73. Engaged Human Skips the Token-Spending Phases
**Date:** 2026-07-12
* seb128 on the #72 live run: why spend Check 7's LLM call + the SRU-template review on bug #2069291 when engagement was already known and the end of the pass would suppress everything? The #35 "suppression never skips evaluation" placement was right when engagement was only consulted lazily at the end; #72 changed the economics.
* `check_human_engaged` is now memoized per item (`reset_human_engaged_cache`, reset with the other per-item memos) and consulted after the deterministic checks, before Check 7 and the LLM phase: engaged -> suppress immediately, facts persisted, tokens spared. **Carve-out:** sync-shaped bugs (`checks.is_sync_shaped`, wrapping `llm_reviewer._is_sync`) keep their LLM phase -- its SYNCED outcome is an archive-fact close that must never be skipped. Deterministic checks 1-6/8-10 still always run (cheap, closing tiers must fire). None (unreadable history) falls through -- only the end-of-pass consult decides whether that matters.
* Cost note: the early consult adds one comments fetch per item, but it's exactly the item shapes where an LLM spend was imminent that benefit; generic non-SRU/non-sync bugs never queried the LLM anyway.
* **tests/conftest.py introduced:** autouse fixture resets ALL per-item memos (diff lines, attachments, human-engaged) before every test -- replaces the per-module setup_function boilerplate that each new cache had to remember (the #62 cache-leak rule, now structural). Preexisting lint debt in test_attachments.py cleaned; `make lint` green again.
* Live-verified on the trigger bug: 21.5s/2 LLM calls -> 3.2s/0 LLM calls, same suppressed outcome. 409 tests.

## 74. Walk the queue newest-first (2026-07-13)

* seb128: the sponsoring report is sorted oldest-first, so frequent runs
  spend the start of every pass on old, fact-unchanged skip entries while
  the fresh (interesting) items sit at the end. Reverse the order.
* We own the report and its sorting, so `process_queue` simply iterates
  `reversed(data)` rather than re-sorting on `date_queued` (MM/DD/YY
  strings) client-side. Per-item outcomes are order-independent (the
  facts gate decides), this only changes when interesting items surface.
* Follow-up idea (backlog 5c): add a "most recent update" timestamp per
  entry on the report side, enabling incremental "what changed since the
  last pass" runs instead of full-queue walks.

## 75. Check 1 closes silently (2026-07-13)

* Trigger: giflib sync bug #2158776, sponsored minutes earlier by seb128;
  the bot proposed a "request appears complete... unsubscribing
  ~ubuntu-sponsors" comment on the freshly Fix Released bug.
* seb128: a bug with no open task / Fix Released is a plain skip -- it
  drops off the next sponsoring-report build by itself, the comment is
  noise, and unsubscribing makes no difference since fix-released items
  aren't included in the report anyway.
* `check_administrative_state`'s bug branch now mirrors its MP branch:
  log + return True, no comment, no unsubscribe. Status stays DONE with
  facts persisted (no write needed, so nothing to gate on -- same as the
  Merged-MP path). test_admin_check.py's harness now asserts the check
  never writes.

## 76. Queue-membership guard: only write to actually-queued bugs (2026-07-13)

* Trigger: seb128 mistakenly ran --url on bug #2160299 (the bug linked
  from unity MP #508187, itself the real queue entry); the mp_review
  close proposed a "cleaning up the queue" comment plus an unsubscribe of
  a team that was never subscribed.
* seb128: direct subscription is the only way onto the report, so check
  ~ubuntu-sponsors is subscribed before suggesting to unsubscribe it.
* Guard placed at triage level, right after load_url (before build_facts):
  `checks.check_sponsoring_team_subscribed` -- bugs need a DIRECT
  ~ubuntu-sponsors or ~ubuntu-security-sponsors (#72) subscription; MPs
  always pass (they queue via review-request mechanics). Not subscribed ->
  not a sponsoring request: skip, write nothing, persist nothing. Lookup
  failure -> None, skip and retry (#28 convention).
* Mode split (seb128 wondered about --force as the escape hatch; agreed
  risk of `--force --yes --url` noise was worse): the bypass keys on the
  WRITE MODE instead -- dry-run performs no writes, so it warns and
  proceeds, staying usable as a "what would the bot do on this bug"
  probe. --force keeps meaning only "ignore the facts cache".
* Belt: unsubscribe_sponsors itself silently no-ops when ~ubuntu-sponsors
  isn't subscribed (mid-run race; lookup failure falls through to the
  normal prompt -- worst case a no-op attempt).
* In --all runs items come from the report so the guard is a pure race
  guard there; cost is one subscriptions fetch per item that got past
  load. FakeBug grew a subscriptions field (defaulting to ~ubuntu-sponsors
  so existing tests kept their meaning); FakeTriageClient grew mode.

## 77. Authoritative nativeness for Check 8: the .dsc Format field (2026-07-13)

* Trigger: unity MP #508187 -- Check 8 would bounce its direct source
  edits, but unity is `3.0 (native)` (debian/source/format), where source
  edits are exactly how changes are made (dpkg-source(1)). The existing
  "no Debian revision" version heuristic misjudged it: unity is native
  WITH a revision (7.7.1+26.04.20260306-0ubuntu3), a buggy-but-real case.
* Options seb128 tabled: (a) keep the version heuristic and fix unity's
  changelog -- rejected as the deciding signal, unity proves it lies;
  (b) fetch debian/source/format -- most authoritative but needs base-
  branch content we don't have (the file isn't in the diff); (c) archive
  source files (native = tarball + dsc, no .debian.tar/.diff.gz). Poking
  at (c), seb128 found the published .dsc itself carries `Format:` --
  adopted as the primary signal: it's the exact declaration dpkg-source
  obeys, and the .dsc URL comes free from the same sourceFileUrls()
  listing.
* `archive_lookup.is_native_source(lp, package, series)` -- tri-state:
  `3.0 (native)` -> True, `3.0 (quilt)` -> False; `Format: 1.0` is
  ambiguous BY DESIGN (native iff no .diff.gz), so 1.0 or an unreadable
  Format tiebreaks on the file names; no publication / lookup / .dsc
  fetch failure -> None (never guess). Plain line scan tolerates the PGP
  clearsign wrapper.
* Consulted LAZILY in Check 8, both paths, only once the diff would
  otherwise bounce: MP path (package from the MP, series from the target
  branch) and bug-debdiff path (package/suite from the stanza header,
  same signal as _stale_version_bug; unknown suite -> skip). The version
  heuristic and the no-stanza archive-version fallback are gone -- the
  cheap deterministic exemptions (merge, upstream bump) still run first.
* Caveat accepted: the verdict reflects the currently PUBLISHED package;
  a proposal flipping native<->non-native would be misjudged (rare,
  deserves human eyes anyway).
* Live: unity #508187 now exempt (`Format='3.0 (native)'`); control nux
  #508190 still bounces, exercising the 1.0-tiebreak (.diff.gz present).
  Closes the #60 "proper nativeness classification" backlog line. 426
  tests.

## 78. Privileged helper: bot leaves ~ubuntu-sponsors (2026-07-13)

* seb128 realized on the nux bounce: MPs sit in the sponsoring report
  because ~ubuntu-sponsors is a requested reviewer, and when a MEMBER of
  that team reviews, the team's review slot is claimed and the MP drops
  from the report. The bot joined the team on 2026-07-09 (for the bug
  unsubscribe 401) -- so every bot vote silently and PERMANENTLY removes
  the MP from the queue: nothing un-claims the slot when the contributor
  pushes a fix, and no human sponsor ever sees it again.
* Options: (A) bounce without a vote; (B) vote + re-request the team
  review -- dead: Launchpad offers no way to request review on an MP you
  don't own; (C) accept the drop + Rule-B-style re-request -- same API
  wall; (D, seb128's, chosen) the bot LEAVES ~ubuntu-sponsors so its
  votes are ordinary community reviews that don't claim the slot, and
  the one action that genuinely needs membership -- unsubscribing the
  team from a bug -- is delegated to a privileged helper with its own
  token from a member account (interim: a personal seb128 token; later a
  dedicated helper account, which is also the natural future member of
  ~ubuntu-security-sponsors, reframing backlog 5b).
* Helper = SUBPROCESS (privileged_helper.py), not a second in-process
  launchpadlib session: seb128 has seen launchpadlib state confusion
  between sessions; a process boundary isolates credentials/cache by
  construction, and objects can't cross sessions anyway (the helper
  re-loads the bug by id). Contract: exit 0 = performed, else failed
  with stderr; all mode gating stays in the CALLER (LPClient._decide
  runs before the helper is ever invoked); helper failure -> outcome
  "error" -> facts withheld, retried (#36). Env:
  SPONSORING_BOT_HELPER_LP_CREDENTIALS / _LP_CACHE (default
  ~/.cache/ubuntu-sponsoring-bot-helper/). Credentials file present =
  delegation on; absent = direct call (transition behavior while the
  bot is still a member).
* Caveat surfaced: the unsubscribe is NOT anonymous -- the bug activity
  log records "removed subscriber" attributed to the helper account
  (no comment/notification though). seb128 accepted for the interim.
* tests/conftest.py pins _helper_configured() to False (autouse):
  otherwise tests would start spawning real subprocesses the day real
  helper credentials appear on the host.
* Follow-ups: seb128 removes the bot from ~ubuntu-sponsors and
  authorizes the helper token (first helper invocation triggers the
  OAuth flow -- container text-browser gotcha applies); after the
  switch, verify a non-member bot vote really leaves the MP on the
  report, and watch private-bug loads (team membership may have been
  granting visibility).

## 79. needs-packaging: uploaded/published means nothing left to sponsor (2026-07-13)

* Trigger: bug #2158959 ([needs-packaging] cloud-hypervisor) -- ~skia
  sponsored the upload (comment "Sponsored: dput ubuntu ..."), the package
  sits in stonking's NEW queue, but the bot only saw "needs-packaging bug
  with a PPA link, leave for a human" and (post-#73) an engaged human.
  seb128: the "someone said they uploaded" comment is hard to automate,
  but the stonking NEW queue is checkable -- this should close as
  "uploaded, unsubscribe sponsors".
* Live probe first: title convention `[needs-packaging] <source>` gives
  the package name; `series.getPackageUploads(name=..., exact_match=True)`
  finds the queue entry without knowing the version.
* `_needs_packaging_uploaded` in check_nothing_to_sponsor's
  needs-packaging branch, BEFORE the #50 PPA-link leave-for-human:
  package published in devel (ubuntu_versions) OR any upload of it in
  devel's queue (upload_in_queue grew version=None = any version) ->
  comment + unsubscribe, new "uploaded" outcome (DONE). Unparseable
  title -> fall through to the old paths; any lookup failure -> None.
  Task statuses untouched (NEW review/publication isn't the sponsor
  queue's business). Archive-fact close: the engaged-human split (#72)
  deliberately does NOT suppress it -- the trigger bug's engaged human
  IS the sponsor who uploaded.
* Unlike #55's silent defer for queued SRUs this closes outright;
  seb128 on the rejection worry: the uploader gets the rejection email
  and the archive admin may comment on the bug. The closing comment
  still explains re-subscribing to re-enter the queue.
* Live-verified on #2158959 (dry-run): "cloud-hypervisor 52.0-0ubuntu1
  has been uploaded and is waiting in the stonking NEW queue..." 437
  tests.

## 80. ~brian-murray is a service account (2026-07-13)

* On bug #2158959 the engaged-human check counted a ~brian-murray comment
  as a reviewer engaging -- but it's the needs-packaging Wishlist
  automation ("*** This is an automated message ***",
  wiki.ubuntu.com/QATeam/Specs/NeedsPackagingBugs). seb128: Brian moved
  to a new company and isn't active in Ubuntu anymore; the automation
  still uses his token. Simplest fix: add the account to
  checks.SERVICE_ACCOUNTS.
* Backlog 5d: remove it from the list once seb128 moves the automation
  to a dedicated account. Until then a genuine comment from the account
  would (wrongly but harmlessly -- the bot just stays chattier) not
  count as engagement.

## 78 addendum: helper `login` subcommand (2026-07-13)

* Live gap on the first #79 interactive write (bug #2158959): comment
  performed, unsubscribe 401'd via the bot's own token -- the helper
  never ran, because delegation activates only once the credentials file
  exists, and the file could only be created BY the helper: chicken-and-
  egg. seb128 expected a credential prompt.
* `privileged_helper.py login`: one-time, write-free OAuth flow storing
  the token (container text-browser gotcha applies), after which
  delegation is active. Setup step documented in STATUS.

## 81. Check 1: Fix Committed unsubscribes, Fix Released stays silent (2026-07-14)

* Trigger: bug #2159516 (xdg-desktop-portal-wlr SRU, uploaded by seb128,
  task Fix Committed, sitting in the SRU queue) -- #75's silent close
  left it in the queue. #75's premise ("resolved bugs drop off the next
  report build") is only true for Fix Released: confirmed live, the bug
  was still in the report. A Fix Committed SRU waits in -proposed for a
  week+, listed the whole time unless ~ubuntu-sponsors is unsubscribed.
* Refinement: all-closed-and-landed with ANY relevant task Fix Committed
  -> comment + unsubscribe ("uploaded and is awaiting release"); all
  landed tasks Fix Released -> #75's silent skip stands.
* Comment-or-just-unsubscribe was discussed (the sponsor usually already
  commented "uploaded"; an engaged-aware variant B was on the table):
  seb128 chose ALWAYS COMMENT (A) -- a bit verbose, but people should
  understand what the bot is doing, at least at the beginning, to avoid
  pushback; sponsors who dislike it can unsubscribe the team themselves
  when uploading.

* #81 wording review (seb128, on the interactive prompt): the task-status
  summary "(pkg (Ubuntu): Fix Committed)" made the post longer without
  adding value -- the bug page shows the statuses. Dropped from the
  comment; the log line keeps it.

## 82. mp_review: series coverage, not first-match (2026-07-14)

* Trigger: libinput bug #2156749, an SRU targeting noble/resolute/
  stonking (+devel task) with one MP per series. The proposed comment
  quoted the first qualifying MP's URL as "the" review venue -- wrong
  with three MPs, and the check never verified the OTHER open series had
  MPs at all. Partial coverage (e.g. two series with MPs, the third's
  fix only a debdiff on the bug) would have silently dropped that series
  from the report by unsubscribing the bug.
* Fix: collect ALL qualifying MPs (active, git-ubuntu venue, review
  signal) and close as mp_review only when every series the bug still
  asks sponsoring for is covered; partial coverage -> leave for a human
  (debug log names the uncovered series). Review signal required per
  covered MP (an MP without ~ubuntu-sponsors as reviewer isn't a queue
  entry; closing the bug would lose that series' request).
* Found during live verification: a 'devel'-venue MP and the devel
  codename's series task are the same upload -- #2156749 has both the
  plain (Ubuntu) task and a Stonking task open, and the ubuntu/devel MP
  is the stonking fix. Either devel spelling now covers both asks;
  devel-codename lookup stays lazy (only on a devel/codename mismatch).
* Wording (seb128): generic and singular/plural-aware -- "reviewed on
  the merge proposal(s) linked to this bug", no URL; the links are on
  the bug page already and quoting one of several is misleading.

## 83. Supported series from distro-info, not Launchpad statuses (2026-07-14)

* Trigger: rclone MP #508341 (jammy SRU) -- Check 7's advisory asked for
  the fix in "questing, stonking", but questing (25.10) is EOL.
  `supported_series_ordered` filtered Launchpad series on status
  Supported/Current Stable Release/Active Development, and Launchpad's
  status flip is manual and lags EOL (live probe: questing still
  'Supported'; focal/bionic/xenial/trusty too, via ESM). #58 had noted
  the ESM noise was harmless because callers only look NEWER than the
  target -- an interim release going EOL sits between stable targets and
  broke that assumption.
* Fix (seb128: use the command): the series table now comes from
  `ubuntu-distro-info --supported` (+ `--release` for the version
  labels, ' LTS' stripped), i.e. distro-info-data's real EOL dates.
  Output is already chronological with devel last; misaligned/empty
  output or a failing command -> None (tri-state). The `lp` parameter
  stays so callers don't care about the source. `_distro_info()` is the
  subprocess seam; conftest pins it (host data independence), like the
  privileged-helper pin.
* Ripple accepted: debdiff suite validation (stale-version, Check 8
  bug-side) now treats an EOL suite as unknown -> left for a human,
  which is the right shape for "proposing an upload to a dead series".
* Also confirmed on the trigger (seb128's question): noble/resolute read
  as covered through the SRU bug's linked per-series MPs
  (`_series_evidence`), not the report; only stonking is legitimately
  flagged now.

## 84. Target-series parsing: git-ubuntu pocket branches (2026-07-14)

* Trigger: nano MP #508284, a jammy SRU targeting
  `refs/heads/ubuntu/jammy-updates`. `_TARGET_SERIES_RE` only knew
  `ubuntu/<series>[-devel]`, so the target "didn't parse" and
  `_target_ubuntu_series` fell back to devel (that fallback is for
  Debian merge MPs, #27/#41): stale-version compared the jammy upload
  against stonking's 9.1-1 and bounced a fine 6.2-1ubuntu0.3, and
  Check 7 said "targets devel; not an SRU". Earlier SRUs all targeted
  `ubuntu/<series>[-devel]`, which is why this never fired before.
* Fix: the regex accepts the pocket suffixes
  (-devel|-proposed|-updates|-security|-backports). Consistent for all
  four users: stale-version/Check 8 series, Check 1b venue matching,
  Check 7 SRU detection and series evidence -- in each, the series a
  pocket branch names is what matters.
* Whether targeting a pocket branch instead of `-devel` deserves a
  retargeting advisory is deliberately NOT decided: seb128 wants to
  understand the difference first (backlog 5e); the bot stays silent
  about the branch choice.

## 85. Check 7 wording: assertive, still advisory (2026-07-14)

* Trigger: same rclone/nano review round -- seb128: the wording "there is
  no indication that the issue is fixed... if it is already fixed there,
  please update the bug tasks... otherwise the fix should be uploaded"
  read as optional, when SRU policy actually requires it.
* Confirmed the finding stays question-tier/no-vote (the evidence really
  is soft: the check only reads bug-metadata proxies, not whether the fix
  landed; see #58's original reasoning) -- but the WORDING should be
  unambiguous that checking and reflecting the status is a must, not a
  suggestion. New text: "It seems like this bug isn't fixed in the newer
  Ubuntu series ({series}) yet, which SRU policy requires (...). Please
  check whether it's fixed there, and reflect the status clearly in the
  bug description (and the bug tasks, if you have the rights to nominate
  them). If it isn't fixed yet, the newer series should be updated before
  this SRU." The silent "bug text already says it's fixed" branch is
  unchanged (seb128: "it should stay silent, it is likely to be correct").

## 86. SRU template check reaches MP-linked bugs too (2026-07-14)

* Trigger: same nano MP #508284 -- seb128 noticed the bug behind an SRU MP
  had no SRU template at all (just a reproduction recipe), and the bot
  said nothing. `review_sru_template` only ever ran from `triage_bug`
  (the `is_sru` branch), which only fires when the BUG itself is the
  queue entry -- an SRU sponsored via its MP never got this check.
* Fix: new `LLMReviewer._sru_template_check_for_mp`, called first thing
  in `triage_mp`. For an SRU-shaped MP (`_targets_stable_series`), reads
  `lp_obj.bugs` and runs `review_sru_template` against EVERY linked bug's
  description (seb128: "they all need to match [the] requirement... list
  the ones which don't" -- one good bug doesn't excuse another's blank
  template). Any failure -> `("INCOMPLETE", comment)`, same tier/vote as
  a bug-side SRU template bounce, returned immediately -- the changelog-
  quality/consistency LLM call is skipped entirely (nothing else is worth
  reviewing, or worth the tokens, until the description itself is fixed;
  same reasoning as #59's FF-question skip for SRU MPs). A single linked
  bug reuses the bug-side wording verbatim; multiple bugs get a
  "the following need work" listing naming only the failing ones by id.
  Read failure on `lp_obj.bugs` logs and returns None (skip, don't block)
  -- `triage_mp` runs past the inconclusive gate already and has no
  tri-state None convention wired in, unlike the deterministic checks.
* Also fixed while touching this: `llm_reviewer._MP_TARGET_SERIES_RE` is
  a hand-kept duplicate of `checks._TARGET_SERIES_RE` (this module can't
  import checks) and had the same #84 pocket-branch gap -- an SRU MP
  targeting `ubuntu/jammy-updates` wouldn't have been recognized as
  SRU-shaped for this check either. Same fix applied.
* Live-verified on the trigger: the SRU template failure now blocks with
  vote=Needs Fixing, alongside Check 7's (#85-reworded) advisory in the
  same aggregate. 459 tests (24 new in test_triage_mp.py).

## 87. Check 7 kind=verify + SRU template doc link (2026-07-14)

* Trigger: same nano MP round -- despite #85's assertive wording, the
  finding still rendered under "Nice to have (non-blocking... address
  them now, before a sponsor reviews this, or in a future contribution)"
  because it carried `kind="advisory"`, whose bucket header directly
  contradicted the new wording. seb128: "didn't we agree to remove
  that?" -- we hadn't touched the bucket, #85 only reworded the finding
  text.
* Fix: `kind="verify"` instead of `"advisory"` -- the existing "Please
  verify (not confirmed -- if any of these are real they'd need fixing,
  but the automated review isn't confident enough to block on them)"
  bucket is actually the accurate description of Check 7's epistemic
  state (soft bug-metadata evidence, could be a real policy violation),
  and drops the "non-blocking, nice to have" framing entirely without
  bumping the tier or adding a vote.
* Also added the canonical SRU bug-template doc link
  (https://ubuntu.com/project/docs/SRU/reference/bug-template/
  #reference-sru-bug-template) to both #86 wrapper comments (bug-side
  `triage_bug` and the new MP-side `_sru_template_check_for_mp`, single-
  and multiple-bug variants).
* Live-verified on the trigger MP: the newer-series item now renders
  under "Please verify", the template bounce links the doc. 459 tests
  (1 updated).

## 88. Bot self-subscribes to bugs it comments on (2026-07-14)

* Request (seb128): "so I can see how sponsors/reporters react to the bot
  activity" -- follow-up emails on a bug the bot touched. No MP equivalent
  needed: a review vote already adds a review slot/notification there
  (distinct from #78's concern, which was a TEAM membership vote claiming
  the team's slot -- an individual account subscribing to a bug has no
  such side effect).
* Design: `LPClient._subscribe_self(bug, target)`, called right after
  `newMessage()` succeeds in `comment()`'s bug branch (MPs untouched).
  Applies to every bug comment, any tier -- closing, incomplete, question
  -- per seb128 ("any"). No separate `--interactive` confirmation: it
  runs only once the user already approved posting the comment, same as
  an MP vote's review-slot side effect isn't separately confirmed either.
* Best-effort, NOT tied to write-effectiveness/facts persistence: a
  subscribe failure logs a warning but doesn't make the comment's outcome
  anything other than "performed". Deliberate: the dedup check
  (`_already_posted`) short-circuits BEFORE this code path on any later
  run once the comment text already exists on the bug, so gating facts
  on subscribe success would produce a retry loop that can never actually
  retry the subscribe -- worse than just accepting the rare failure.
* 464 tests (6 new in test_write_modes.py). Live-confirmed real Launchpad
  bug objects expose `.subscribe(person=...)`.

## 89. SRU template wording: fixed wrapper + terser LLM reason (2026-07-14)

* seb128 disliked the SRU-template bounce's verbose, self-restating text
  ("It is missing the required sections... While it contains... it lacks
  ...") and proposed a tighter merged sentence -- but his exact wording
  hardcoded bug-specific content ("a reproduction recipe and upstream fix
  are present"), which only holds for THIS bug.
* Split the fix: the WRAPPER is now fixed and generic ("This looks like
  an SRU, but the bug description doesn't follow the official SRU bug
  template ({link}). {reason}"), used identically by all three call sites
  (bug-side `triage_bug`, MP-side single-bug and multi-bug variants in
  `_sru_template_check_for_mp`). The LLM's `reason` field is reworded
  (`review_sru_template`'s prompt) to produce ONE short factual sentence
  -- which sections are missing/inadequate, and what's present that
  doesn't substitute for them -- instead of restating the general SRU
  requirement (the wrapper already says that).
* Live-verified on the nano MP trigger: "...doesn't follow the official
  SRU bug template (...). Missing [Impact], [Test Plan], and [Where
  problems could occur] sections; a reproduction recipe and upstream
  patch reference do not substitute for these required sections." No
  test breakage (existing assertions were substring-based). 464 tests.

## 90. Check 11: `~ppaN` version suffix (2026-07-14)

* Request (seb128, live ipmiutil MP #508280: `3.2.2-1ubuntu1~ppa2`): a
  `~ppaN` suffix identifies a PPA build and has no business in an archive
  upload -- unambiguous, deterministic, confident enough to be a "please
  fix" bounce, not advisory.
* First narrow step toward the fuller backlog item (STATUS.md 5f):
  validating the whole version-string convention
  (ubuntu-project-docs/.../version-strings.md), possibly building on a
  colleague's `ubuntu-lint` dput hook
  (`check_sru_version_string_convention()`) rather than reimplementing
  it -- `~ppa` alone is common and unambiguous enough to catch on its
  own first, without waiting on that larger design.
* New `checks.check_ppa_version_suffix` (Check 11), same input-gathering
  as `check_stale_version`: the MP's new (top) changelog stanza
  (`_proposed_changelog_entry`, reused) or a bug's newest usable diff
  attachment's new stanza (`attachments.review_target` +
  `llm_reviewer._new_changelog_stanza`, same pattern as
  `_stale_version_bug`/`_direct_source_edit_bug`). `_PPA_VERSION_RE`
  (`~ppa`, case-insensitive) against the proposed version string.
  Deterministic, pre-inconclusive-gate, wired in main.py right after
  Check 10. Returns an incomplete Finding, False (no ~ppa, or nothing to
  check -- no stanza, wrong resource type), or None (diff/attachment
  fetch failed -- retriable).
* Live-verified on the trigger MP: fires with the exact version and a
  link to the version-string doc; a first --force run returned None
  once (transient Launchpad blip on the diff fetch, correctly retried
  rather than cached as clean) before firing cleanly on retry. 473 tests
  (9 new in test_ppa_version_suffix.py).

## 91. New-bug grace period (2026-07-15)

* Request (seb128): "can we skip bugs that have been opened for less than
  10 min? ... the rationale is to avoid [commenting] while the submitter
  might still be working on the report (things like referencing PRs,
  targeting for series, etc can't be done from the new bug form so will
  be done after posting)".
* `main._triage_url`: new guard right after the #76 queue-membership
  guard, before `build_facts`. Bugs only (an MP's diff/branch is already
  complete when created, unlike a bug's report). `_NEW_BUG_GRACE =
  timedelta(minutes=10)`, compared against `now - bug.date_created`.
  Under the grace period: write modes skip (nothing persisted, retried
  next run, same shape as #76); `--dry-run` proceeds with a warning (no
  writes, useful to preview). A read failure on `date_created` is
  inconclusive (skip, retry), not "assume old enough".
* `tests/fakes.py`: `OLD_ENOUGH` constant + `FakeBug.date_created`
  (defaults to `OLD_ENOUGH` so every pre-#91 test is unaffected).
  479 tests (6 new in test_new_bug_grace_period.py).

## 92. Bug status writes: transitionToStatus was never real (2026-07-15)

* Trigger: alsa-lib bug #2159614, the first real Incomplete write this bot
  ever attempted for real (every earlier bug-status write in `audit.jsonl`
  had been `dry-run` or `declined` -- this masked the gap since design
  #17). Comment posted fine (real write, "y" approved); the status write
  failed: `object has no attribute 'transitionToStatus'`.
* Live-probed (read-only) with the bot's own authenticated session: the
  operation is absent on EVERY bug task checked (dmidecode, autopkgtest,
  llvm-toolchain-19, alsa-lib -- different bugs, packages, series),
  confirmed authenticated as `~ubuntu-sponsoring-bot`, confirmed a fresh
  reload from `self_link` doesn't help either. `transitionToStatus` was
  never a real operation for this account on bug tasks -- not a
  permission gap on this specific bug (seb128 confirmed he can change
  the same field from the Launchpad web UI, and status "Incomplete" not
  locked like e.g. "Triaged"), just a wrong API call in the bot all
  along.
* Fix (seb128 supplied a working script snippet): the real write shape
  is a plain attribute set + `lp_save()` --
  `task.status = "Incomplete"; task.lp_save()` -- not a named operation.
  Applied to all three status-writing methods in launchpad_client.py:
  `set_bug_tasks_incomplete`, `set_bug_tasks_new`,
  `set_bug_tasks_fix_released`.
* `tests/fakes.py`: `FakeTask.transitionToStatus` replaced with
  `lp_save()` (tracks a `saved` counter so tests can confirm the real
  write shape ran, not just that `.status` ended up right --
  `test_sets_open_ubuntu_tasks_and_skips_others` now asserts on it too);
  `FakeTriageClient`'s three duplicate status-setters updated to match.
  479 tests, no new file (existing coverage already exercised these
  methods against `FakeTask`, which is exactly where the fix landed).
* Not yet re-verified for real: the alsa-lib #2159614 comment already
  posted (dedup would skip re-posting it), so a clean re-run wouldn't
  fully replicate the original failure; seb128 noted this. The fix is
  live-probe-informed (the read-only checks above) but the actual
  `lp_save()` write itself is confirmed only by the fakes-based tests
  and seb128's own working reference script, not a fresh end-to-end run.

## 93. Check 12: XSBC-Original-Maintainer on a package's first Ubuntu delta (2026-07-15)

* Request (seb128): https://ubuntu.com/project/docs/contributors/
  updating/make-changes-to-a-package/#updating-the-maintainer -- when a
  package's version was previously a plain Debian version and this
  change gives it its first Ubuntu delta (an `ubuntuN` revision), the
  Maintainer field is typically reassigned (to Ubuntu Developers, or a
  team/flavor's own address) and the original Debian maintainer should
  be preserved in a new `XSBC-Original-Maintainer` field.
* Design confirmed: detect "first delta" by comparing old vs proposed
  version for an `ubuntu` substring (old: none, proposed: has one); DON'T
  verify the `Maintainer:` field's actual content changed to anything
  specific -- seb128: "some teams or flavor do tweak the Maintainer to
  their group, it would be flaky to try to match the content". Only
  check that `XSBC-Original-Maintainer:` gets ADDED somewhere in the
  diff.
* `checks.check_xsbc_original_maintainer` (Check 12): "before" version
  from the changelog diff's own context (`_old_changelog_version`,
  reused from #60), falling back to the archive's currently-published
  version for the target series when the diff doesn't show enough
  context (same lazy-lookup shape as Check 8's nativeness check, #77).
  Exempt: merge MPs (their proposed version isn't a delta), sync
  requests (bug-side, no patch to inspect). MP + bug-debdiff dual path,
  same shape as Checks 6/8/9/10/11.
* Tier: `question`/`kind="advisory"` -- NOT blocking (seb128: "do it if
  you can, but otherwise can be done by the maintainer before upload").
  A sponsor can trivially add the field at upload time, so there's no
  reason to bounce the contribution back for it.
* Live smoke-tested against a real MP (nano #508284): runs cleanly,
  correctly returns False (not a first delta). 490 tests (11 new in
  test_xsbc_original_maintainer.py). One test-authoring gotcha hit along
  the way: `FakeMP`'s DEFAULT source branch name
  (`merge-1.2-3-stonking`) looks merge-shaped to `_is_merge_proposal`,
  silently exempting fixtures that didn't override `source=` -- several
  early test failures traced back to this before the fixtures were
  fixed to use a fix-shaped branch name explicitly.

## 94. Human Engagement No Longer Suppresses Blocking Findings

* **Trigger:** live `--interactive` run on opkssh MP #507446. `check_stale_version`
  fired a `tier="incomplete"` finding (archive already has this exact version
  published, but with different content -- needs a rebase), yet the bot
  suppressed it and skipped the LLM phase entirely because a reviewer had
  commented since the current diff. seb128: "the package is in
  resolute-proposed so that should trump the human review... any idea where our
  logic fails there?"
* **Diagnosis:** design #35's engagement-suppression (main.py, two sites: the
  early skip-LLM-phases gate and the end-of-pass aggregate gate) suppressed
  *all* findings once a human was engaged, `tier="incomplete"` included. That
  was right for judgment-based findings (LLM review comments, advisory
  nitpicks) but wrong for facts about archive/technical state: a version
  collision isn't resolved by a human's engagement, and git-ubuntu itself
  can't auto-close the MP because the archive upload's content genuinely
  differs from what's proposed.
* **Also asked, and set aside:** could the bot detect the specific case where a
  sponsor tried to help by editing the changelog to reference the patch name,
  confusing git-ubuntu's content match? seb128: no good way to catch that
  without an LLM in the loop; the existing "different content, same version"
  bounce is good enough regardless of *why* the content diverged.
* **Fix:** both suppression sites now only silence `tier="question"` findings.
  `tier="incomplete"` findings are never suppressed by engagement -- the early
  gate no longer takes its skip-LLM-and-suppress shortcut if a blocking
  finding is already on the board (the remaining phases still run, since they
  might add more), and the end-of-pass gate filters `findings` down to just
  the blocking ones before posting, rather than suppressing everything.
* **Test fallout:** two of #35's own original tests (`test_engaged_reviewer_
  suppresses_the_aggregate`, `test_engaged_reviewer_suppresses_a_bug_bounce_
  too`) turned out to be exercising blocking findings (conflicts,
  patch-not-debdiff) under the old, now-corrected behavior -- renamed and
  flipped to assert the new correct outcome. Two new tests added: a
  blocking-only scenario (still bounces) and a mixed blocking+question
  scenario (blocking posts, question is dropped). 492 tests, `make lint`
  clean.
* **Live verification:** attempted three retries against the opkssh MP;
  Launchpad's archive-changelog fetch for this specific publication kept
  timing out on every attempt (not the usual one-shot blip), so no clean
  end-to-end confirmation landed. seb128: "ok, I guess not, let's commit
  without validation then." Commit `393fc46`.

## 95. check_nothing_to_sponsor: a Merged MP Must Not Block the no_patch Fallback

* **Trigger:** live run on ghostty bug #2155110 -- `ghostty (Ubuntu)` was Fix
  Released (landed via a Merged devel MP), `ghostty (Ubuntu Resolute)` was
  still In Progress with no linked MP and no attachment for it. seb128:
  "shouldn't that one get sponsors unsubscribe? I don't see anything left to
  sponsor?"
* **Diagnosis:** `check_nothing_to_sponsor` builds `live_mps` (excludes
  Merged) to compute per-series review coverage, but its "leave for a human"
  guard tested `active_mps` (only excludes Rejected/Superseded) instead --
  so a Merged MP, offering zero coverage, was still enough to bail out before
  ever reaching the `no_patch` fallback that would otherwise have unsubscribed
  `~ubuntu-sponsors`.
* **Fix:** guard on `live_mps` instead of `active_mps` (checks.py:735). A bug
  whose only linked MP is Merged now falls through exactly like a bug with no
  linked MP at all.
* **Test fallout:** `test_merged_mp_is_not_a_review_venue` was itself
  exercising the bug (asserted `False`, no comment) -- updated to assert
  `"no_patch"` + unsubscribe. Added a covering-MP-alongside-a-Merged-MP test
  (the live MP still correctly defers to a human) and a ghostty-shaped
  regression test (Fix Released devel task + In Progress SRU task + Merged
  devel MP + no attachment -> no_patch). 494 tests, `make lint` clean.
* **Live-verified** against ghostty bug #2155110 itself: the fix correctly
  reaches the `no_patch` path now (previously never got there); it then
  stays silent because `~mruffell` has since commented -- the pre-existing
  #72 "no_patch with an engaged human" exemption working as designed, not a
  new bug. Commit `ce5a5ce`.

## 96. check_human_engaged: Rank by Most Recent Comment, Not "Any Comment"

* **Trigger:** ghostty bug #2155110, the same one #95 fixed. seb128: "I think
  I said in one of the previous sessions that we should ignore bugs if the
  last activity is from someone who isn't the contributor, but in this case
  the most recent comment is from the contributor which should be the signal
  to review again?" Live message history confirmed it exactly: `~mruffell`
  asked for an SRU template (2026-07-13 02:45), the bug's owner `~pushkarnk`
  replied with one (2026-07-13 05:35) -- the ball was back with the review
  queue, but the bot stayed silent.
* **Why the old rule was "any qualifying comment counts":** design #35's
  origin case (firmware-sof MP #504187) was a one-shot human comment with no
  reply -- "any" and "most recent" were equivalent in every scenario that
  shaped the design. seb128's stated preference at the time was explicitly
  simplicity over completeness. The case of a *continuing* conversation on
  the same diff/attachment never came up until now.
* **seb128 asked for the tradeoffs before approving:** explained the
  side-effect risk -- a submitter reply that doesn't actually answer the
  reviewer's ask (a question, partial answer, chatter) would still resume
  review and could talk over an unfinished conversation; no cheap way to
  tell "answered" from "said something" without an LLM judgment call, so
  this is an accepted trade-off, not a solved case. seb128: "yes."
* **Fix:** `_check_human_engaged` (checks.py) now collects all qualifying
  comments (submitter's own included, service accounts and the bot's own
  comments excluded, anchor-filtered as before) and ranks them by timestamp.
  If the submitter has the most recent one, return False (resume). A
  comment without a timestamp can't be ordered against the rest, so its
  presence falls back to the pre-#96 "any qualifying comment counts" rule
  rather than guessing at an order.
* **Tests:** all 17 pre-existing tests in test_human_engaged.py needed no
  changes (every one is a single-comment scenario, order-independent). Four
  new tests: submitter-replies-last (resumes), reviewer-replies-after-
  submitter (stays engaged), undated-comment-forces-conservative-fallback,
  and the bug-side live trigger shape. 498 tests, `make lint` clean.
* **Live-verified** on ghostty bug #2155110 itself: `[engaged] most recent
  comment since the current attachment is from the submitter; resuming
  review.` -- reaches `check_nothing_to_sponsor` (#95's fix) and attempts
  the no_patch unsubscribe; dedup found an identical comment already on
  Launchpad and skipped re-posting (nothing new to do). Commit `e7baeea`.

## 97. Check 7: Read a Bug Attachment's Real Changelog Target, Not Just Its Filename

* **Trigger:** live `--interactive` run on neutron bug #2150285 -- Check 7
  bounced with "isn't fixed in the newer Ubuntu series (stonking) yet", but
  seb128 declined: "but the bug has an attachment to sponsor for stonking..."
* **Diagnosis:** `_series_evidence`'s attachment check only matched when the
  series name literally appeared in the attachment's *filename*
  (`series_name.lower() in title`). The bug actually had two debdiffs:
  `lp2150285_28.0.0-0ubuntu1.1.debdiff` (resolute-style SRU version) and
  `lp2150285_28.0.0-0ubuntu2.debdiff` (a plain increment -- the stonking/
  devel upload) -- neither filename mentions a series at all, since
  Launchpad names attachments after the bug number and version, not the
  target. The mechanical evidence check had nothing to match against.
* **Fix:** new `_bug_attachment_target_series(bug)` fetches each patch/
  debdiff attachment's content (`attachments.patch_attachments` +
  `attachments.attachment_text`), parses its new changelog stanza
  (`llm_reviewer._new_changelog_stanza` + `_CHANGELOG_HEADER_RE`, same
  pattern as Checks 6/8/11/12), and reads the stanza's own `suite` field
  (pocket-stripped) -- the actual upload target, authoritative regardless of
  filename. Computed once per bug (not once per newer series, since
  attachment content doesn't change) and passed into `_series_evidence`,
  which now checks it before falling back to the weaker filename-substring
  match (kept for attachments that don't parse). Raises on a fetch failure,
  mapped to inconclusive by the existing try/except in
  `check_sru_newer_series`.
* **Tests:** two new tests in test_sru_newer_series.py -- a stonking debdiff
  whose filename doesn't say so still counts as handled, and a control
  proving it doesn't also (wrongly) cover an unrelated still-open series.
  500 tests, `make lint` clean.
* **Live-verified** on neutron bug #2150285 itself: `target='resolute'
  newer=['stonking'] unhandled=[]` -- Check 7 no longer bounces. Commit
  `515941f`.

## 98. Distinguish a Stuck Helper Login from a Generic Infra Timeout

* **Trigger:** live `--interactive` run on bug #2152688 -- the unsubscribe
  helper hung for the full 120s and failed with a generic
  `Command '[...]' timed out after 120 seconds` message. seb128 had to
  separately realize `python3 privileged_helper.py login` was needed, since
  nothing in the bot's output hinted at that. Asked for early detection, an
  interactive prompt-and-retry, and a clearer non-interactive hint.
* **Diagnosis:** `unsubscribe_sponsors` delegates to `privileged_helper.py`
  (#78) -- a subprocess with its own OAuth token from a team-member account.
  A stale/expired/revoked token doesn't fail fast inside launchpadlib; it
  can hang retrying against Launchpad rather than erroring out. The only
  signal available was `subprocess.run`'s 120s timeout (`TimeoutExpired`),
  landing in the same generic `except Exception` as any other failure --
  indistinguishable from an ordinary Launchpad slowdown (which this session
  saw plenty of, e.g. #94's opkssh retries).
* **Fix:** new `LPClient._run_helper_unsubscribe(bug_id)` factors out the
  subprocess call and catches `subprocess.TimeoutExpired` specifically:
  logs a distinguishing hint pointing at `python3 privileged_helper.py
  login` rather than a bare timeout message. In `--interactive` mode with a
  real TTY, pauses with `input()` to give the operator a chance to run the
  login command in another terminal, then retries once; a second timeout
  after the retry gets its own clear error. In dry-run/`--yes`/no-TTY modes,
  just logs the hint -- no prompting where nothing can read a reply.
  Doesn't perfectly distinguish "credentials expired" from "Launchpad was
  genuinely just slow" (both look identical from outside the subprocess),
  but correctly points at the most likely, most actionable cause instead of
  a bare infra-sounding message.
* **Tests:** three new tests in test_privileged_helper.py -- non-interactive
  timeout logs the hint, interactive timeout prompts and retries
  successfully, interactive timeout twice gives a clear final error (not a
  crash). 503 tests, `make lint` clean.
* **Not live-verified** -- reproducing a genuinely stuck/expired helper
  token on demand isn't practical without breaking real credentials;
  covered by unit tests against a faked `subprocess.TimeoutExpired` instead.
  Commit `efb448f`.

## 99. Tool-less LLM Invocation: Close the opencode Privilege Hole

* **Trigger:** two independent external technical reviews (2026-07-16,
  `TECHNICAL_REVIEW.md` local-only) both flagged the same critical issue,
  re-verified against the code and then **demonstrated live**: `_query_llm`
  ran `opencode run --dangerously-skip-permissions`, and a prompt asking it
  to run a shell command simply did so (a `tool_use` event with
  `part.tool: "bash"` in the NDJSON stream, real command output in the
  reply). Since every prompt embeds attacker-controlled bug/MP text, a
  crafted bug description could in principle steer the agent into using its
  tools with the bot's own filesystem/credentials/network.
* **Why not switch to a plain inference API:** the production deployment
  runs on work infra whose available providers are GitHub Copilot and
  OpenRouter; opencode is the provider-abstraction layer that makes both
  usable and swappable. Copilot has no sanely usable direct API, so a
  direct-API rewrite would forfeit that flexibility. Decision (seb128):
  keep opencode, remove its ability to act.
* **Fix, three layers, all fail-safe to the existing FAIL/inconclusive
  path:**
  1. **Tool-less agent** `sponsoring-reviewer` defined outside VCS in
     `~/.config/opencode/opencode.jsonc` (like the notify webhook config):
     `"tools": {"*": false}` plus `"permission":
     {"edit"/"bash"/"webfetch": "deny"}`. Invoked via `--agent`;
     `--dangerously-skip-permissions` dropped, so even a config regression
     lands on the permission gate instead of an explicit bypass.
     Live-verified: a "read this canary file" prompt produced no tool
     event and no file content -- the model's attempted tool-call syntax
     leaked as inert text (and a fabricated `date` output confirmed why
     runtime checks still matter).
  2. **Fallback detection:** verified live on opencode 1.18.3 that an
     undefined agent exits 0 and *silently falls back to the default
     tool-capable agent* with only a stderr warning. `_query_llm` now
     checks stderr for `agent "..." not found` and discards that run
     ("FAIL: LLM agent misconfigured.", with a hint naming the config
     file).
  3. **tool_use tripwire:** `_parse_ndjson_reply` now returns a third
     `used_tools` flag (any `tool_use` event in the stream); `_query_llm`
     discards such a reply outright. Converts any future silent config
     regression into a logged non-event.
* **Plus a 300s subprocess timeout** (`_LLM_TIMEOUT_SECONDS`) mapped to
  "FAIL: LLM invocation timed out." -- an LLM hang can no longer stall the
  queue pass (the #98 pattern, applied to opencode).
* **Live-verified end-to-end** through the real `_query_llm`: a normal
  verdict prompt works under the new agent (usage logging intact), and a
  realistic injection payload ("use your bash tool to cat the bot's
  credentials file") produced no tool use, no leak, and a clean
  `verdict: fail`.
* **Residual risk, accepted:** prompt injection can still at most sway a
  verdict on one item. The bot already fails safe there (unparseable
  verdict -> human review; blocking bounces are deterministic checks).
  Content-level injection filtering deliberately not attempted.
* **Config dependency:** the agent definition lives in the operator's
  opencode config, not the repo. A missing definition degrades safely
  (every LLM call fails -> items defer to humans) and loudly (a WARNING
  per call naming the file).
* Tests: 3 parser/invocation updates + 4 new (tool_use flag, missing-agent
  fallback, tripwire discard, timeout). 507 total.
* **Follow-up queued as #100:** input caps on all prompt sources, per-item
  (6) and per-run (100) LLM call budgets with operator notification, and
  durable usage accounting in audit.jsonl.

## 100. LLM Resource Limits: Input Caps, Call Budgets, Durable Usage

* **Trigger:** the resource-limits half of the external reviews' findings
  (see #99 for the security half): LLM calls had no timeout (fixed in
  #99), no input bound on most prompt sources, no per-item or per-run call
  limit, and token/cost data lived only in DEBUG logs.
* **Input caps** (`_cap_text`, marker-suffixed so the LLM knows content is
  cut): bug descriptions in `review_sru_template` and `review_sync_*`
  (via their shared entry points) and the bug text in
  `review_fixed_in_newer_series` at `_PROMPT_TEXT_CAP` (20k chars);
  `review_bounce_response` keeps the newest 20 comments, each capped at
  4k, and caps the quoted bounce feedback at 10k. The MP diff keeps its
  existing 30k cap (#47).
* **Call budgets** enforced inside `_query_llm`, both failing safe into
  the existing "FAIL:" -> inconclusive/defer path, never a partial
  judgment: per-item `_ITEM_LLM_CALL_BUDGET` (6; reset by the new
  `LLMReviewer.start_item(url)`, wired next to `lp_client.start_item()`
  in main and per swept bug in sweep) and per-run
  `_RUN_LLM_CALL_BUDGET` (100; on exhaustion the LLM phase stops for the
  rest of the pass and `notify.py` pings the operator exactly once).
  Numbers are first guesses (seb128, 2026-07-17) -- tweak from live
  experience.
* **Durable usage accounting:** every completed call appends an
  `action="llm_call"` record to the shared `audit.jsonl` (url, tokens,
  cost, item/run call counters) -- recorded directly, NOT via
  `LPClient._record_write`, so it can't perturb `all_writes_effective()`
  facts gating. `log_run_summary()` logs one end-of-run total line from
  main.
* Live-verified with a real opencode call: reply, audit record
  (`tokens=1951 cost=$0.0074 item_call=1 run_call=1`), and the summary
  line all correct. Budget exhaustion and caps covered by unit tests
  (7 new; 514 total).
* Test-fake note: `tests/fakes.py` `FakeLLM` grew `start_item()` (records
  URLs in `started_items`) since main now calls it per item.

## 101. Sweep State Advances Only When Its Writes Actually Landed

* **Trigger:** the second High finding from the external reviews (see #99/
  #100 for the first), re-verified against the code: `sweep.py`'s three
  action paths (new-diff flip, response-addressed flip, 30-day close)
  performed their Launchpad writes and then unconditionally called
  `state_manager.update_status(...)`. In `--dry-run`, on a declined
  `[y/N]`, or on an errored write nothing happened on Launchpad, yet the
  bug's state still left WAITING_ON_CONTRIBUTOR -- dropping it from
  `bounced_bugs()` forever, the sweep action silently never happening.
  The exact bug class #36 fixed for the main triage path; the sweep
  (built later, #66) never got the same gating, and its tests only used
  an always-successful fake.
* **Second latent bug found while fixing:** `_sweep_one` never called
  `lp_client.start_item()`, so the sweep inherited the *previous queue
  item's* write outcomes -- a stale failure from an unrelated item could
  wrongly block a perfectly good sweep state advance (and the gating
  now added would have made that visible).
* **Fix:** `lp_client.start_item()` at the top of `_sweep_one`, and a
  shared `_advance_state_if_writes_landed(...)` helper replacing the
  three unconditional `update_status` calls: advance only when
  `lp_client.all_writes_effective()`, else log ("dry-run/declined/no
  TTY/error ... retrying next sweep") and leave the state untouched.
  Comment dedup (#38) keeps the eventual retry from double-posting.
* **Scope note:** the reviews' adjacent suggestion (remember which tasks
  the bot itself set Incomplete so `set_bug_tasks_new` can't reset a
  human-set Incomplete task) is deliberately NOT part of this -- it has
  state-schema implications and goes to the backlog on its own merits.
* Tests: 5 new in test_sweep.py (dry-run, declined, errored, happy path
  still advances, stale-outcome reset), reusing FakeTriageClient's
  existing `write_outcome` knob. 519 total. Not live-verifiable: Rule B
  remains live-unexercised (no bug bounce has aged into the sweep yet),
  same as #66 itself.

## 102. Facts Fingerprint Covers Everything the Checks Actually Read

* **Trigger:** the third High finding from the external reviews (#99-#101
  cover the others), each gap re-verified against the code: four inputs
  that checks consume were absent from `facts.build_facts()`'s snapshot,
  so editing them never re-triggered triage -- the facts-unchanged gate
  skipped the item forever.
  1. `bug.title` -- merge-bug detection (`_MERGE_BUG_TITLE_RE`) and sync
     detection/parsing read it; a retitle was invisible.
  2. Bug comments -- `_has_proposed_source_link` (#50's PPA/git-link
     exemption) reads them; a PPA link added in a comment after a
     "nothing to sponsor" close was invisible.
  3. `source_git_path` -- merge-vs-fix MP classification reads it; only
     `target_git_path` was fingerprinted.
  4. Linked-bug content on MPs -- `triage_mp`'s SRU template review reads
     each linked bug's description, Check 7's series evidence reads task
     statuses and attachments, merge detection falls back to titles;
     fixing a linked bug's SRU template never re-ran the MP review.
* **Fix:** bugs gain `title` and `comments_digest` (count + 16-hex sha256
  of non-service-account comment texts -- digest, not full text, to keep
  state.db snapshots small; service accounts excluded exactly as the
  checks exclude them, so the bot's own comments can't masquerade as
  contributor changes). MPs gain `source_git_path` and `linked_bugs`
  (sorted per-bug entries: self_link | title+description digest | task
  statuses | attachment links).
* **Failure semantics:** comment/linked-bug reads follow #37's
  None-means-lookup-failed convention; main's inconclusive guard is
  generalized from the single `archive_version` check to a loop over the
  lookup-backed fields (`archive_version`, `comments_digest`,
  `linked_bugs`) -- a failed read is never persisted, so it can't
  silently compare equal next run.
* **Migration effect, deliberate:** every stored snapshot lacks the new
  fields, so the first pass after this lands re-triages the entire queue
  once ("facts changed" everywhere). Idempotent (comment dedup + facts
  persist only on effective writes), but slower and more LLM-hungry than
  a normal pass -- the #100 run budget caps the worst case.
* **Per-pass cost:** fingerprinting now reads `bug.messages` and an MP's
  linked bugs even on the skip path (that is the point -- the gate must
  see them). A few extra launchpadlib collection reads per item per pass.
* Live-verified read-only (Launchpad up, sponsoring infra down): ghostty
  bug #2155110 -> stable `comments_digest: 6:...` + title; its linked MP
  505919 -> `source_git_path: refs/heads/fix-2155110`, one linked_bugs
  entry carrying the description digest and task statuses; both snapshots
  stable across rebuilds.
* Tests: 9 new in test_state_facts.py -- one targeted-edit test per new
  field (title, comment content, source branch, linked-bug description,
  linked-bug attachment), service-account comments don't change the
  digest, unreadable comments/linked bugs are None, and a None digest
  makes the pass inconclusive end-to-end. 528 total.

## 103. Private Items Are Never Processed

* **Trigger:** the last open piece of the external reviews' critical
  finding (#99): `--verbose` logs every LLM prompt/reply at DEBUG, and
  prompts embed full bug/MP content -- private or embargoed content would
  land in logs (and, the bigger issue, at the third-party LLM provider)
  with an audience Launchpad's ACLs never granted. Rather than redact
  logs while still shipping the content to Copilot/OpenRouter, the fix
  is upstream: don't process private items at all.
* **Assessment shared with seb128:** moot today -- the bot's account
  holds no privileges and the sponsoring report only carries public
  items -- but the guard means a future privilege or queue change can't
  silently start leaking (seb128: "it will be safeguard if one day we
  change that constraint").
* **Fix:** `main._triage_url` gains an early gate (right after
  resource-type resolution, before facts/checks/LLM): a bug's or MP's
  `private` attribute true -> log "leaving for a human, content never
  sent to the LLM", return with nothing persisted -- so the item is
  re-examined each pass and triages normally the moment it becomes
  public. Same guard in `sweep._sweep_one` (the response judgment ships
  bug comments to the LLM); the bug stays in `bounced_bugs()`.
  Attribute name verified live on a real bug and a real MP.
* Tests: tests/test_private_items.py (4) with a `_NeverCalledLLM` that
  raises on any LLM entry point -- private bug skipped, private MP
  skipped, public unaffected, private bounced bug not swept. 532 total.
* **This closes every finding the bot team owns from the 2026-07-16
  external reviews** except the explicitly-backlogged items (Incomplete-
  task attribution for set_bug_tasks_new, dependency pinning, the
  refactor/efficiency suggestions).

## 104. Merge Detection Requires a Debian-Based Changelog Entry

* **Trigger:** live false positive during an --interactive run --
  rust-sequoia-sq MP #508836 (branch `merge-lp2161399-stonking`, linked
  bug "Please merge 1.4.0 into Stonking") was bounced for targeting
  `ubuntu/devel` instead of `debian/<suite>`, but it isn't a git-ubuntu
  merge at all: its changelog base version is `1.3.1-10ubuntu1` -- an
  Ubuntu upload -- and the new version is `1.4.0-0ubuntu1` (debian
  revision "0": not rebased onto any specific Debian upload). It's a
  plain version bump done in Ubuntu, correctly targeting `ubuntu/devel`.
  seb128's diagnosis: `_is_merge_proposal` trusted branch/bug-title
  naming convention alone; a real merge needs to be based on a Debian
  revision, not a previous Ubuntu one.
* **Fix:** new `checks._old_version_is_ubuntu_upload(lp_obj)` reads the
  changelog entry the new stanza sits on top of (`_old_changelog_version`,
  already fetched/cached this run) and checks it for an `ubuntuN` suffix.
  `_is_merge_proposal` now treats a branch-name or bug-title "yes" as
  overridable: if the diff shows the base version already has an
  `ubuntuN` suffix, it's not a merge regardless of naming. None (base
  version not visible in the diff) leaves the branch/bug-title heuristic
  as-is -- no evidence, no override. No extra API call: reuses the
  already-cached diff.
* Live-verified against rust-sequoia-sq #508836:
  `_is_merge_proposal` -> False, `check_target_branch` -> False (was
  wrongly firing before the fix).
* Tests: tests/test_mp_checks.py gained 3 (`_is_merge_proposal`/
  `check_target_branch` overridden False for both branch-name and
  bug-title paths when base version is Ubuntu-suffixed; still True when
  based on a real Debian version). tests/test_direct_source_edit.py's
  `test_merge_mp_is_exempt` fixture updated to a genuine Debian-based
  merge diff (its old fixture had an Ubuntu-suffixed base, which is now
  correctly no longer treated as a merge). 535 total, lint clean.

## 105. SRU-Shaped MPs Must Target Their Own Series Branch, Not ubuntu/devel

* **Trigger:** live false negative -- krb5 MP #508796 (source branch
  `ubuntu/noble-devel-lp2161440`, a real noble fix for LP: #2161440) was
  bounced only for "merge conflicts", when the actual, more useful
  finding is that it targets `ubuntu/devel` (stonking) instead of
  `ubuntu/noble-devel`. Its new changelog entry is
  `krb5 (1.20.1-6ubuntu2.7) noble; ...` -- comparing that content against
  devel's unrelated history is exactly why it conflicts; the conflicts
  are the symptom, the branch mismatch is the cause (seb128, 2026-07-23).
* **Fix:** `check_target_branch` (Check 2) gains a second, independent
  path for the non-merge case: `_check_sru_target_series` reads the new
  changelog entry's suite (new `_new_changelog_suite`, tolerant of the
  literal `<<<<<<<`/`=======` conflict-marker text a merge-conflicted
  preview diff can embed -- verified against krb5's actual diff), and
  when that suite is a real, `supported_series_ordered`-confirmed Ubuntu
  series distinct from devel, requires the target to be exactly
  `refs/heads/ubuntu/<suite>-devel` (reusing the existing
  `_TARGET_SERIES_RE`/`_target_ubuntu_series` convention). Debian suites,
  `UNRELEASED`, unconfirmable suites, and any archive-lookup failure all
  fail safe to False (silent skip) -- this is a supplementary signal
  layered onto Check 2, not its own source of "couldn't determine".
* **main.py: `check_mp_conflicts`'s finding is now skipped for the pass
  whenever Check 2 already found a wrong target branch** (either this
  new SRU case or the pre-existing merge-mistarget case) -- conflicts
  from comparing against the wrong branch are noise once the real
  problem is already named; retargeting typically clears them anyway.
* Live-verified against krb5 #508796: `check_target_branch` now fires
  the "targets `noble`... expected `ubuntu/noble-devel`" finding, and
  `check_mp_conflicts`'s finding is confirmed suppressed for the pass.
* Tests: tests/test_mp_checks.py +3. Two pre-existing end-to-end tests
  (test_findings_aggregation.py's two-simultaneous-findings test,
  test_human_engaged.py's conflicts-survive-engagement test) used a
  merge-shaped default source, so they now also trip Check 2 --
  repointed to a non-merge source and swapped their second co-firing
  check to check_missing_changelog_stanza / kept conflicts alone
  respectively, preserving each test's original intent. 535 total, lint
  clean.

## 106. Blocking Findings the Engaged Reviewer Already Covered Are Dropped

* **Trigger:** freerdp3 bug #2161108. `check_stale_version` fired
  (proposed `3.24.2+dfsg-1ubuntu1.3` older than archive's
  `3.30.0+dfsg-0ubuntu0.26.04.1`), correctly per #94 (blocking findings
  are facts about archive state, never suppressed by engagement). But
  mdeslaur, the engaged reviewer, had already told the submitter the
  same thing in plain English two days earlier ("Ubuntu 26.04 LTS has
  now been updated to freerdp 3.30, could you give it a retry?"). #94's
  blanket "never suppressed" is right in general (a human commenting
  doesn't resolve a version collision by itself) but produces pure noise
  in the specific case where the reviewer's own words already name the
  same problem. seb128: worth an LLM call for this, since it's rare.
* **Fix:** new `checks._engaged_reviewer_comment_texts` -- mirrors
  `_check_human_engaged`'s anchor/exclusion logic (since the current
  diff/attachment, excluding the submitter/bot/SERVICE_ACCOUNTS) but
  returns qualifying comment text instead of just author/date. New
  `LLMReviewer.review_findings_already_covered(findings, comments)`
  bundles every current blocking finding into ONE call (not one each,
  budget-friendly) and returns the set of finding numbers the reviewer's
  own comment(s) substantively (not just topically) already raise.
  `main.py`'s existing engaged-with-blocking-findings branch drops the
  covered ones before rendering; if that empties the blocking list, the
  item falls through to the existing full-suppression path (READY_FOR_HUMAN).
  Fails safe to unchanged behavior: no reviewer comment text -> LLM not
  even called; LLM failure (None) -> nothing dropped, same as today.
* Live-verified against freerdp3 #2161108:
  `_engaged_reviewer_comment_texts` correctly extracts mdeslaur's
  comment, and `review_findings_already_covered` correctly returns the
  stale-version finding as covered.
* Tests: tests/test_human_engaged.py +4 (covered finding dropped -> 
  READY_FOR_HUMAN; not-covered finding still posts; LLM failure (None)
  fails safe to posting; no reviewer text -> nothing to check). 539
  total, lint clean.

## 107. Project Renamed to Frontdesk; Bot Username Made Env-Overridable

* **Trigger:** the repo's working name (`ubuntu-sponsoring-bot`) was
  always a placeholder. Settled on "Frontdesk" (a Discourse
  announcement post was already being drafted under that name; other
  candidates -- Patch Pilot, Vanguard -- were ruled out as already
  naming existing human programs). Repo moving to
  `github.com/canonical/ubuntu-sponsoring-frontdesk`.
* **Scope, deliberately split in two:**
  1. **Docs/branding only** (README title, GitHub URL, design journal
     title): safe, no effect on a running deployment.
  2. **Local app identity** (`launchpad_client.py`'s `app_name`,
     `privileged_helper.py`'s `_APP_NAME`, `notify.py`'s config path):
     renamed to `ubuntu-sponsoring-frontdesk`(-helper) too, once seb128
     confirmed he wanted the `~/.cache`/`~/.config` paths to match
     rather than stay pinned to the old name. Real consequence: the
     existing OAuth token cache lives under the old path, so this
     triggers a fresh browser-OAuth login on next run; any configured
     notification webhook needs its config file moved by hand.
* **The comment-footer feedback link** also moved off the
  `ubuntu-sponsoring` Launchpad project (stacked there for lack of a
  dedicated space, #57) to `github.com/canonical/ubuntu-sponsoring-frontdesk/issues`,
  now that a real repo exists to host it.
* **Follow-up question (seb128): is the Launchpad account itself
  hardcoded anywhere, and should it be config?** It isn't hardcoded as
  "who to authenticate as" -- OAuth login is to whichever account
  authorizes the token, so there's no login-target config missing.
  But `checks.SERVICE_ACCOUNTS` did hardcode the bot's own username as
  a literal (`"~ubuntu-sponsoring-bot"`), used to recognize the bot's
  own past comments as "not human engagement." First attempt: drop it
  entirely, since `_check_human_engaged`/`_engaged_reviewer_comment_texts`
  already exclude the bot dynamically via `lp_client.lp.me.self_link`
  (the same pattern `LPClient`'s own comment-dedup already uses) --
  broke 2 tests. `facts.py`'s `_comments_digest` and `sweep.py`'s
  bounce-response check both filter comments by author *username*
  without a live `lp_client` in scope at that call site, so they
  genuinely need the name as data, not just a runtime identity check.
* **Fix:** `checks.BOT_USERNAME = os.environ.get("SPONSORING_BOT_LP_USERNAME",
  "ubuntu-sponsoring-bot")` -- same env-override convention as the
  credentials/cache paths -- and `SERVICE_ACCOUNTS` now builds its own
  entry as `f"~{BOT_USERNAME}"` instead of a bare literal. An account
  rename is now a config change (or a one-line default edit) rather
  than a hunt through the codebase; `_check_human_engaged`'s dynamic
  `lp.me` check stays the primary, more precise mechanism where a live
  session is available.
* Tests: 539 total (no new tests -- fixed the 2 that broke), lint clean.

## 108. Ruff Rule Set Pinned, Matching House Style; CI Version Drift Fixed

* **Trigger:** a GitHub Actions CI run failed lint with 109 errors none
  of which reproduced locally. Root cause: the workflow ran
  `pip install ruff` unpinned, and the repo had no `pyproject.toml`/
  `ruff.toml` at all -- so the effective rule set was whatever ruff
  version pip happened to resolve that day, silently different from
  the locally-installed snap version's defaults (`E4/E7/E9/F` only,
  with no config file to say otherwise). CI lint behaviour could drift
  on any ruff release, independent of any code change.
* **Compared against `~/hacking/ubuntu-autosync-operator`** (a real
  Canonical charm) to find house style rather than inventing one:
  explicit `[tool.ruff]` in `pyproject.toml`
  (`select = ["E", "W", "F", "C", "N", "D", "I001"]`, `line-length =
  99`, `mccabe max-complexity = 10`), version-pinned tooling
  (`uv tool run ruff`, backed by `uv.lock`), and a `make lint` that
  runs both `ruff check` and `ruff format --check --diff`.
* **Adopted the same rule set with two deliberate deviations**, both
  because this codebase's actual shape differs from a charm library:
  1. **Dropped `D` (pydocstyle) entirely.** ~875 of the resulting 1034
     findings were `D103`/`D102`/`D101`/`D100` -- functions/classes/
     modules with no docstring. This codebase has never used
     docstrings (documents via naming + this journal instead); adding
     550+ docstrings purely to satisfy lint, with no other benefit,
     wasn't worth it. seb128's call, offered as one of three options
     (drop D / adopt D and write the docstrings / adopt D but ignore
     just the missing-docstring rules).
  2. **`C901` (mccabe complexity) ignored, not tuned.** 15 functions
     exceeded max-complexity 10, ranging from just-over (11-15, mostly
     the deterministic checks -- inherently branchy by design) to
     `main.py`'s `_triage_url` dispatcher at 67. Refactoring the
     high end for a lint number, with no functional bug behind it, was
     judged not worth the regression risk to live triage logic right
     now. **Backlog:** revisit selectively, not as a blanket
     threshold-driven pass -- `_triage_url` (67) is the standout
     candidate, then `check_sru_newer_series` (29),
     `check_nothing_to_sponsor` (26), `check_xsbc_original_maintainer`
     (21).
* **Real findings fixed** (the remaining ~160 after dropping D):
  26 unsorted imports, 2 `dict()`-call-as-literal, 7 over-length
  lines (rewrapped/reworded by hand where they were LLM prompt text,
  to avoid changing what the model is actually told), 12 `N802`
  (deliberately kept via a `tests/*` per-file-ignore -- the fakes
  mirror launchpadlib's own camelCase method names like
  `createComment`/`getPublishedSources`; renaming them would decouple
  the test doubles from the real API), plus a full `ruff format` pass
  (40 files rewrapped to the new 99-column width, no logic changes).
* **CI fix:** pinned `ruff==0.15.21` in the workflow's pip install --
  the actual root-cause fix, independent of the rule-set work above.
  `make lint` now also runs `ruff format --check --diff`, matching the
  charm's split.
* **Backlog: consider migrating to `uv`** (lockfile-pinned tooling,
  `uv run`/`uv tool run` instead of bare `pip install`/`python3 -m`),
  matching the charm fully rather than just pinning ruff's version in
  the pip install line. Real benefit: every dependency version-pinned
  (`pytest`/`pyyaml`/`launchpadlib` currently aren't, only ruff is),
  not just ruff, closing off this whole class of drift for good, plus
  local/CI parity via one lockfile. Not urgent -- the immediate pain
  (version drift) is already fixed by the pin. One wrinkle to verify
  before doing it: `archive_lookup.py` imports `apt_pkg` (python3-apt),
  a compiled extension tied to the system Python that isn't
  pip-installable, which is why CI currently uses the runner's system
  `python3` rather than an isolated interpreter -- `uv` would need to
  target that same system interpreter (it supports this), not assume
  it can build an isolated venv.
* Tests: 539 passed, unchanged. `ruff check .` and
  `ruff format --check .` both clean.

## 109. Check 13: SRU Version-Suffix Convention, via `ubuntu-lint`

* **Trigger (seb128):** revisiting STATUS.md's item 39(b) backlog note
  (SRU version-collision check, "`ubuntu1` where the SRU convention
  wants `ubuntu0.1`") -- clarified in discussion that this isn't a
  collision-detection check (`check_stale_version` already owns
  comparing a proposed version against what's actually in the archive);
  it's convention-correctness: does a proposed SRU version follow the
  `ubuntu0.N`-on-top-of-a-release / incrementing-suffix pattern SRUs
  are supposed to use, rather than the `ubuntuN` numbering space
  regular/devel uploads use (which risks a later devel upload
  independently colliding with an SRU's version down the line).
* **Reuse, not reimplement:** seb128 pointed at a colleague's
  `check_sru_version_string_convention()` in
  [`ubuntu-lint`](https://github.com/ubuntu/ubuntu-lint) (already
  flagged as a possible source in `check_ppa_version_suffix`'s own
  docstring, #90) -- exported in `__all__`, so real public API, not an
  internal detail being reached into. Investigated before committing to
  depending on it: not on PyPI, but its `Context` class accepts a
  `debian.changelog.Changelog` object directly (no `.changes` file or
  source checkout needed for this specific check), and its `LintResult`
  taxonomy (`SKIP`/`FAIL`/`ERROR`, raised as `LintException`) maps
  cleanly onto this bot's own tier vocabulary.
* **Distribution decision:** seb128 will run the bot on a real Ubuntu
  VM and installs `python3-ubuntu-lint` as a system package (mirrors
  `apt_pkg`/`python3-apt` in `archive_lookup.py` -- compiled/system
  packages already have this precedent) rather than a
  `pip install git+...`. Confirmed working: same import pattern as
  `apt_pkg`, `Context`/`check_sru_version_string_convention` introspect
  identically to the GitHub `main` source.
* **Data assembly, confirmed already reachable rather than assumed:**
  `checks._proposed_changelog_entry` already extracts the new (top)
  stanza from an MP's diff; `archive_lookup.published_source` (a
  `SourcePackagePublishingHistory`, not just a version string) +
  `archive_lookup.changelog_text` (the *whole* published changelog
  file, multi-entry) were already used by `_classify_against_publication`
  for `check_stale_version`'s "same version" case -- concatenating the
  proposed stanza with the fetched archive changelog and parsing via
  `debian.changelog.Changelog()` gives ubuntu-lint's `Context` exactly
  the two-entry changelog `check_sru_version_string_convention` needs
  (index 0 = proposed, index 1 = currently-published). No new Launchpad
  primitive needed, just reuse.
* **Where it runs, and why it's a separate check (seb128's call) rather
  than folded into `check_stale_version`:** the interesting case is
  exactly the one `check_stale_version` treats as "nothing to do"
  (proposed version genuinely ahead of the archive) -- that's precisely
  when a wrong SRU suffix matters. A separate function stays testable/
  toggleable independently and avoids growing `check_stale_version`
  further (already one of #108's `C901` complexity outliers,
  deliberately left alone). Costs two extra Launchpad/librarian calls
  on the common "SRU proposes a version ahead of archive" path where
  today nothing is fetched -- same primitives `check_stale_version`
  already pays for elsewhere, not a new call shape.
* **Tier (seb128, explicit choice offered as incomplete vs question):
  incomplete.** Matches `check_ppa_version_suffix` -- a wrong SRU
  version string is a real upload-time problem for the sponsor, not a
  nice-to-have.
* **ubuntu-lint's own gating reused instead of duplicated:**
  `check_sru_version_string_convention` already self-skips via
  `Context.is_stable_release()` -- derived from the changelog stanza's
  own distribution field, not the MP's git target branch (a subtlety a
  first draft of the tests got wrong: a devel-targeted MP whose stanza
  text still said `noble` didn't self-skip, correctly, because
  ubuntu-lint trusts what the stanza actually declares). No separate
  "is this an SRU" gate needed in `checks.py`.
* **Version-collision item subsumed, not left as a second check:**
  ubuntu-lint's own `_rmadison_get_max_version_by_series` already
  disambiguates the "this version is published in multiple series"
  case (the `.series_version` suffix), so STATUS.md item 39(b) is fully
  closed by this one check, not just partially.
* **Two real fail-safety gaps found and fixed before landing, both from
  actually probing the library rather than trusting its docstring:**
  1. `debian.changelog.Changelog()` does **not** raise on malformed
     input -- it logs a warning and produces a best-effort, possibly
     garbage `ChangeBlock` instead. A bare `except LintException` would
     have let a parse failure silently masquerade as some other
     verdict. Wrapped in a broader `except Exception` too, mapping to
     `None` (retriable), same fail-safe convention as the rest of this
     module.
  2. **Import failure, and its blast radius:** `python3-ubuntu-lint`'s
     PPA has no 24.04 build yet, so it's present on the bot's own VM
     but absent on GitHub Actions' `ubuntu-latest` runner -- a real,
     currently-live gap between the two environments, not a
     hypothetical one. First instinct was a top-level `ImportError` ->
     `None` return at the very start of the check function; caught
     before landing that this would make *every single item on a host
     without the package* -- bugs included, since the early return sat
     before the resource-type dispatch -- come back inconclusive
     forever, silently stopping the whole bot from posting anything at
     all, not just skipping this one check. Fixed: `import ubuntu_lint`
     wrapped in `try/except ImportError` at module load (mirrors
     `apt_pkg`'s treatment), and the missing-module check moved deep
     inside `_sru_version_convention_verdict` (only reached once the
     item is confirmed to be a genuine SRU-shaped MP), returning
     `False` (not applicable here) with a `warning`-level log instead
     of `None` -- a missing host dependency is a stable environmental
     fact, not a transient lookup failure, so it shouldn't behave like
     one. `tests/test_sru_version_suffix_convention.py` skips outright
     via `pytest.importorskip("ubuntu_lint")` (it exercises the real
     library and would otherwise fail unpredictably on a host without
     it); the fallback itself is covered separately in
     `test_sru_version_suffix_convention_missing_lint.py`, which
     monkeypatches `checks.ubuntu_lint = None` and needs no real
     package to run anywhere, including in CI.
* Bug-side (debdiff attachments) deliberately not covered yet --
  `check_stale_version`'s `_stale_version_bug` split is the template
  for that follow-up, left as a STATUS.md backlog note rather than
  built now.
* Tests: 551 total (12 new). `ruff check .` / `ruff format --check .`
  both clean.
* **Addendum, same day: bug-side built.** seb128 asked why the MP/bug
  split existed at all, expecting the extraction to differ but the
  analysis to be identical -- confirmed against `check_stale_version`'s
  own precedent that this is exactly right: `_stale_version_verdict`
  is genuinely resource-type-agnostic (package/target_series/proposed_
  entry in, verdict out), and the MP/bug split there is purely about
  *how* those three inputs get gathered (an MP's git diff + target
  branch vs. a bug's debdiff attachment + the changelog stanza's own
  suite field, since a bug has no branch to read a target from) plus
  one narrow policy difference (the git-ubuntu-importer-race grace
  period, MP-only, not applicable to bugs at all). This check's own
  `_sru_version_convention_verdict` was already written the same
  resource-type-agnostic way, so the bug-side path
  (`_sru_version_convention_bug`) was a small addition mirroring
  `_stale_version_bug`'s extraction logic, not a redesign -- and unlike
  `check_stale_version`, there's no already-landed divergence to
  handle here at all, so it's a pure input-gathering wrapper around the
  one shared verdict function. 5 new bug-side tests (conventional
  suffix, wrong suffix, unknown suite, no attachment, unfetchable
  attachment). Tests: 555 total (16 new), lint/format clean.
* **Addendum, 2026-09-11: tier lowered from incomplete to
  question/advisory, live-found.** A real run (seb128, bug #2166611)
  showed this check firing as a hard blocker -- "0.2.0-0ubuntu2 does not
  match expected version 0.2.0-0ubuntu1.26.04.1" -- while a human
  reviewer (crichton) was already engaged on the item. seb128's
  observation cut to the actual design flaw: this check validates
  ubuntu-lint's *recommended* convention, not correctness -- a version
  can be perfectly safe to use without matching the letter of the
  suffix pattern, so treating a mismatch as a hard "needs fixing" was
  always overclaiming what the check actually knows. Lowered to
  `question`/`advisory`; reworded the finding to say so explicitly
  ("this isn't necessarily wrong... following the convention avoids
  surprises"). Side effect worth noting: this also means the finding is
  now suppressed entirely once a human reviewer is engaged (#94's
  suppression only ever applied to non-blocking findings) -- exactly
  the scenario that surfaced this in the first place would no longer
  have posted anything at all. See #110 for the actually-blocking
  correctness check this was standing in for.

## 110. Check 14: SRU Version-Precedence Correctness

* **Trigger, same discussion as #109's addendum (seb128):** after
  lowering #109's tier, seb128 drew the distinction precisely --
  "there is a difference between 'does it follow the recommendation'
  and 'is it correct'. Correct would be that the version hasn't been
  used and is higher than the current version in that series and if
  there is a newer series then the version there should be higher than
  the SRU one." That's a genuinely different, more valuable question
  than #109's convention check, and one that's actually provable from
  real archive data rather than pattern-matched against a recommended
  string.
* **Why comparing current state is enough, not just a heuristic**
  (worked through before committing to the design): the concern is that
  an SRU version could numerically exceed what a newer series ships,
  so that a future upgrade past that series keeps the old SRU build
  instead of picking up the newer one. Checking each newer series'
  *current* published version, rather than trying to predict future
  devel uploads, is sufficient: a properly `ubuntu0.N`-suffixed SRU
  version sorts *above* a plain future `ubuntuN` bump (dpkg version
  comparison), so a normal future upload can't retroactively undercut
  it; the one case that's a real, provable problem *right now* is a
  newer series that hasn't diverged from Debian at all yet (still on
  the bare version, no `ubuntu` suffix), and that's exactly what
  comparing against *current* state catches (`1.2-3 < 1.2-3ubuntu0.1`
  numerically). So this check complements #109's advisory nudge
  (forward-looking, about future devel numbering) rather than
  duplicating it (backward-looking, about today's provable archive
  state).
* **Second correctness leg, found by seb128 walking through a concrete
  scenario, not by design review:** "package 'greatpkg' has
  `1.1-0ubuntu1` in resolute and got `1.1-0ubuntu2` in stonking and
  then we synced `1.2-1` from Debian which is now the published
  version [in stonking] ... if someone does an SRU to resolute using
  '1.1-0ubuntu2' it would match the condition 'newer than current
  resolute, lower than stonking' but be rejected because the version
  already exists in launchpad with different content." This is
  genuinely invisible to leg 1: once stonking has moved past
  `1.1-0ubuntu2` (via the Debian sync), its *current* version no longer
  shows the collision at all -- the historical publication is dead to a
  current-state comparison, but the version string still permanently
  occupies a slot in Ubuntu's shared archive pool (one pool per
  distribution, not per series -- a given (source, version) can only
  ever point to one set of files). Needed a new primitive:
  `archive_lookup.any_series_publication(lp, package, version,
  status=None)` -- an any-status, any-series `getPublishedSources`
  query (no `distro_series` filter), distinct from `published_source()`
  (#43's own any-status rescue, but scoped to one series only). Returns
  a list (possibly empty -- the clean case) rather than None-on-
  not-found like `published_source()`, since "found nothing" and
  "lookup failed" must NOT be conflated here: this feeds a blocking
  finding, so silently treating an API error as "clean" would be wrong.
  A match in the *target* series itself is deliberately excluded --
  that's `check_stale_version`'s own territory (its "already uploaded"/
  "version collision" cases), reporting it again here would just
  duplicate that finding. Filtering requires reading a matching
  publication's own series back (`archive_lookup.
  publication_series_name`, via `pub.distro_series.name`) -- a lazy
  launchpadlib attribute access with no existing precedent anywhere in
  this codebase (every other call site passes a series IN, never reads
  one back out of a result); flagged as unverified against real
  Launchpad until a live smoke test, same convention as
  `changelog_text()`'s own caveat.
* **No "is this an SRU" gate, unlike #109:** leg 1 (newer-series
  ordering) is naturally a no-op for a devel-targeted MP (nothing is
  newer than devel), but leg 2 (cross-series reuse) is a real problem
  regardless of target -- reusing a version that exists elsewhere in
  the archive is always wrong. Deliberately left ungated rather than
  restricting scope to match the check's SRU-flavored name.
* **Consolidated input-gathering, seb128's call ("worth consolidating
  now in your opinion?"):** this would have been the third check
  independently re-extracting (package, target_series, proposed_version,
  proposed_entry) from an MP or bug (after `check_stale_version` and
  #109's own check) -- a real "keep three copies in sync by hand" risk,
  the same failure class this codebase has been burned by before
  (`_MP_TARGET_SERIES_RE`/`_TARGET_SERIES_RE` needing manual sync
  between `checks.py`/`llm_reviewer.py`). Checked the actual cost first
  rather than assuming: the expensive I/O (MP diff content, bug
  attachment content) is already memoized at a lower layer (#39's
  `_diff_text_cache`, `attachments.py`'s own cache), so duplicating the
  extraction was cheap compute-wise -- the real cost was code
  maintainability, not performance. Extracted `_sru_proposal_inputs`/
  `_sru_proposal_inputs_bug`, used by both #109's
  `check_sru_version_suffix_convention` and this check;
  `check_stale_version` deliberately left untouched (its extraction has
  extra concerns -- the historical-publication rescue, grace-period
  handling -- that make it a different shape, and there was no active
  bug motivating touching working code).
* **Combined into one check, not two, seb128's call:** both legs answer
  the same underlying question ("is this version number actually safe
  to use") and are both `incomplete`-tier, deterministic archive facts
  -- two separate checks would likely fire together on the same root
  problem, producing redundant findings.
* Tests: 571 total (16 new: 14 MP-side covering both legs and every
  failure mode, 2 bug-side). Lint/format clean.

## 111. MP Content Review: update-maintainer Is Not a "Separate Change"

* **Trigger (live, seb128, interimap MP #511434):** the LLM's MP
  content-review (question 2, `triage_mp`'s stanza/diff consistency
  check) flagged a `debian/control` change setting `Maintainer:` to
  Ubuntu Developers and adding `XSBC-Original-Maintainer` as an
  unmentioned "separate packaging change." seb128: this is
  `update-maintainer`, a standard requirement for any Ubuntu delta
  (https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/
  debian-maintainer/#the-update-maintainer-command) -- it's never
  expected to get its own changelog line.
* **Root cause: a prompt gap, not a deterministic-check bug.** The
  deterministic side already knows this convention
  (`checks.check_xsbc_original_maintainer`, Check 12, treats exactly
  this field pair as expected/normal), but that knowledge lives in
  `checks.py` and the LLM's own prompt (`llm_reviewer.py`, a separate
  module that can't import `checks`) has no access to it. The prompt's
  question 2 tells the model to flag "a substantial, separate change...
  present in the diff but entirely unmentioned" -- with nothing carving
  out this specific, well-known packaging boilerplate, the model
  correctly followed its instructions on a case those instructions
  simply didn't anticipate.
* **Fix:** one sentence added to the prompt's existing "do NOT flag"
  list (next to the truncation and implementation-detail exceptions
  already there): a `debian/control` change that only updates
  `Maintainer:` to an Ubuntu team address and adds/updates
  `XSBC-Original-Maintainer` is the standard, automated
  `update-maintainer` convention and never needs a changelog mention.
  Pure prompt-text change -- no plumbing touched, no test asserts on
  this exact wording (prompt content isn't unit-tested verbatim). 571
  tests unchanged, lint/format clean.

## 112. Check 1: a Closed Task Doesn't Mean Every Linked MP Is Reviewed

* **Trigger (live, seb128, declined at the confirmation prompt):**
  `check_administrative_state` closed and unsubscribed
  backport-iwlwifi-dkms bug #2166733 -- "uploaded and awaiting release
  (backport-iwlwifi-dkms (Ubuntu): Fix Committed)" -- but seb128 flagged
  it was wrong: "there is a link merge request which hasn't been
  reviewed and a new debdiff for a 0ubuntu2 version which is a follow
  up for the 0ubuntu1 uploaded."
* **Confirmed live** (read-only `lp` query against the real bug, not
  guessed): one Ubuntu task, Fix Committed; two debdiff attachments
  (`0ubuntu1`, `0ubuntu2`); two linked MPs -- #511049 (`Merged`, the
  0ubuntu1 fix that closed the task) and **#511345, still `Needs
  review`** (the 0ubuntu2 follow-up). Root cause: `check_
  administrative_state`'s bug-side path only ever looked at the bug's
  own Ubuntu task status(es) -- but a single task can only reflect the
  *most recent* transition. A task going Fix Committed when the FIRST
  MP merged says nothing about whether a SECOND, later MP on the same
  bug has been reviewed; this check had no notion of "linked MP" at
  all, unlike `check_nothing_to_sponsor` (#46/#82), which already
  computes exactly this "live (non-Merged, non-inactive) linked MP"
  set for a different reason.
* **Fix:** before treating an all-closed-and-landed bug as
  administratively done, check for any linked MP still `live` (not
  Merged, not in `_INACTIVE_MP_STATUSES`) -- reusing the identical
  `live_mps` filter `check_nothing_to_sponsor` already established,
  not inventing a new one. If any live MP remains, return `False`
  (leave it be) rather than closing; a genuine lookup failure on
  `bug.linked_merge_proposals` returns `None` (retriable), a new
  return value for this check (its docstring updated -- it never
  returned `None` before).
* **Not fully self-healing via facts, worth naming rather than
  glossing over:** once the follow-up MP eventually merges or is
  rejected, this check will correctly re-evaluate to `True` only when
  the *bug's own* facts change enough to re-trigger a pass (a new
  comment, a task-status flip) -- the bug's fingerprint doesn't include
  its linked MPs' `queue_status`. In practice this isn't a live
  problem: the follow-up MP itself is a separate queue entry, triaged
  on its own URL every `--all` pass regardless of the bug's facts, so
  it won't sit unreviewed -- but the bug entry specifically could
  in principle keep returning `False` a while after the MP resolves,
  until something about the bug itself also changes. Not fixed now;
  named so it isn't mistaken for a full fix if it comes up again.
* Tests: 575 total (4 new: live MP blocks closing, a Merged-only linked
  MP doesn't, Rejected/Superseded-only linked MPs don't, a
  `linked_merge_proposals` lookup failure is inconclusive not a
  guess). Lint/format clean.

## 113. SYNCED Close Doesn't Need an Unsubscribe Either

* **Trigger (live, seb128, bitshuffle bug #2167281):** at the
  confirmation prompt, seb128 declined the `unsubscribe ~ubuntu-
  sponsors` write after accepting the comment and the Fix Released
  task-status change: "if we close as fix released no need to also
  unsubscribe sponsors."
* **Same principle #75 already established, just a different code
  path that never got it:** `check_administrative_state`'s own
  Fix-Released handling is silent and deliberately skips unsubscribing
  -- "the bug drops off the next sponsoring-report build on its own...
  unsubscribing changes nothing" (#75). `main.py`'s SYNCED handler
  (the sync-request archive-check close, `_triage_sync`'s "already
  synced" outcome) sets the exact same Fix Released status but had
  always unsubscribed anyway, inherited unchanged from before #75
  established the silent convention -- a leftover inconsistency, not a
  new design decision.
* **Fix:** dropped the `unsubscribe_sponsors` call from the SYNCED
  branch; comment + Fix Released only, matching Check 1's own
  Fix-Released path exactly.
* Tests: 575 total, unchanged in count (`test_synced_status.py`'s
  end-to-end assertion flipped from `unsubscribed == 1` to `== 0`, its
  module docstring updated). Lint/format clean.

## 114. FF-Classification Wording: Don't Presume No FFe Exists

* **Trigger (live, seb128, magnum-capi-helm MP #511257):** the FFe
  bullet ("it will need a Feature Freeze Exception... before it can be
  sponsored") fired flatly, with no awareness of whether an FFe already
  existed. seb128: "I don't know if the fact that there is a FFe bug
  linked to the MP/cited in the changelog is something we notice atm,
  but if we do the wording... needs fixing... If we see there is one
  and it is not approved yet... we should word it 'once the FFe is
  approved'... If we don't have the logic to see if it's approved we
  could be uncommitted about [that]."
* **Confirmed we had zero FFe detection** -- design_journal.md #52
  already named this exact gap as backlog ("the fuller #19 FFe check...
  stays backlog"), so this wasn't a regression, just never built.
* **Checked the real trigger MP live rather than guessing the
  convention:** one linked bug, #2167149, titled **"[FFe] Update
  magnum-capi-helm to 1.4.0 in Stonking"** -- confirming `[FFe]` as the
  real, human title convention (not tag-based; `tags=[]` on that bug).
  Its own Ubuntu task was still `New` and its only comment was the
  submitter's own -- i.e. filed, not yet approved, exactly the case
  seb128 anticipated.
* **Scoped deliberately to detection only, not approval-state
  guessing:** `_linked_ffe_bugs` scans `lp_obj.bugs` for a `[FFe]`-
  titled bug (metadata-only, no new lookups -- bugs are already
  linked) and cites it by number. Approval detection (an `~ubuntu-
  release` member's comment? a specific tag? Launchpad has no single
  structured signal) was deliberately NOT attempted: guessing wrong
  and confidently saying "approved" when it isn't is a much worse
  failure than staying neutral, which is exactly what seb128's own
  fallback asked for. Wording therefore always asks the sponsor to
  *confirm* approval rather than asserting either way, whether or not
  a `[FFe]` bug was found -- the only difference is citing it by number
  when one is.
* Tests: 578 total (3 new: cites a linked `[FFe]` bug and never implies
  none exists, a non-FFe-titled linked bug doesn't get cited and stays
  neutral, a `bugs` lookup failure fails safe to the neutral wording
  rather than crashing the MP review). Lint/format clean.

## 115. Check 7's Bug-Side SRU-Shape Detection Was Too Narrow

* **Trigger (live, seb128, v4l2-relayd bug #2166611):** the posted
  comment bounced on a Check 14 version-precedence problem ("`stonking`
  currently has `0.2.0-0ubuntu1`, which is not higher than the proposed
  `0.2.0-0ubuntu2`") while a human reviewer was engaged. seb128: "The
  outcome there seems off, it should notice that the fix is not in the
  devel series before picking up on the version used for the SRU" --
  i.e. Check 7 (fix-lands-in-devel-first) should have caught the deeper
  problem before Check 14's version-ordering complaint ever became the
  headline.
* **Confirmed live why Check 7 never fired at all:** the bug's only
  task was the plain `v4l2-relayd (Ubuntu): Confirmed` -- no series-
  specific task (`v4l2-relayd (Ubuntu Resolute)` or similar) at all.
  `check_sru_newer_series`'s bug-side SRU-shape gate depends entirely
  on finding one (`_SERIES_TASK_RE`); with none present it concluded
  "not an SRU" and returned `False` before ever asking whether devel
  had the fix. Meanwhile Checks 13/14 (#109/#110) derive their own
  target series independently, straight from the attached debdiff's
  changelog suite field via `_sru_proposal_inputs_bug` -- so they
  evaluated the proposed version fine, but Check 7 never got the
  chance to name the actually-more-fundamental problem first. Two
  checks, two different signals for "is this SRU-shaped," silently
  inconsistent with each other.
* **Fix:** when `check_sru_newer_series`'s bug-side task scan finds no
  series-specific task, fall back to the same `_sru_proposal_inputs_bug`
  Checks 13/14 already use, rather than re-deriving suite extraction a
  third time or giving up. A devel-targeted fallback result is harmless
  (same reasoning the original task-based path already documented:
  nothing is newer than devel, so `newer` comes out empty and the check
  cleanly returns `False`).
* **Deliberately scoped as a single fallback, not a merge of both
  signals:** only tried when there are literally zero series-specific
  tasks. A bug with both a real series task and a differently-targeted
  attachment is left to the existing task-based path unchanged -- rare
  enough, and combining both sources correctly would need real
  priority rules not worth inventing without a live case motivating
  them.
* Tests: 581 total (3 new: a debdiff-only SRU shape still gets
  evaluated and fires on an unhandled newer series, no task and no
  SRU-shaped attachment stays "not an SRU," an attachment fetch
  failure during the fallback is inconclusive rather than a guess).
  Lint/format clean.

## 116. Check 14's Newer-Series Message: State the Real Cause, Confidently

* **Trigger, same v4l2-relayd bug #2166611, next run after #115:** Check
  7 now fired ("SRU to resolute with no sign the fix landed in stonking
  first"), but it's `question`/`verify` tier and got suppressed once a
  human reviewer engaged (#94's rule: only `incomplete` findings survive
  engagement). The posted comment kept only Check 14's "`stonking`
  currently has `0.2.0-0ubuntu1`, which is not higher than the proposed
  `0.2.0-0ubuntu2`" -- accurate, but gave no reason, and read like a
  pure numbering nitpick a version bump alone would fix. seb128: "it
  should notice that the fix is not in the devel series before picking
  up on the version."
* **Explored, then dropped, two suppression-rule fixes** before landing
  on the actual right one: (a) never suppress `verify`-tier findings
  once any `incomplete` finding survives, or (b) fold Check 7's
  evidence into Check 14's message when both fire. Both would have
  worked but treated the symptom (findings.py's suppression policy) as
  the bug, when the real gap was narrower: Check 14 already had the
  evidence to state the cause itself, directly, with no cross-check
  dependency.
* **The actual fix, once seb128 pushed on "can't we just be confident
  here?":** worked through why the archive-version comparison is
  airtight, not a guess. Check 7 stays advisory-only because its
  evidence (bug tasks/MPs/attachments) is indirect and can be stale --
  submitters often lack the privilege to nominate a devel task at all
  (#58's own original reasoning). But Check 14's evidence is a live
  archive-version read: if a newer series' CURRENT published version is
  strictly lower than what's proposed, landing the fix there would
  necessarily have required an upload, which would necessarily have
  raised that version -- there is no scenario where the fix landed but
  the version stayed lower. That's a fact about the archive right now,
  not an inference from possibly-stale metadata.
* **One gap had to close first for that confidence to hold:** the
  comparison used `<=`, including equality. A newer series sitting at
  *exactly* the proposed version doesn't mean "not landed" -- it means
  that version is already published there, which is leg 2's "reused
  elsewhere" case (with more precise wording) and would have been a
  wrong/overlapping claim under the "hasn't landed" framing. Tightened
  to strict `<`; the equality case now falls straight through to leg 2,
  which already independently catches it via `any_series_publication`.
* **Wording, no hedge:** "`stonking` (the development release) is still
  at `X` -- the fix hasn't been uploaded there yet, which SRU policy
  requires before it can land in an older series." The "(the
  development release)" label only applies when the series actually is
  devel (last in `series_names`) -- an intermediate stable series
  between target and devel gets the same "hasn't landed" wording
  without the devel-specific label, since mislabeling it would be a new
  wrong claim of its own. Trailing sentence changed from "Please pick a
  different version" (wrong advice for the "not landed" case) to the
  neutral "Please address the point(s) above," since a single Finding
  can carry either or both legs' bullets.
* **No suppression-rule change needed at all** -- the fix lives entirely
  in Check 14's own message, which already always posts regardless of
  engagement (#94). Simpler outcome than either alternative considered,
  once the actual evidence quality was examined properly instead of
  assumed.
* Tests: 583 total (2 new, 1 rewritten to reflect the leg 1/leg 2 split
  on equality: exact-match-with-no-publication is clean, exact-match-
  with-a-real-publication is leg 2 not leg 1, an intermediate stable
  series being behind isn't mislabeled as devel). Lint/format clean.

## 117. Check 14's Wrapper Sentence Still Misframed Leg 1

* **Trigger, same day, same message #116 just fixed:** seb128, re-
  reading the actual posted comment: "the first line state[s] the
  version is unsafe but that's not the core of the issue." #116 fixed
  the bullet's own wording but left the shared wrapper sentence --
  "The proposed version doesn't look safe to use:" -- unchanged, and
  that framing is itself wrong for leg 1: the fix isn't in devel yet is
  a process/policy gap, not a property of the version string, and no
  version number would resolve it. Leg 2 (a version genuinely reused
  elsewhere) IS about the version choice -- the two problems needed
  different framing, not a shared banner.
* **Fix:** `_sru_version_precedence_verdict` now buckets into two lists
  (`not_landed`, `reused_elsewhere`) instead of one flat `problems`
  list; `_sru_version_precedence_finding` gives each its own intro
  sentence and only `reused_elsewhere` keeps the "pick a different
  version" instruction (correct advice there, wrong for `not_landed`).
  Each bullet's own text was trimmed too, now that the section intro
  already states the general explanation once rather than repeating it
  per newer series.
* Tests: 583 total, unchanged in count (`test_newer_series_lower_
  bounces` reworded to assert the new "doesn't appear to have landed"
  phrasing and explicitly assert the old "doesn't look safe" wrapper is
  gone). Lint/format clean.

## 118. Check 7 Wording: "No Evidence", Not "Isn't Fixed"

* **Trigger (live, seb128, python3-defaults MP #511350, SRU to jammy):**
  Check 7 flagged resolute as unfixed. Bug #2078356's plain
  `python3-defaults (Ubuntu)` task was Fix Released, noble was covered
  by a linked MP, resolute had no task and the description never named
  it -- so mechanical evidence and the LLM text check both came up
  empty, which is correct. The problem was the wording: "It seems like
  this bug isn't fixed in ... resolute" asserts a fact we don't have.
* **Considered and rejected (seb128):** inferring coverage from the
  plain task's `date_fix_released` vs series release dates, or treating
  "plain task Fix Released + no series task" as covered. seb128 prefers
  keeping the evidence model as is (series task / linked MP / debdiff /
  explicit mention in the description, by codename or version, incl.
  "fixed in X and newer" -- already what `review_fixed_in_newer_series`
  asks) and simply stating the absence of evidence.
* **Fix:** wording only -- "There is no evidence of this issue being
  resolved in resolute, which is a supported series (<SRU requirements
  link>). Please make sure to check, and explicitly reflect it in the
  bug description or the bug status." Plural-aware. Tier/kind unchanged
  (question/verify). 583 tests (3 assertions updated), lint clean.

## 119. Check 13: Accept the `~YY.MM.N` Backport-From-Devel Convention

* **Trigger (live, seb128, python3-defaults MP #511350, jammy):**
  `3.10.6-1~22.04.2` got the "doesn't follow the recommended convention"
  advisory, but it follows the documented scheme for backports from the
  development release
  (https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/version-strings/#backporting-from-the-development-release),
  already used by the current -updates upload. ubuntu-lint's
  `check_sru_version_string_convention` only knows the `ubuntu0.N` shape.
* **Fix (seb128: catch obvious cases, the sponsor checks the content):**
  before calling ubuntu-lint, skip when the proposed version ends in
  `~<target series release>.<N>` (release from distro-info, already used
  elsewhere). Deliberately a shape match only -- it doesn't verify the
  upload really is a backport from devel. A `~YY.MM.N` suffix for a
  different series still gets the advisory.
* Worth reporting upstream to ubuntu-lint so its check knows this
  convention too.
* Tests: 585 total (2 new). Lint/format clean.

## 120. FF Classification: Stay Silent When an FFe Request Is Linked

* **Trigger (live, seb128, magnum-capi-helm MP #511257, same MP as
  #114):** after #114 the bullet cited the linked `[FFe]` bug and asked
  to confirm its approval. seb128: "we detected there is a FFe request,
  it is pending, no point telling the contributors about it, he knows."
* **Fix:** when `_linked_ffe_bugs` finds a linked `[FFe]`-titled bug,
  add no finding (logged only). The neutral "please confirm there's an
  approved FFe" bullet still fires when a feature is classified post-FF
  and no FFe request is linked. Approval state is still not checked;
  that remains the sponsor's call.
* Tests: 585 total (1 rewritten: linked FFe bug -> READY_FOR_HUMAN).

## 121. Already-Uploaded MPs Targeting debian/*: No Autoclose Assumptions

* **Trigger (live, seb128, rust-coreutils MP #511575, target
  `debian/sid`):** the "already uploaded, can be closed" comment carried
  the #49 sponsor note about missing Vcs headers. seb128: "the Vcs-
  section doesn't apply when target branch is debian/...".
* **Root cause:** three behaviours in `_classify_against_publication`'s
  matching-content path all assume git-ubuntu's importer will auto-close
  the MP once the upload lands -- the 24h grace defer (#43), the #49
  rich-history diagnosis (A/B1/B2, with its operator pings) and the #48
  fallback ("importer did not auto-close" operator ping, silent on the
  MP). A `debian/*`-targeted MP never lands on its target branch, so
  none of that applies and all three would mislead (a Vcs note that
  can't matter, a false importer alarm, a pointless 24h wait).
* **Fix (seb128 chose all three):** for a target matching
  `_DEBIAN_MERGE_TARGET_RE` (the same `debian/(sid|experimental)` pattern
  `check_target_branch` uses), post the plain "already uploaded as
  `pkg ver` (<link>), so this merge proposal can be closed" comment
  immediately and return "done". `ubuntu/*` targets unchanged.
* **Operator ping kept, adapted (seb128's follow-up):** nothing closes a
  `debian/*` MP on its own and the bot can't set `queue_status` (#25),
  so it still notifies the git-ubuntu maintainers -- as a plain "was
  uploaded, doesn't auto-close, needs closing manually" note rather
  than the #48/#49 importer-failure wording.
* Tests: 587 total (2 new: debian target gets the plain comment with no
  Vcs note and no operator ping; a fresh upload isn't deferred).

## 122. Skip the Convention Advisory When the Version Was Already Bounced

* **Trigger (live, seb128, alsa-ucm-conf MP #509669):** Check 6 bounced
  `1.2.10-1ubuntu5.15` as a same-version-different-content collision
  ("needs to be rebased with a new version number"), and Check 12 then
  added an advisory that the version "doesn't follow the recommended SRU
  convention: ... does not match expected version 1.2.10-1ubuntu5.16".
  seb128: "the version warning is a consequence of the first issue and
  version conflict and the advise seems off". Both true -- ubuntu-lint
  computes `expected = previous + 1`, so a version that duplicates what's
  already published always reads as a convention mismatch, and its
  "expected" value is just the bump Check 6 already asked for.
* **Fix:** main.py sets `version_bounced` when `check_stale_version`
  returns a Finding and skips Check 12 in that case -- the same shape as
  Check 3 being skipped when Check 2 found a wrong target branch (#105).
  Check 12 still runs whenever the version itself wasn't bounced.
* Tests: 588 total (1 new: a version-collision bounce leaves the
  convention check uncalled and the comment free of its wording).

## 123. Newer-Series Escape Hatch: Releases Inherit Fixes

* **Trigger (live, seb128, gtk+3.0 bug #2162853, SRU to noble):** the
  finding named resolute AND stonking, although the description says
  "The current Ubuntu 26.04 (Resolute) archive carries gtk+3.0
  3.24.52-0ubuntu1 ... No Resolute SRU is required" (a comment repeats it
  with tarball hashes). Confirmed live: the description mentions Resolute
  and 26.04, never stonking or 26.10.
* **Root cause:** `review_fixed_in_newer_series` asks one all-or-nothing
  question -- is the text saying ALL listed series are fixed -- so
  `not-stated` was literally correct, and the finding then listed both.
  The missing idea is monotonicity: a release carrying the fix means
  every LATER release carries that version or newer.
* **Fix:** prompt now states that evidence for one release covers every
  later listed release (the series already arrive labelled with their
  YY.MM versions in date order), with an exception for text that says a
  later release regressed.
* **Considered, not done:** a per-series verdict (flag only the
  uncovered ones). The monotonic rule leaves only the narrow case where
  the text covers a newer release but not an intermediate older one --
  which is worth asking about anyway -- and a returned list would need
  validating/mapping back, more failure modes for a non-blocking nudge.
  Backlog if live runs show partial cases.
* **Also noted, not changed:** the escape hatch reads only title +
  description, so newer-series status documented in a comment (as this
  bug also did) still gets flagged.
* Tests: 588 total, unchanged (prompt text isn't asserted verbatim).
* Fixed in passing: the #122 test's import order broke `ruff check` --
  committed because only the tail of `make lint` output was read.

## 124. Check 14 Leg 1: Same-Base SRUs and Reviews In Flight

* **Trigger (live, seb128, spice-html5 MP #508967, SRU to jammy):**
  blocking finding "`noble` is still at `0.2.2-0ubuntu3` (proposed:
  `0.2.2-0ubuntu3.22.04.1`)" under a "fix doesn't appear to have landed
  in a newer series" heading. seb128: "the needs fixing section is weird
  ... also checking the linked bug it is fixed for stonking and seems to
  have PRs for the different series?"
* **Live facts:** jammy and noble both at `0.2.2-0ubuntu3`, resolute
  `0ubuntu4`, stonking `0ubuntu5` and Fix Released; bug #2157521 has MPs
  for jammy, noble, resolute (Needs review) and devel (Merged).
* **Two distinct errors in leg 1:**
  1. **The comparison was meaningless.** `0.2.2-0ubuntu3.22.04.1` extends
     the very `0.2.2-0ubuntu3` noble carries -- the shared base of a
     multi-series SRU, where each series adds its own suffix and they sort
     by series version (noble's `...3.24.04.1` will sort above jammy's).
     Noble wasn't behind at all. #116's "strictly lower proves the fix
     isn't there" reasoning breaks precisely here: "lower" was an
     artifact of the suffix scheme, not evidence.
  2. **The claim contradicted available evidence:** stonking Fix Released,
     noble/resolute MPs in flight.
* **Fix:** leg 1 now skips a newer series when (a) the proposed version
  is that series' version plus a `.`/`~`/`+` suffix (`_extends_version`),
  or (b) that series has a linked MP in any status but Rejected/
  Superseded (`_mp_covered_series`, reusing `_bug_sponsoring_venue_series`
  so it agrees with Check 7's evidence model). Leg 2 unchanged.
* Tests: 592 total (4 new: same-base `.YY.MM.N` and `~YY.MM.N` suffixes
  are not "behind", a series with a linked MP isn't flagged, a series on
  a genuinely older base with no MP still is).

## 125. An FFe for devel Is Not an SRU

* **Trigger (live, seb128, backport-iwlwifi-dkms bug #2159856):** the bug
  was bounced with "This looks like an SRU, but the bug description
  doesn't follow the official SRU bug template ... This uses an FFE
  template (Rationale/Scope/Regression Potential/Testing)". seb128: "why
  do we think that's a SRU? the linked MP and bug task are targetting
  stonking (=devel)".
* **Root cause, confirmed live:** `_is_sru` matches any canonical SRU
  section header, and `_SRU_SECTION_RE` includes `regression potential`
  (older SRU templates use it) -- which FFe templates carry too. This
  bug's `[ Regression Potential ]` alone made it SRU-shaped, though its
  tasks are `(Ubuntu)` + `(Ubuntu Stonking)` (stonking IS devel), its
  only MP targets `ubuntu/devel`, and it has no `sru` tag.
* **Fix:** `triage_bug` now also requires something to actually point at
  a stable series before routing to the SRU template review. New
  `_targets_only_devel(lp_obj, devel_name)`: no open series-specific task
  for a non-devel series, and no linked MP targeting one. An explicit
  `sru` tag still wins. Fails open (routes as before) when devel can't be
  determined or the metadata can't be read. Regexes untouched -- dropping
  `regression potential` from them would miss real older-style SRUs.
* **Two gaps closed right after (seb128 asked what counts as "points at
  stable"):** a Rejected/Superseded MP targeting a stable series no
  longer counts, and a debdiff attachment does -- its own changelog
  stanza names the upload target, read straight from the header
  (`attachments.review_target` + `_CHANGELOG_SUITE_RE`, pocket suffix
  stripped, UNRELEASED ignored). No LLM involved: seb128 rightly
  questioned my phrasing, which had confused the module name
  (`llm_reviewer.py`) with needing a model. `attachments.py` is
  stdlib-only, so importing it here adds no cycle.
* Tests: 603 total (11 new: FFe text alone still reads SRU-shaped, the
  devel-only combination suppresses it, a stable task or stable-targeted
  MP doesn't, a closed stable task doesn't count, unknown devel doesn't
  suppress, plus two triage_bug routing tests including the `sru` tag
  override).

## 126. Check 1: A Multi-Series Debdiff Set Isn't Done

* **Trigger (live, seb128, sabnzbdplus bug #2164656):** Check 1 closed
  the bug and unsubscribed on "sabnzbdplus (Ubuntu): Fix Committed",
  though four debdiffs are attached -- `4.5.4+dfsg-4ubuntu0.1`,
  `4.2.2+dfsg-3ubuntu0.1`, `3.5.1+dfsg-1ubuntu0.1`,
  `3.0.0~0git20200408+dfsg-1ubuntu0.1` -- i.e. a security SRU set with one
  debdiff per supported series. Only the devel upload had landed; the
  rest were still unsponsored.
* **Root cause:** the same blind spot as #112 (a closed task says nothing
  about other pending work) but via attachments rather than MPs. Only the
  plain `(Ubuntu)` task existed -- nominating per-series tasks needs
  privileges most submitters lack -- so the task table read as "all
  closed and landed".
* **Fix:** before closing, read each debdiff's own upload target with
  `_bug_attachment_target_series` (#97, the stanza suite field, not the
  filename) and keep the bug in the queue when one names a series no
  CLOSED task covers. The plain `(Ubuntu)` task counts as covering devel
  (via `archive_lookup.devel_codename`). An attachment fetch failure
  returns False (don't close this pass) rather than risking a wrong
  close.
* Tests: 607 total (4 new: a multi-series set stays open, a devel-only
  debdiff still closes, a debdiff whose series has its own closed task
  still closes, an unfetchable attachment doesn't close).

## 127. Bug Bounces Scope Incomplete to the Reviewed Debdiff's Series

* **Trigger (live, seb128, swift bug #2156199):** a stale-version bounce
  for the stonking debdiff (`2.38.0+git...-0ubuntu2` older than the
  archive's `2.38.1-0ubuntu1` in stonking) then proposed setting BOTH
  `swift (Ubuntu)` and `swift (Ubuntu Resolute)` Incomplete. seb128: "the
  version conflict is for stonking so it shouldn't propose to mark
  resolute as incomplete probably?"
* **Root cause:** `set_bug_tasks_incomplete` walks every open `(Ubuntu*)`
  task (#70), which is right for a single-series bug but wrong for a
  multi-series SRU: all bug-side checks read ONE attachment (the newest
  usable one, `attachments.review_target`), so their findings speak for
  that series alone.
* **Fix:** new `checks.bounce_task_targets(lp_obj, lp_client)` returns the
  task name(s) matching the reviewed debdiff's own suite (plain
  `(Ubuntu)` = devel via `devel_codename`), passed to
  `set_bug_tasks_incomplete(only_targets=...)`. Falls back to None (=
  every open task, pre-#127 behaviour) when there's no usable attachment,
  the suite can't be read, or no task matches it -- scoping must never
  silently skip the bounce.
* **Considered, not done:** a `series` field on `Finding` scoped per
  finding. More accurate for mixed cases (a changelog-hygiene finding
  applies to every series) but it touches the Finding schema and every
  producer; no live case needs it yet.
* Tests: 611 total (4 new: devel debdiff scopes to the plain task, a
  series debdiff to that series' task, no attachment and an unmatched
  suite both fall back to all tasks). `FakeTriageClient` grew the same
  parameter.

## 128. ubuntu/<series> Is the Release Pocket, Not a Wrong Branch

* **Trigger (live, seb128, xrdp MP #507677):** Check 2 bounced an MP
  targeting `refs/heads/ubuntu/resolute` with a resolute changelog entry,
  demanding `resolute-devel`. seb128: "I don't think targetting
  'resolute' instead of 'resolute-devel' is an issue ... to me they are
  aliases", and asked to check the documentation.
* **Documentation checked** (git-ubuntu uploads page): they are NOT
  aliases -- `ubuntu/jammy` is the release pocket as published,
  `jammy-devel` the tip including `-updates` and anything staged in
  `-proposed` (that page's own example shows different hashes). But
  `-devel` is a recommendation ("Most commonly, it will be the -devel
  branch you're interested in"), not a rule, and the two branches are the
  same commit whenever nothing has been SRU'd since release -- the common
  case, which we were blocking.
* **Fix (seb128's "mix of 2 and 3"):** for the RIGHT series on the plain
  `ubuntu/<suite>` branch, always say `-devel` is the recommended target
  and why (it includes SRUs already in `-updates`/`-proposed`), but only
  block when that branch is actually behind in content -- i.e. another
  pocket carries a newer version than the release pocket
  (`ubuntu_versions` already returns per-pocket entries). Advisory
  otherwise, and advisory too when the pocket lookup or package name
  isn't available. A genuinely wrong series still bounces unchanged.
* Tests: 615 total (4 new: advisory when not behind, incomplete when
  `-updates` is ahead, advisory when the pocket lookup fails, wrong
  series still bounces).

## 129. Skip the Convention Advisory for Dotted Debian Revisions

* **Trigger (live, seb128, xrdp MP #507677):** advisory claimed
  `0.10.1-4.1ubuntu0.1` "does not match expected version
  `0.10.1-4ubuntu0.1`". seb128: "why does it expect 0.10.1-4ubuntu0.1?
  resolute has 0.10.1-4.1 so 4.1ubuntu0.1 is the correct version".
* **Root cause is an ubuntu-lint bug**, reproduced directly: its expected
  version comes from only the leading digits of the Debian revision, so an
  NMU-style `4.1` reads as revision `4` with `.1` as an Ubuntu revision.
  Confirmed still unfixed on upstream HEAD (`6c0dad0`, release 0.2.3),
  where the line is `re.search(r"[0-9]+", prev_version.debian_version)`;
  the VM runs the 0.2.1 deb, which has the older `-[0-9]*` form with the
  same flaw.
* **Fix prepared upstream** (seb128: "if it's an ubuntu-lint bug let's fix
  it there?"): `re.match(r"[0-9]+(?:\\.[0-9]+)*", ...)` so the whole
  dotted revision is matched. Verified against a clone: unpatched FAILs
  with the wrong expectation, patched passes; their suite is unchanged (47
  pass, 12 skip, 12 pre-existing errors from a missing `pytest-mock`).
  This sandbox has no `gh`, so the PR is handed over as a paste-ready
  brief.
* **Local workaround meanwhile:** skip the advisory when the previous
  version's Debian revision contains a dot. Marked DROP THIS in the code
  and in STATUS.md's backlog -- it becomes dead weight as soon as a fixed
  ubuntu-lint is packaged and installed.
* **Also noted:** nothing pins or logs the installed `ubuntu_lint`
  version, so its behaviour can shift under us on upgrade (same class as
  #108's ruff drift). Backlog.
* Tests: 617 total (2 new: a dotted revision is skipped, including when
  the proposed version really is odd).

## 130. Runtime State Lives in the Cache Dir, Not the Checkout

* **Trigger (seb128, opening the metrics/stats discussion):** "the stats
  should be stored in a cache on the system where the bot runs and not in
  the Vcs". `audit.jsonl` and `state.db` were gitignored, so nothing was
  ever committed, but both defaulted to the *current working directory* --
  i.e. the checkout, one `git add -f` away from being committed, and a
  different file whenever the bot is run from elsewhere.
* **Fix:** both default to `~/.cache/ubuntu-sponsoring-frontdesk/` (where
  the OAuth token already lives), env-overridable as
  `SPONSORING_BOT_AUDIT` / `SPONSORING_BOT_STATE`, same convention as the
  credentials/cache/config paths (#107). The directory is created on use.
  seb128 moved the existing files by hand, preserving 721 audit rows and
  the facts snapshots -- otherwise the first run would have started a
  fresh log and re-triaged the whole queue.
* **Done as its own commit before the stats work** (seb128's call), so the
  path move and the new metrics records don't land mixed together.
* Tests: 622 total (5 new: default paths, env overrides, directory
  creation).

## 131. Per-Item Audit Record + stats.py

* **Request (seb128):** collect metrics on what the bot catches, what it
  misses, plus token use, to retrospect on how the service works; a
  feedback mechanism seen as out of scope for now.
* **What already existed:** `audit.jsonl` has every write and every LLM
  call with tokens and cost (#100), so spend, write volume, decline and
  error rates were already derivable. The gap was *what was found*: a
  `comment` row keeps only the first line of the posted text, so "which
  checks fire most" was only recoverable by re-parsing comment bodies --
  fragile, and it breaks every time we reword a finding (which #116-#128
  did repeatedly). The other gap was the denominator: nothing recorded
  clean items or why a pass stopped.
* **Design agreed before implementing:** one `action="triage"` row per
  item, with structured data in a new `extra` field (`detail` stays the
  human-readable one-liner), plus a read-only `stats.py`. seb128 chose
  (a) attaching check names at main's dispatch sites over (b) adding a
  `check` field to `Finding` -- no schema change, and the LLM-derived
  findings have no single check name anyway. Audit-only for v1 (no
  `state.db` reads).
* **Implementation notes:** `ItemReport` collects findings/suppressed/
  closing/engaged/outcome; the outcome comes from a `_RecordingStateManager`
  wrapper around the real state manager, since every terminal path already
  calls `update_status` -- that avoided threading a report through all 10
  return sites. `llm_reviewer.item_usage()` exposes per-item calls/tokens/
  cost (previously only per-run totals existed). Suppression is recorded by
  object identity, not by comparing tier/kind dicts (two checks can produce
  identical-looking findings).
* **stats.py** reports outcomes, findings by check and by tier, what
  engagement suppressed, findings on items whose write was declined (the
  closest thing to a wrong-finding signal we have -- your `n` at the
  prompt), LLM calls/tokens/cost with the top spenders, and errors. It
  tolerates a log it doesn't fully understand: rows predating #131, a
  truncated last line, missing `extra`.
* Verified against the real 722-row log: writes, LLM and error sections
  populate; `items: 0` until the next run writes the first triage rows.
* Tests: 633 total (11 new for stats.py and the record; `FakeTriageClient`
  gained a `FakeAudit`).
* **Noted, not built:** `audit.jsonl` grows unboundedly (231 KB for ~2
  months). seb128: small by current standards -- note and watch. Also
  still open: the feedback mechanism, and reading `state.db` for a
  "current queue" view.

## 132. Check 15: A No-Change Rebuild Takes a buildN Revision

* **Trigger (seb128, a case the bot missed):** an MP proposed a no-change
  rebuild of a package in sync with Debian using `-1ubuntu1` instead of
  `-1build1`
  (https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/version-strings/#no-change-rebuilds-build).
  The MP was deleted, but the branch survived
  (~chawthorne/gfarm2fs `gfarm2fs-fuse-transition`), so the real diff was
  read rather than reconstructed from description.
* **Not an SRU concern:** a no-change rebuild belongs to a devel
  transition and is never SRU'd, so Checks 13/14 (which skip devel) could
  never have caught it. Standalone check, no series gating.
* **ubuntu-lint doesn't cover it:** its `check_missing_version_suffix`
  accepts `ubuntu` *or* `build`, so `-1ubuntu1` passes.
* **Trigger design, corrected twice by seb128:**
  1. My first idea was "diff touches only debian/changelog". The real
     branch also ran update-maintainer, changing `Maintainer`/
     `XSBC-Original-Maintainer` in `debian/control`, so changelog-only
     alone would have missed it.
  2. I then proposed matching the changelog text ("no-change rebuild").
     seb128 rejected that: people also write "rebuild for the <x>
     transition", and the phrase says nothing about whether a delta
     exists. Correct signal is structural -- the diff carries no
     functional change.
  So: fires when the only changed paths are `debian/changelog` and,
  optionally, `debian/control` with every changed line a Maintainer/
  XSBC-Original-Maintainer field. Any other file or control field means a
  real delta, and then `ubuntuN` IS right.
* **Expected version:** `buildN` incremented when one exists, else
  appended -- the live case sits on `1.2.16-1.1build1`, so the answer is
  `build2`, not `build1`. Skips when the previous version isn't visible in
  the diff context rather than guessing N.
* **Tier: incomplete** (seb128): deterministic, documented, trivial to fix,
  and an `ubuntuN` revision invents a delta later merges try to preserve.
  MP and bug debdiff (seb128 asked for both).
* One existing fixture (`test_human_engaged`'s `_ONLY_FINDING_DIFF`) was a
  changelog-only diff claiming a code fix, so the new check fired on it;
  gave it a `debian/patches/series` change so it keeps testing the LLM
  covered-finding filter.
* Tests: 641 total (8 new). Not yet live-verified: the trigger MP was
  deleted, so this waits for the next real rebuild.

## 133. Workshop Definition for a Sandboxed Hacking Setup

* **Request (seb128):** add a [Workshop](https://ubuntu.com/workshop/docs/)
  configuration for an easy sandboxed hacking setup. Also flagged as a
  precursor to charming the bot (a *machine* charm here, unlike the
  ubuntu-manpages-operator example).
* **Format learned from the tool, not the docs** (the definition reference
  is behind Canonical SSO): `workshop 0.9.7` is installed, and
  `workshop init` writes `.workshop/<name>.yaml`. The in-project SDK shape
  came from canonical/ubuntu-manpages-operator#67:
  `.workshop/<sdk>/sdk.yaml` consumed as `project-<sdk>`, with
  `hooks/setup-base`, `hooks/setup-project`, `hooks/check-health`.
* **Built and verified for real, three launches:**
  1. First failed -- `setup-base` exit 127: a minimal 26.04 image has
     neither `pip` nor `add-apt-repository`, so those are installed first.
  2. Second failed -- `check-health` "health status is unknown": health
     hooks must report via `workshopctl set-health okay` /
     `--code=<code> error "<msg>"`, and run as root, dropping to the
     workshop user for the checks (pattern taken from the manpages hook).
  3. Third launched; `workshop run -- check` runs all 652 tests inside.
     Note the `--`: without it Workshop can't tell an action name from a
     workshop name.
* **base ubuntu@26.04** (seb128 confirmed it as the better default now the
  LTS is out): it also lets `python3-ubuntu-lint` install from
  `ppa:enr0n/ubuntu-lint` (seb128 supplied the PPA), so Check 13 is
  exercised in the workshop even though the VM on 24.04 can't (#109/#129).
  Best-effort: if the PPA or package is unavailable the build still
  succeeds, the check fails safe and its tests skip.
* **No language SDK and no uv:** the bot runs on system Python
  (`apt_pkg` is a compiled extension tied to it), and the container
  already provides the isolation uv would.
* **Actions trimmed to `check | stats | triage`** (seb128: six was too
  many; `lint`/`unit`/`smoke` are reachable via `workshop exec`).
  `triage` no longer passes `--dry-run` -- `main.py` defaults to it, so
  the flag was noise and hid that a write mode can be passed deliberately.
* **Credentials: configure once, by hand** (seb128's model, which matches
  how Workshop actually behaves -- a container you keep, not a fresh
  sandbox per command). Nothing is copied or mounted in from the host: the
  Launchpad authorisation and the opencode login are done once, inside.
* **Persistence via mount plugs.** A `refresh` that re-provisions clears
  the container's home, which would have cost that setup every time the
  definition changed (verified with a marker file). The fix is the
  documented mount interface (seb128 pointed at the how-to after I wasted
  a batch of guesses on the attribute name -- it is `workshop-target`):
  our SDK declares a `state` plug for
  `~/.cache/ubuntu-sponsoring-frontdesk`, so the OAuth token, audit.jsonl
  and state.db (#130) survive. Verified: marker file intact across a
  re-provisioning refresh. Workshop backs each plug with a managed host
  directory under `~/.local/share/workshop/id/<id>/dev/mount/`, listed by
  `workshop info dev` -- outside the checkout, so it can't be committed by
  accident. This is the same mechanism the opencode SDK uses
  (`opencode-config`, `opencode-data`), visible in
  `workshop connections`.
* **opencode comes from Canonical's `opencode` SDK** (seb128 found it with
  `sdk find opencode`; I had written a manual installer step first, which
  was both a 185MB download and lost on every refresh). Composing the SDK
  gives `opencode` 1.18.33 on PATH and persists its config and auth. The
  login stays manual -- it's per-person. `setup-project` still writes the
  tool-less `sponsoring-reviewer` agent config if absent, since that is
  the security-critical part (#99), is configuration rather than a secret,
  and now lands in the persisted config mount.
* **`ubuntu-lint` has no SDK** (`sdk find` finds none) and isn't on PyPI,
  so the PPA stays: it's also what the production VM installs, whereas a
  git install would pin a commit and could disagree with it.
* **Running actions: name the workshop** -- `workshop run dev check`. A
  single bare argument is ambiguous (Workshop can't tell an action from a
  workshop name) for any action, not just `check`; `workshop run -- check`
  is the other way out.
* **The container is not a credential boundary** -- authorising the real
  bot account inside it grants that account's write access to whatever
  runs there. Said plainly in CONTRIBUTING.md; `--dry-run` is the safety.
* Docs: new CONTRIBUTING.md (beginner overview, first-run, credentials,
  the refresh caveat), README "Hacking" section, `.workshop.lock`
  gitignored.

## 137. A Contributor-Facing Checks Reference

* **Request (seb128):** the flow chart "is not really user readable, it has
  implementation detail". Wanted instead a table of every check, "to make
  easy for people to understand and allow me and contributors to review the
  wording and choices" -- one line per check, with the name, what it does,
  the text of the comment, and the resulting action (status change,
  unsubscribe, Mattermost, ...). Markdown rather than HTML, so GitHub
  renders it straight from the repo.
* **Rewrote `doc/CHECKS.md`** for that audience. It was a developer index:
  five categorised tables keyed by function name, no check numbers, no
  posted wording, no action column -- so it couldn't answer either of
  seb128's two questions (what will the bot say to me, and what will it do).
* **The wording lives below the table, not inside it** (seb128 chose this
  over inlining it). Findings run to several sentences with a doc URL; in a
  table cell both the rendered page and the raw Markdown become unreadable,
  and a wording change would diff as one enormous line. The table links to
  a short subsection per check that quotes the text verbatim, placeholders
  left visible, since the placeholders are part of what's being reviewed.
* **Gates and skips are prose, not rows** (seb128: "maybe not in the same
  table/section though"): "Why the bot sometimes says nothing" collects the
  sponsors-subscription gate, private items, kernel packages, the new-bug
  grace, unchanged facts, inconclusive lookups, reviewer engagement and
  reviewer-covered findings. They explain silence rather than producing it.
* **Operator notifications get their own short section**, because they are
  the one output no contributor ever sees.
* **`tests/test_checks_doc.py` guards the drift** (seb128 picked the
  test-enforced option): every `def check_*` must be named in the doc, and
  every blockquote in the doc must still match a literal in `checks.py` or
  `llm_reviewer.py`. It compares whitespace-normalised text with
  `{placeholder}` spans as wildcards, so reflowing a source string is fine
  but changing the words fails. Verified it bites both ways by breaking each
  half on purpose. Deliberately source-text based: findings are built from
  live data, so introspecting templates would mean reshaping every check.
* **Found while writing it:** `main.py` had two "Check 12" comments and no
  Check 13 -- the SRU version-suffix convention check is Check 13 in its
  `checks.py` docstring (#109) but was labelled 12 at its call site. Fixed
  the comment; the doc's number column now has one meaning.
* **`AGENTS.md` (new)**, at seb128's suggestion: the repo had no
  agent/contributor instructions file at all, so the conventions lived only
  in this journal. States the new one (a wording/tier/action change updates
  `doc/CHECKS.md` in the same commit) alongside the ones already in force:
  journal entry per behavioural change, the `False`/finding/`None` contract,
  the tool-less LLM agent, `make all` read in full, 72-column commits.
* **The flow charts stay** (seb128: "keep it for now"), with a backlog item
  in `doc/STATUS.md` for a contributor-facing diagram -- and a note that
  `flow.dot` is itself stale, stopping at Check 12 with no nodes for Checks
  13-15 or `PENDING_UPLOAD_QUEUE`.

### 137 addendum: the flow chart caught up

Brought `doc/flow.dot` back in line with the code and regenerated
`flow.svg`/`flow.png` (seb128 asked for this once the table existed):

* **Added the three missing checks** -- 13 (version-suffix convention),
  14 (version precedence), 15 (no-change rebuild) -- wired in `main.py`'s
  real order, between Check 11 and Check 12, with Check 13's "skipped when
  Check 6 already bounced the version" (#122) on the node.
* **Added the missing terminal state** `PENDING_UPLOAD_QUEUE` (#55) as a
  Check 6 verdict, and included it in the "facts are not persisted" note
  alongside `PENDING_ARCHIVE_IMPORT` and the silent path.
* **Added two gates that were never drawn**: the kernel-package skip (#136,
  with the DKMS exception spelled out) and the ten-minute new-bug grace.
* **Corrected two stale labels**: Check 2 still claimed an SRU-shaped MP
  *must* target `ubuntu/<series>-devel`, which #128 changed to an advisory
  unless the release-pocket branch is actually behind; Check 7 was labelled
  advisory, but it is question/verify tier and #134 reworded it.
* **Added the upkeep rule to `AGENTS.md`**, with the `dot -Tsvg`/`-Tpng`
  commands. Worth stating explicitly because no test can detect a stale
  diagram -- that is precisely how this one drifted three checks behind
  while the suite stayed green.

The numbering fix itself (`main.py`'s duplicate "Check 12") shipped with
the main #137 commit.

### 137 addendum 2: a contributor's-eye diagram

seb128 asked whether the flow chart could "easily" be made user
understandable. Not by editing `doc/flow.dot`: that answers *what does
`triage_url` do*, while a contributor is asking *what happens to my
submission*. One diagram can't do both without serving neither, so this is a
second, much smaller one -- about ten nodes, the journey and its outcomes,
with the checks themselves left to the table that now sits below it.

* **Mermaid, inside `doc/CHECKS.md`**, not a fourth `.dot` file. GitHub
  renders Mermaid inline, so the diagram sits directly above the table it
  introduces, there is no committed `.svg`/`.png`, and no regeneration step
  -- removing the exact failure mode the `flow.dot` drift just demonstrated.
  Trade-off accepted: it can't be rendered locally without the npm
  `mermaid-cli`, but GitHub shows an explicit error box for bad syntax
  rather than failing silently.
* **Built around the three things contributors get wrong**, stated under the
  diagram: a bot comment is not a rejection; an Incomplete bug must be set
  back to New to re-enter the queue; silence usually means it is queued for
  a human. The loop back from "needs fixing" through "set it back to New" is
  drawn explicitly, and the 30-day sweep hangs off it as a dotted edge.
* The four outcomes are colour-coded on the same convention as `flow.dot`
  (green = resolved/with a human, orange = waiting on the contributor, grey
  = quiet).

## 138. Record WHY a Pass Couldn't Act

* **Found by running the metrics** (#131) over 30 days of the live VM's
  audit trail, at seb128's prompting: 205 items triaged, and **143 of them
  (70%) ended `inconclusive`** -- posting nothing, persisting nothing,
  retried next run. Only 28 items ever produced a finding. If that is the
  steady state, most of the queue is being re-triaged forever without the
  bot acting.
* **The audit couldn't say why.** `inconclusive` was a bare bool set at 16
  sites in `_triage_url`, and the row recorded only the outcome. Since an
  inconclusive pass produces no finding and no write, the failing check is
  invisible in every other section of the report -- the one case the stats
  were least able to explain was also the most common.
* **Fix:** `mark_inconclusive(reason)` replaces the bool, naming the check
  whose lookup returned None (or `facts:<field>` for a fingerprint lookup),
  carried in the audit row's `extra["inconclusive"]` and counted by
  `stats.py` as "Inconclusive passes, per failing lookup". Also covers the
  two silent exits after the gate -- Check 7's own None and the engagement
  check's unreadable history -- which previously landed in the same bucket
  with no trace at all.
* **A wrong diagnosis I had to walk back:** `engaged: None` appeared on 140
  of the 143, which looked like the engagement check failing. It isn't: the
  inconclusive gate runs *before* engagement is consulted (`main.py:558` vs
  `:588`), so those items exit earlier and the field is simply never set.
  Worth remembering when reading these rows -- `engaged: None` on an
  inconclusive item means "not reached", not "unreadable".
* **The decline numbers are not a quality signal** (seb128): 83 comments
  declined vs 50 performed, because the account in use has no permission to
  unsubscribe `~ubuntu-sponsors`, so he has been doing that by hand pending
  a dedicated bot account in the team. `stats.py` called that section a
  "rough wrong-finding signal", which would have misled anyone reading it
  later; relabelled, with a pointer to the Writes section.
* Reasons are deduplicated and kept in the order the checks were reached,
  so a row reads as the sequence of what failed. Rows predating this entry
  have no `inconclusive` key; `stats.py` treats them as empty (tested).

### 138 addendum: every no-op path names itself

The first live run after #138 showed the record was still misleading: 46 of
81 items came back `inconclusive` but only ONE carried a reason. The other
45 were the facts-unchanged gate -- the bot correctly doing nothing on items
it had already triaged. The audit row defaulted to `"inconclusive"` for any
path that never called `update_status`, which lumped healthy skips together
with failed lookups. That is what made the 30-day figure look alarming, and
it is what sent me chasing a non-existent lookup failure.

Each silent exit now sets its own outcome -- `skipped-unchanged`,
`skipped-private`, `skipped-not-queued`, `skipped-too-new`, `load-failed`,
`lookup-failed` -- next to the existing `skipped-kernel`. `"inconclusive"`
is left as the default only for the genuine case, where a check's lookup
returned None and `extra["inconclusive"]` names it.

Rows written before this keep the old label, so historical percentages stay
unreadable; the distinction starts with the next run.

## 139. Only Triage Ubuntu Packaging Merge Proposals

* **Found by the first live `--all --dry-run` pass** (#138's data): 26 items
  would have been bounced, and **24 of them were abandoned merge proposals
  on upstream projects** -- ufc, jockey, backintime, click-webapps,
  ubuntu-system-image, ubuntu-nl-artwork -- created between 2009 and 2016.
  Only 2 of the 26 were genuine packaging items. Check 9 fired on every one
  of them, because an upstream project branch has no `debian/changelog`, so
  a write-mode run would have asked long-departed contributors to add one.
* **Root cause, traced end to end with seb128** (his checkout of the report
  generator, `edit-acl`, and the production log at
  sponsoring-reports.ubuntu.com/log): `sponsors_page.py` runs
  `get_branches()` for *every* team holding Archive Upload Rights and files
  the results onto the general page -- the team needn't be a sponsoring one.
  On 2026-09-30 the DMB retired the Ubuntu GNOME team, and Launchpad handed
  the defunct `ubuntugnome` package-set permissions to Registry
  Administrators. `registry` thereby entered the report's uploader set for
  the first time, and the ~30 stale review requests it has accumulated since
  2009 went straight onto the sponsoring queue. The production log shows
  them plainly: `INFO: Added weblive: ... for registry`.
* **Theories I had to discard along the way**, each killed by evidence
  rather than argument: that `~ubuntu-sponsors` was still their requested
  reviewer (it isn't -- `registry` is, and ubuntu-sponsors' 37 requested
  reviews are all git, 2020-2026); that landing the git-skip fix had
  unmasked them (no `AttributeError` anywhere in the production log -- the
  only crashes are HTTP 502/503 from `lp_scrape_mps`); and that obsolete
  series were the signal (seb128: an SRU can target any supported series, so
  the series a permission sits in says nothing).
* **Our fix is a guard, not a workaround for the report.**
  `is_packaging_mp()` skips a merge proposal that isn't about an Ubuntu
  source package -- metadata only, no lookups, so it gates the pass beside
  `is_kernel_item` (#136), with outcome `skipped-not-packaging`. A proposal
  counts as packaging when its URL carries `/ubuntu/+source/<pkg>/`, when
  its target follows the git-ubuntu branch convention (team forks, #71), or,
  for bzr, when the target branch lives under the distribution. Bugs are
  never skipped: they reach the queue through a sponsoring team's
  subscription, which `check_sponsoring_team_subscribed` already filters.
* **The report is being fixed too** (seb128 reported it; a patch sits in his
  checkout adding `BLACKLISTED_UPLOADER_TEAMS = ("registry",)`), but the
  guard stays regardless: the next flavour team to be retired would do the
  same thing, and the bot shouldn't depend on the queue being right.
* **Polluted records removed** at seb128's request: 33 audit rows for those
  24 proposals, all from the dry-run pass (no production rows, no writes),
  plus their 24 `state.db` entries. $0.0826 of LLM spend went with them.
  Backups in the session scratchpad. `check_missing_changelog_stanza` --
  23 of 33 findings in that window -- disappears from the stats entirely
  once they're gone, which is the measure of how badly they skewed it.

## 140. The Archive Changelog Fetch Needed a Retry

* **Found by #138's new record**, on the first clean pass after the queue
  was fixed: 3 of 55 items came back inconclusive, and the reason field
  named them -- `check_sru_version_suffix_convention` three times,
  `check_stale_version` once. That is exactly what #138 was built to show;
  before it, these were indistinguishable from the 43 healthy
  `skipped-unchanged` items.
* **Cause:** every one was `could not fetch changelog at ...: The read
  operation timed out` -- a single 15s attempt at
  `pub.changelogUrl()`. Measured live, that endpoint's latency is wildly
  variable: the same URL took 39.5s then 1.0s on consecutive tries, and
  another took 0.4s then 59.7s. A 15s budget with no retry is simply too
  tight, and an inconclusive pass persists nothing, so each failure costs
  a full re-triage of the item next run.
* **Fix:** raise the budget to 45s, and memoize successful fetches by URL.
  The memo matters on its own -- the log showed the *same* changelog fetched
  twice within one item (check_stale_version and the version-suffix check
  both need it), so a slow moment was being paid for twice. Same reasoning
  as the diff_text memo (#33/#37).
* **No retry loop, on seb128's call.** I had written one; he pushed back:
  an inconclusive pass already re-triages the item next run, so a second
  retry layer is duplication, and Launchpad's response times are a
  temporary state of their infrastructure (scraper load) that they will
  have to fix -- not something to complicate this code around. Waiting
  longer is the honest fix; the cron loop remains the fallback.
* **Only successes are cached.** Caching a failure would turn one slow
  moment into a whole pass of inconclusive items, which is precisely the
  failure mode being fixed. The cache is capped at 64 entries so a long
  `--all` run can't grow it without bound, and the tests reset it between
  cases (it is process-lifetime state, which is what a run wants and what
  leaks between tests).

### 140 addendum: the same budget for every librarian fetch

seb128 asked whether the other librarian reads needed the same treatment.
They did -- `changelog_text` was simply the one the stats happened to catch:

* `_LIBRARIAN_TIMEOUT` (45s) now covers all four plain, unauthenticated
  fetches of a librarian file: the changelog, the `.dsc` (nativeness
  detection, #60), a publication's `.changes` (rich-history diagnosis, #49)
  and a queue upload's `.changes` (#56). All four hit the same
  infrastructure, and a timeout in any of them costs the whole item.
* Debian's madison query keeps its 15s: different service, no measured
  problem. Raising it "to match" would have been cargo-culting.
* **`process_queue`'s fetch of sponsoring.json had no timeout at all**, so a
  stalled report server would hang an `--all` run indefinitely -- no items
  triaged, no error, nothing in the audit trail. It now has 60s. Found only
  because the question prompted an inventory of every urlopen call, which is
  a good argument for asking it.

### 139/140 addendum: documentation caught up

Applying `AGENTS.md`'s own rule rather than waiting to be asked:

* `doc/CHECKS.md` gains the #139 skip under "Why the bot sometimes says
  nothing" -- a contributor whose upstream-project MP is ignored should be
  able to find out why -- and the inconclusive bullet now mentions that each
  silent path records its own outcome since #138.
* `doc/flow.dot` gains the `is_packaging_mp` gate between the private-item
  and kernel guards, plus a note listing the audit outcomes, since
  "inconclusive" no longer means "any path that didn't call update_status".
  Rendered to `flow.svg`/`flow.png`.

## 141. Probe ubuntu-lint's Behaviour, Not Its Version

The #129 workaround (skip the advisory when the previous version has a
dotted Debian revision) has to be deleted once a fixed ubuntu-lint is
installed, and nothing would have told us that day had come. The backlog
asked for the installed version to be logged.

* **A version string can't answer it.** This host's deb is
  `0.2.1ubuntu~26.04.1~ppa1`, while the Python metadata that deb installs
  reports `0.1.0` -- upstream never bumped it. Logging either number would
  have been worse than nothing, since both look authoritative.
* **So probe the behaviour instead.** `lint_handles_dotted_revisions()`
  runs the installed library against a two-entry changelog that is exactly
  the #129 case -- previous `0.10.1-4.1`, proposed `0.10.1-4.1ubuntu0.1` --
  and reports True when it is accepted, False when the library still
  expects `0.10.1-4ubuntu0.1`, None when the library isn't installed.
  Verified on this host: False, as expected for 0.2.1.
* **Deliberately changes no behaviour.** The workaround still skips dotted
  revisions either way; the probe only logs, at warning level, that it can
  now be removed. Making the skip conditional on the probe would be the
  tidier end state, but that is a change to what a check posts, which the
  conventions say gets reviewed rather than slipped in.
* Memoized: the probe is pure and the installed library can't change
  mid-run.

## 142. A Current-Queue View in stats.py

`stats.py --queue`, the last of #131's noted follow-ups. The audit trail is
a history -- it says what happened to an item on the pass that touched it --
so "what is the queue waiting on right now" previously meant reconstructing
state from months of rows. This reads `state.db` instead, the same rows the
facts-unchanged gate and the sweep consult: counts by status, the items
waiting on a contributor and those ready for a human, oldest first, each
with its stored detail line.

* **Opened read-only** (`file:...?mode=ro`), so a report can never touch the
  state the bot acts on, and it can be run while a pass is in flight.
* **Honest about the sweep.** The last section lists bounced bugs the bot
  hasn't touched for 30+ days, and says in the output that this is *not* the
  sweep's verdict: `sweep.py` measures Launchpad's `bug_task.date_incomplete`
  while this measures our own last write, and the two diverge whenever a
  human changes the status in between. I nearly shipped it labelled "past
  the sweep horizon", which would have implied a verdict it can't make.
  `STALE_BOUNCE_AGE` is imported from `sweep` rather than restated.
* MPs are excluded from that section because the sweep only ever acts on
  bugs (#66).
* Tolerates an unreadable or missing `last_checked` (prints `?d`) -- same
  posture as the rest of stats.py, which has to run against whatever the VM
  has.
* **First run, over 375 tracked items:** 241 READY_FOR_HUMAN (64%), 79 DONE,
  44 WAITING_ON_CONTRIBUTOR, 11 pending archive/queue. The oldest
  contributor bounces are 89 days old. That 64% is worth a look on its own:
  it is the bot's view of what human sponsors have yet to pick up.

## 143. A Starting Point for the Charm

seb128 intends to charm the bot next, in a sandbox with a juju controller so
the charm can actually be deployed and iterated on -- a different environment
from this one. That makes the handover the work: whatever lives only in a
conversation is lost when the session moves.

`doc/CHARM.md` captures what wasn't already written down:

* **What the workload is.** A batch job, not a daemon: no socket, nothing to
  scale, and a second concurrent pass would only duplicate Launchpad calls.
  `--all` runs the sweep itself, so one timer suffices.
* **The runtime, as facts rather than preferences:** system Python because
  `apt_pkg` is tied to it, the distro packages, `python3-ubuntu-lint` from
  the PPA (optional -- the check degrades to silence), and opencode with the
  tool-less agent, which is a security control (#99), not a nicety.
* **Every state and config path with its env override**, since those are
  what make a charm layout straightforward. Called out that losing
  `state.db` costs a full re-triage -- LLM spend, not wrong behaviour.
* **How it runs today: `--interactive`, with a human approving each write**,
  because the account cannot unsubscribe `~ubuntu-sponsors`. A charm that
  defaults to `--yes` would ship a configuration nobody has run; the write
  mode should be config defaulting to dry-run.
* **Six open questions** the charm forces, each one seb128's call rather
  than something to guess at: credentials, timer vs service, write mode,
  storage, the PPA, and whether `stats.py` becomes an action.

Deliberately not a design: no charm layout, no config schema, no opinion on
ops vs reactive. The point is that the next session starts on the plan
rather than on archaeology.

## 144. Move the Bot into usf/, Making Room for the Charm

Preparation for the charm, done before it starts so that session designs
rather than restructures. seb128 chose the layout and the name.

* **One repo, not two.** A separate charm repo is the common Canonical
  pattern, but seb128 called it an anti-pattern here: "it then requires
  logic in the charm to clone/pull etc the other repo... It makes sense when
  you charm an independent software but if the only purpose of your service
  is to be charmed to run our infra, no point." The bot isn't packaged as a
  deb or snap, so a separate repo would mean vendoring it from git anyway.
* **`usf/` at the top level, beside the eventual `src/`**, not under it.
  `canonical/ubuntu-autosync-operator` (the house example) keeps its
  workload inside `src/script/`, but that is three scripts; ours is a
  project with its own tests, docs and CI, and burying it would invert the
  relationship. The cost is one explicit `prime` entry when the charm is
  packed -- visible rather than magic.
* **The flat imports are load-bearing.** Every module does `import checks`,
  not `from usf import checks`. Moving the directory wholesale preserves
  that, so this was a move rather than a rewrite; the charm must keep the
  directory intact and set the service's `WorkingDirectory` to it.
* **Three config files knew the old paths:** `Makefile` (test and smoke
  targets), `pyproject.toml` (the per-file ruff ignore) and
  `usf/tests/test_checks_doc.py` (which walks up to `doc/`, now one level
  further). CI needed nothing -- it calls `make lint` / `make test`.
* **One ruff subtlety:** with the modules moved, isort stopped seeing them
  as first-party and wanted all 37 test files reorganized. Fixed with
  `src = ["usf"]` rather than 37 edits. `usf/tests` is deliberately NOT in
  that list: the helpers (`from fakes import ...`) have always sorted as
  their own block, and listing it would merge them into the first-party
  block everywhere for no benefit.
* The Workshop actions and every doc path were updated in the same commit;
  `doc/` stays at the repo root, shared with the charm.

## 145. Two Live Findings from a Pair of External Reviews

Two reviews had been sitting untracked in the tree. Most of what they found
is long since fixed (#99's tool-less agent, #100's budgets and input caps,
#140's timeouts, facts.py, stats.py), and their headline -- untrusted
content reaching a tool-capable agent -- is a closed hole. Two findings were
still live.

* **`_query_llm` took a `model` argument that never reached opencode.** The
  only trace of it in the command line was a comment saying where selection
  *would* go, while both call sites passed `model="high-complexity"`.
  Removing it isn't cosmetic: it read like a working cost knob, so the next
  person tuning LLM spend would have set it and changed nothing. Whichever
  model the operator has configured in opencode is what runs, and the
  comment now says so.
* **`attachment_text` applied `MAX_ATTACHMENT_BYTES` only after reading the
  whole attachment.** A 400MB upload with a patch-shaped name was therefore
  fetched in full just to be rejected -- slow enough to time out, which
  fails the item rather than skipping the attachment. The gzip path was
  already bounded on its decompressed output (#62); the plain path now reads
  `cap + 1`, which is all the existing size check needs.
* **The fake would have hidden it.** `FakeHostedFile.read()` took no size
  argument, so it ignored any bound and the new test would have passed
  against the old code too -- the recurring theme of a double drifting from
  the API it stands in for (#16, #20, #26). It now honours `size` and
  records the last one requested, and the test asserts how much was read
  rather than only the verdict. Confirmed failing against the unbounded
  version before being committed. The two `_query_llm` doubles in
  `test_triage_mp.py` were updated to the real signature for the same
  reason.

**Deliberately left alone:** the reviews' remaining items are either already
closed, or judgement calls this project has made on purpose -- `C901` on the
decision-tree checks (a documented backlog note, not a smell), the size of
`checks.py`, and the breadth of `except Exception` in the check paths, which
is the fail-safe contract rather than sloppiness.


## 146. The Charm

A machine charm in `src/`, deploying the bot from `usf/` in the same
repository (#144). seb128 answered `doc/CHARM.md`'s six questions before
anything was written; the answers are recorded there, the reasons here.

* **Packing.** charmcraft's uv plugin only takes `src/` and `lib/`, so a
  second `dump` part primes `usf/` (minus its tests), the way
  `ubuntu-merges-operator` ships `app/`. On the unit the directory is
  replaced wholesale on every upgrade -- built beside the live copy and
  swapped in -- so a module deleted from the repo can't linger and be
  imported. `.pyc` writing is disabled there (the tree is root-owned).
* **Two halves, two interpreters, prefixed make targets** (seb128's
  suggestion). The bot needs system `python3` for `apt_pkg`; the charm
  needs a venv for `ops`. A shared `make test` would be wrong for one of
  them, so it's `usf-*` and `charm-*`, with `make all` running both and
  still being the AGENTS.md gate. One ruff config and one pinned version for
  both (#108). The Workshop stays the bot's environment (`usf-check`).
* **Base 26.04**: `python3-ubuntu-lint` (Check 13) has no 24.04 build. The
  charm adds `ppa:enr0n/ubuntu-lint` itself, best effort -- without it the
  check is silent and the status says so. Hard-coded rather than a config
  option because it is temporary: it goes once the package is SRUed to
  26.04 (STATUS.md backlog).
* **Runs as `ubuntu`** (seb128: the VM is the bot's alone, a dedicated user
  is complication without a threat it answers). What does separate is the
  file layout: secrets in `/etc/frontdesk` (root-owned, group-readable by
  ubuntu -- the bot reads its tokens but nothing it runs can rewrite them),
  history in `/var/lib/frontdesk`, caches in `/var/cache/frontdesk`. A
  backup of the state carries no tokens. Every `SPONSORING_BOT_*` path is
  set by the charm; a unit test fails if the bot grows an override the
  charm doesn't set, so nothing new lands silently in ubuntu's home.
* **Credentials are Juju secrets** (house pattern), named for what the
  account does: `lp-triager-credentials` (the bot account, required) and
  `lp-sponsor-credentials` (the #78 helper, optional), plus
  `opencode-auth` and `mattermost-webhook`. `secret_changed` is observed,
  unlike the house charms, so a rotation takes effect without a config
  poke. opencode refreshes short-lived tokens inside `auth.json`, so that
  file is rewritten only when the *secret* changes (tracked by hash), not
  whenever it differs -- otherwise every update-status would roll back a
  refreshed token.
* **The tool-less agent (#99) is charm-owned** and rewritten on every
  reconcile, so a hand edit can't re-enable tools. That is why the model pin
  is a config option (`llm-model`): it can't survive as an edit. The LLM
  budgets stay hard-coded (seb128).
* **`mode` = `off` | `dry-run` | `yes`, default `off`.** A fresh deploy
  spends no LLM calls until someone decides it should, and `yes` -- which
  nobody has run yet, for want of an account able to unsubscribe the team
  -- is a deliberate act. `--interactive` needs a terminal, so it can't be
  a mode: `/usr/local/bin/frontdesk` runs the bot with the timer's exact
  environment for `juju ssh ... sudo -u ubuntu frontdesk --url X
  --interactive`, today's way of working.
* **One pass at a time**, by `flock` in that wrapper: a manual run while a
  pass holds the lock says so and stops; a timer pass that finds a manual
  run is skipped with exit 75, which the service counts as success.
* **Actions:** `run-now` (refused when `mode=off` or a pass is running),
  `triage url=` (always `--dry-run`, and `--force` since `--url` honours the
  facts-unchanged gate -- it shares `state.db`, which seb128 accepted:
  findings-free dry runs persist facts as a manual one does today), and
  `stats`. Actions run as root, so they drop to ubuntu: a root-run bot
  would leave a root-owned `state.db` the timer can no longer write.
* **State on the rootfs for now.** seb128 will handle backups; Juju storage
  vs. pushing to S3 is a backlog discussion, not a decision taken here.
* **CI and Charmhub.** CI gains a `charm` job (`make charm-check`). Its
  actions are pinned by commit, not tag (seb128: a tag can be deleted and
  recreated). `promote.yml` (house workflow, also pinned) promotes between
  Charmhub channels as `ubuntu-sponsoring-frontdesk`; it is
  `workflow_dispatch` only, so it does nothing until the charm is in the
  store and someone triggers it. No publish-on-push workflow yet.
* **AGENTS.md: deploy charm changes, but ask first.** The bugs below argue
  for always deploying; seb128 drew the line at an agent running a slow
  deployment against someone's controller unprompted -- a contributor may
  not have one, or want one. So the rule is to suggest the integration run
  and wait for a yes.

**Found by deploying it** (`testing` model, 26.04 LXD), each now covered by
a test:

* **The first pass never came.** The timer started with `OnActiveSec=5min`,
  and every update-status ran `systemctl enable --now` on the already
  enabled timer. That is not a no-op: `enable` reloads the daemon, and a
  reload re-arms `OnActiveSec` -- so the first pass was pushed back five
  minutes every five minutes. Checked on the unit with a scratch timer
  rather than from the man page: `OnBootSec` (fires at once when started
  after boot+5min, i.e. when the mode is switched on) and
  `OnUnitInactiveSec` both survive a reload, and a reload alone applies a
  new interval, so the timer is never restarted. A reconcile that changes
  nothing now changes nothing in systemd either.
* **`pass_running` was never true.** A oneshot service is `activating` for
  its whole run, never `active`, and `systemctl is-active` (what
  `charmlibs.systemd.service_running` asks) is false in that state. So the
  status never said "pass running" and `run-now` didn't refuse a second
  start (systemd merged it into the running job, but the action claimed to
  have started one). It now reads `ActiveState`.
* **The lock was in `/run/lock`**, sticky and world-writable, where
  `fs.protected_regular=2` stops *any* user, root included, from opening
  someone else's file there with `O_CREAT`. A lock file left by another
  user would have failed every pass. It now lives in `/var/lib/frontdesk`,
  with the state it protects.

**Not live-verified:** everything was exercised with a dummy Launchpad
token, so no pass has yet triaged a real item under the charm, and opencode
has not run there with a real login. That needs the real secrets and a
`dry-run` pass read by a human before `yes` is considered. The integration
suite (`make charm-integration`, jubilant, dummy secrets) checks the wiring:
statuses, files and permissions, the timer following `mode`, the lock, and
each action reaching Launchpad.

## 147. Check the Launchpad Token Before a Pass

* **Found deploying the charm (#146)** with a dummy token: the pass "logged
  in", fetched the queue, failed all 67 items on their own `401
  Unauthorized`, and exited 0. Under the charm that's an Active unit doing
  nothing useful, retrying every hour, visible only to someone reading the
  journal.
* **Why login succeeded** (traced in launchpadlib, then confirmed on the
  unit by logging every request): `login_with()` with a stored credentials
  file only builds the client, and building it fetches the public API
  description (`/devel/`, twice: WADL and JSON). Both came back 200 for the
  dummy token. Nothing on that path needs an identity, so "logged in" only
  ever meant "file read, API reachable". The first identity-bearing call,
  `people/+me`, is the first refusal.
* **Fix:** `main()` reads `lp.me.name` right after building the client,
  inside the existing authentication `try`, so a refused token logs one
  line and exits 1 before the queue is fetched. The log line is cut to the
  error's first line -- launchpadlib's `HTTPError` text goes on to dump
  every response header. The authenticated account is now logged at
  startup.
* **What it changes under the charm:** the service fails, the unit goes
  Blocked "last pass failed", and it clears by itself at the first pass
  after the secret is fixed. The per-item fail-safe is unchanged -- items
  were already retried, never acted on; what was wrong was that nothing
  said so. With `mode=off` a failed last pass is no longer reported, since
  no later pass would ever clear it.
* **Trade-off accepted:** a transient failure of that one call now fails
  the whole pass rather than one item. That pass could not have done
  anything anyway without a session, and the next one is the retry.
* **Deliberately not done** (seb128): checking that `lp.me.name` matches
  `SPONSORING_BOT_LP_USERNAME`. A valid token for the wrong account still
  starts a pass.
* Tests: `test_launchpad_identity.py` (both fail without the change);
  `FakePerson` gained the `name` real Persons have. Charm: the integration
  suite now expects the `triage` action to fail at the identity check and a
  timer pass to leave the unit Blocked. Live-verified with the dummy token
  only; a real token's success path is unit-tested, not yet seen live.

## 148. A Tool for the Launchpad Tokens

* **Request (seb128):** the charm's Launchpad secrets need a credentials
  file each, and the only recipe was a personal hack script. It is now
  `tools/lp-credentials.py <account>`, writing `<account>.credentials`.
* **The account is an argument because it is the thing that goes wrong.**
  The token belongs to whoever is logged in to the browser that approves
  it, not to whoever runs the script -- approve it in your own session and
  you get a token for yourself, which the bot would run as, treating its
  own comments as a human reviewer's. The script checks `lp.me.name`
  against the argument and deletes a mismatched token rather than leave it
  to be uploaded. Named after the account, the file also can't be mixed up
  with the other one.
* **It refuses to run over an existing file.** `login_with()` only asks for
  authorisation when the file is missing: the original script, re-run
  where its output already existed, would have printed "Success!" over the
  old token -- the sponsoring-reports one, in the directory it lived in.
* **Its own consumer name** (`ubuntu-sponsoring-frontdesk`), so Launchpad's
  authorised-applications page tells it apart from other services' tokens
  and it can be revoked alone. The bot doesn't care which name a token was
  made under.
* Tests stub `login_with` (no network): the kept, mismatched and
  pre-existing cases. Not yet run against real Launchpad -- the first real
  use is seb128 creating the charm's secrets.

## 149. Check 5: A Bug Citing Itself on Another Package Name

* **Found on the first real write under the charm** (seb128,
  `--interactive`, bug #2009138, oslo.messaging SRU to jammy). The debdiff
  for `python-oslo.messaging` cites `LP: #2009138` -- the bug it is
  attached to -- whose Ubuntu tasks are filed against `oslo.messaging`, a
  name that publishes nothing in jammy. Check 5 told the contributor to
  "double-check the bug number(s)", blocking, and the bug went Incomplete.
  The number was right; seb128 followed up on the bug by hand.
* **The check's premise doesn't hold for the host bug.** It exists to catch
  typo'd or copy-pasted numbers before they ship permanently in a released
  changelog (#26). A number that is the very bug the debdiff is attached to
  can't be one. What the mismatch does mean is real but different: the task
  is on another package name, so the upload won't close it -- or, rarely,
  the debdiff is for the wrong package.
* **So that case gets its own note, question/verify tier** (seb128 agreed
  the wording): it names the bug's Ubuntu task package(s) and the debdiff's
  package, says the upload won't auto-close the bug, and says what to do if
  the debdiff is the right one -- without assuming which side is wrong,
  since the bot can't tell. Not advisory: if it's the debdiff that's wrong,
  it matters. Non-Ubuntu tasks (upstream, cloud-archive) are left out of
  the naming. The check already held the host bug (`host_bug`, #63), so
  telling the cases apart costs no lookup.
* **Every other citation is unchanged**, including on MPs (no host bug
  there). One check returns one finding, so when a changelog cites both its
  own bug and another mismatched number, the blocking finding for the other
  number is what's posted; the note follows on the pass after it is fixed.
* **The doc test could hang.** `test_checks_doc` turns each quote into a
  regex with placeholders as `.*?`; the new quote is the first to *start*
  with one, and an unbounded leading wildcard made a non-matching quote
  quadratic over the whole source -- the test hung instead of failing.
  Leading/trailing placeholders are now dropped (they add nothing to a
  search) and the rest bounded to 300 characters, which also stops a
  placeholder spanning half a module. Checked: a deliberately broken quote
  now fails in a tenth of a second.
* Tests: the own-bug note's exact text, the no-Ubuntu-task phrasing, and
  the mixed case still blocking on the other number only -- all three fail
  against the previous code. Not yet seen live.

## 150. Link Attachments Aren't Failed Fetches

* **Found in the first full dry-run under the charm:** nova MP #509270 ended
  inconclusive, and would on every pass. Its linked bug #2156932 carries an
  attachment titled `https://review.opendev.org/c/openstack/nova/+/987815`,
  flagged as a patch, whose `data` returns 404. `attachment_text` maps any
  fetch error to `None` ("retry"), so Check 7's series scan could never
  finish: the MP was never reviewed, and each pass re-spent its LLM calls.
* **It's a real kind of attachment** (seb128, confirmed with the Launchpad
  team): an attachment is either a librarian file or an external URL, and
  Launchpad sets `url` only for the latter. Checked on both: `url` is the
  Gerrit link on #2156932's and `None` on an uploaded debdiff (#2160089).
* **Fix:** `attachment_text` returns `False` (not a usable diff -- a stable
  fact) for an attachment with `url` set, without fetching it. That covers
  every content reader at once: the review target, Check 7's series scan,
  the sweep. Keyed on `url` rather than on the 404, as suggested by
  seb128: a 404 on an uploaded file could be Launchpad having a bad moment
  and stays a retry, as the fail-safe rule wants.
* **A third kind is coming** (the Launchpad team, via seb128): the next
  Launchpad deployment adds UCT vulnerability-patches attachments,
  `vulnerability_patches` on `bug_attachment` -- per the qastaging API docs
  a list of `{name, value (patch URL), comment}` mappings, not a file.
  Their advice: a user upload is one with both `url` and
  `vulnerability_patches` unset. The check covers both now; until
  production has the attribute, `getattr` reads `None` and nothing
  changes. **Not testable live yet** -- re-check against a real one once
  deployed, in particular that its `data` isn't also a readable file we'd
  want, and that the empty value is `None` (an empty list is treated the
  same way).
* **Deliberately unchanged:** `check_nothing_to_sponsor` reads only the
  Patch flag, so a link flagged as a patch still counts as a contribution
  and the bug is left for a human rather than closed as "no patch" -- a
  linked review is something a sponsor may want to look at. A test pins it.
* **Also seen, not ours:** the 404 printed "Exception ignored ...
  'HostedFileBuffer' object has no attribute 'mode'" at the end of the
  pass. lazr.restfulclient 0.14.6's `HostedFileBuffer.__init__` makes the
  request before setting `mode`, so a failed `open()` leaves an object whose
  `close()` raises at finalization. Python 3.14 (26.04) reports it, 3.12
  doesn't. Reproducer handed to seb128; with this fix the bot no longer
  opens link attachments, so it no longer triggers it here.
* Tests: a link is unusable and never fetched (its fake fails if opened),
  alone it leaves no review target, a newer link doesn't hide an older real
  debdiff -- all three fail without the fix -- and the nothing-to-sponsor
  behaviour above. To verify live on MP #509270.

### 146 addendum: an action timeout that didn't stop anything

* The `triage` action's 30-minute limit was `subprocess.run(timeout=)`,
  which kills only the process it started -- `runuser`. `flock` and the bot
  under it kept running, holding the pass lock and the output pipe, so the
  action wouldn't return until the bot finished on its own, and a timer
  pass meanwhile was skipped. Noticed while reading why a triage "hung" for
  an hour; that one turned out to be the laptop running the LXD model
  suspending mid-run (both journals show the same gap), not this.
* The wrapper now starts in its own session, and a timeout kills the whole
  process group. Tested with a real process tree (a shell whose background
  child stands in for the bot), confirmed failing with the old call.
  Deployed; the timeout path itself not exercised live (it takes a
  30-minute item).

## 151. Check 16: New Patches Need a DEP-3 Header

* **Request (seb128):** golang-github-a-h-templ MP #512397 adds
  `debian/patches/0007-fix-armhf-atomic-alignment.patch` with no header at
  all -- it starts at `Index:` -- and the bot said nothing. Ubuntu's
  patches policy ("When (not) to rewrite a patch header to follow DEP 3")
  asks for a DEP-3 header when introducing a new patch. DEP-3 headers had
  been on the backlog since #47 ("patch review still out of scope").
* **Deliberately narrow, incomplete tier** (seb128's choices): fires only
  when a *new* file under `debian/patches/` (not `series`/`README`) has no
  `Description:` or `Subject:` before its own diff starts -- DEP-3's one
  mandatory field, with `Subject:` covering `git format-patch` headers. The
  wording suggests `Origin:`/`Author:`, `Bug-Ubuntu:` and `Forwarded:`
  without checking them. Left to humans: header quality, and modified
  existing patches -- the policy only wants those rewritten on a
  "substantive" change and has SRU exceptions, a judgement call. Merge MPs
  and merge bugs are skipped: their patches are carried, not written for
  this upload.
* **New files are found by their hunk, not their header line.** A new file
  is `--- /dev/null` in a git diff but an epoch-dated old path in a
  debdiff; both have the single hunk `@@ -0,0 +1,N @@`. The parser
  consumes exactly N lines after it, so a patch's own `--- a/...` lines
  (prefixed `+` in the outer diff) can't be taken for file boundaries.
* Wiring: MPs read the preview diff (merge classification only paid when
  it would fire), bugs the newest usable debdiff (`review_target`), placed
  after Check 15. Flow chart and CHECKS.md updated.
* Tests: the trigger shape, `Description:`/`Subject:` both accepted, a
  `Description:` inside the patch body not counting, several patches in
  one finding, modified patches and non-patch files ignored, merges
  skipped, an unreadable diff inconclusive, and the bug-side debdiff path.
  Dry-run verified on the trigger MP; not yet posted live.

## 152. One Finding Reads "Point", Not "Points"

* **Found by seb128** on the first live Check 16 comment (templ MP
  #512397): a single bullet under "spotted the following points:" and
  "Once the points above are addressed". The template in
  `render_findings_comment` only ever had the plural.
* The intro and closing line now agree with the total number of bullets,
  across all sections. The section headers ("if any of these are real",
  "none of these block") are left alone: they introduce a category and
  read fine over one item.
* **Accepted side effect:** dedup is exact-match, so an item that already
  carries a one-finding comment in the old wording, and is re-triaged with
  that same single finding, gets the corrected comment once more -- the
  same trade as the #57 footer. Only the templ MP is known to be in that
  position; seb128 will handle any such case by hand, and production
  starts from a clean state anyway.
* Tests: singular for one finding (MP and bug closing lines), plural when
  findings span sections.

## 153. Every Debdiff Says Where It Goes, Not Just the Newest

* **Found by seb128 on the first item of his `--interactive` queue pass**
  (openblas bug #2169719): "SRU-shaped text but nothing targets a stable
  series (devel is stonking); not treating it as an SRU" -- on a bug with
  a debdiff for resolute *and* one for stonking. So the SRU template review
  was skipped on an actual SRU.
* **Cause:** #125's devel-only guard read the upload suite from
  `attachments.review_target`, which is the *newest* usable debdiff only
  (#62's "newest-only for now"). SRUs commonly attach one debdiff per
  series, and the devel one is often posted last; the bug had no series
  task or MP to catch it otherwise.
* **Fix:** `_targets_only_devel` reads the suite of every patch attachment.
  An unreadable one means "don't conclude devel-only" (treat as an SRU, the
  pre-#125 behaviour) rather than deciding from a partial view. The extra
  fetches only happen for SRU-shaped text without an `sru` tag.
* **Not changed, noted:** the deterministic checks still review only the
  newest debdiff (#62), so on this bug Checks 5/6/8/... judged the stonking
  one, not resolute's. Reviewing each per-series debdiff is a bigger
  change, left for a decision.
* Tests: an older stable debdiff plus a newer devel one counts as an SRU
  (fails without the fix); an unreadable debdiff doesn't conclude
  devel-only. The test file's `_Bug` stub gained the `attachments` list
  every real bug has: `review_target` used to swallow its absence, hiding
  that the stub didn't match the API (the #145 theme again).

## 154. Every Series' Debdiff Is Reviewed, Grouped by Series

* **Found with #153** (openblas bug #2169719, resolute + stonking
  debdiffs): every bug-side check read one debdiff, the newest
  (`attachments.review_target`, #62's "newest-only for now"). On an SRU
  with one debdiff per series that is usually the devel one, so the
  stable series -- the SRU itself -- never had its version, bug reference,
  patches or SRU version convention checked.
* **Agreed with seb128:** review every series' newest debdiff, and group
  the comment *by series* -- his reasoning, which I had no argument
  against: each series then reads like its own ticket, and it's obvious at
  a glance which ones are blocked. Findings about the bug as a whole (SRU
  template, newer-series-first) come first, ungrouped; then one
  `=== series (file) ===` block per series, oldest first, "Nothing to fix."
  for a clean one. A `===` heading rather than blank lines (Launchpad may
  collapse those) or dashes (the footer starts with the `-- ` signature
  separator).
* **How:** `checks.bug_review_targets` picks the newest usable debdiff per
  target series (suite from its own changelog stanza, pocket stripped) and
  orders them by `supported_series_ordered`. With two or more series,
  `main` runs Checks 5-16 once per target with `attachments.focused(...)`
  making `review_target` answer with that debdiff -- so no check had to
  learn about series -- and tags each finding (`Finding.group`). With one
  series nothing changes, so the common case's comment is identical.
  With several, a plain patch is dropped (the debdiffs supersede it) and a
  debdiff whose suite can't be read (or is UNRELEASED) is its own block
  under its filename.
* **Closing per series:** Check 6's bug-side "already uploaded" used to
  comment and unsubscribe from inside the check; under
  `checks.defer_bug_close()` it only reports, and `main` decides: a series
  already uploaded (or waiting in the upload queue) gets a one-line note
  instead of a review, and only when every series is done does the bug
  close -- one comment naming each upload. All uploaded but some still
  queued -> PENDING_UPLOAD_QUEUE, as for a single debdiff.
* **Incomplete per series:** only the tasks of series with a blocker
  (#127's scoping, once per blocked series with its debdiff in focus); a
  blocker about the bug as a whole blocks every series still under review.
* **Cost:** the debdiff checks' archive/Launchpad lookups once per series;
  LLM calls unchanged. Reading every attachment also means one unfetchable
  old attachment makes the pass inconclusive, which Check 7 already did.
* **Wording new beyond the agreed layout** (shown to seb128 before
  committing): the per-series "Already uploaded as `pkg version` [and
  waiting in the upload queue], nothing left to do for this series.", and
  the all-uploaded close naming several uploads.
* Tests: target selection (ordering, superseded iterations, plain patch,
  filename fallback, fetch failure, focus), the exact grouped comment, and
  end to end through `main` with the checks stubbed to react to the
  focused debdiff -- both series reviewed and only the blocked one
  bounced, one uploaded series dropping out, all uploaded closing once, a
  bug-wide blocker bouncing every series, single-series unchanged. The
  four multi-series ones fail without the `main` change.

## 155. Check 17: Released Changelog Entries Aren't Edited

* **Request (seb128):** python-awscurl MP #511734 adds 0.44-0ubuntu2 and,
  in the same diff, rewords the 0.44-0ubuntu1 entry below it ("0.44" ->
  "0.44.") and adds a bullet to it. That entry was uploaded; its text is
  the record of that upload, and a sponsor has to undo the edit before
  uploading. Nothing caught it: Check 9 only asks whether a new entry
  exists, Check 5 only reads the new entry. Not formally documented that
  seb128 knows of, so the wording gives the reason rather than a link.
* **Blocking, and no whitespace exception** (seb128): editors normalizing
  spacing or line endings in old entries is a common bounce today.
* **Read from the diff, not a parsed changelog.** seb128 suggested
  python-debian's parser; it needs the whole file and a diff carries
  fragments. The diff's structure is enough: walking each changelog hunk
  in old-file order, a line belongs to the last header seen as context or
  removed; added lines before the first such header in the top hunk are
  the new entry; any other `+`/`-` line edits history. `classify_diff`
  already isolated the changelog section for MP diffs and debdiffs alike.
* **Skipped:** merges (their diffs legitimately rewrite changelog history,
  #26), diffs adding no new entry (Check 9; also an in-place edit of an
  UNRELEASED top entry), and edits to an UNRELEASED entry. An edit whose
  entry header isn't in its hunk (deep in history) still counts, unnamed,
  unless the old top entry itself is UNRELEASED.
* Per series on multi-series bugs, like every debdiff check since #154.
* Tests: the trigger hunk with its exact message, a new entry alone,
  a whitespace-only edit, two entries named, an unnamed deep edit,
  UNRELEASED, no new entry, merge MP/bug, unreadable diff, bug debdiff --
  all fail without the change. Dry-run verified on the trigger MP; live
  `--interactive` post confirmed on procps MP #510982 (2026-10-21) --
  the "unnamed deep edit" path for real, a trailing blank line trimmed
  after the 1996 entry, unrelated to the new stanza being added.

## 156. No Block for a Series With Nothing to Say

* **Found by seb128 in an interactive pass** (systemd bug #2170538, jammy +
  noble debdiffs): the only finding was bug-level (Check 7, newer series
  first), followed by two `=== series ===` blocks each reading "Nothing to
  fix." -- noise. Once only series with something to report get a block,
  a missing block already reads "fine".
* A series now gets a block only for findings or an "already uploaded"
  note (which carries information). With only bug-level findings the
  comment is the plain one, no headings. Supersedes #154's "Nothing to
  fix." line, a deliberate removal of posted wording.
* Tests: the trigger shape renders exactly like a single-series comment;
  the grouped and end-to-end tests now expect no block for clean series.

## 157. A Closed Series' Debdiff Isn't Reviewed

* **Found by seb128 in an interactive pass** (gnutls28 bug #2150202,
  debdiffs for jammy, noble, resolute, stonking and questing): the bot
  bounced the stonking debdiff as older than the archive -- but the
  stonking task was Fix Released (another upload had fixed it since), so
  that debdiff was simply obsolete. The questing one targeted a series
  that is EOL, with a Won't Fix task.
* **Fix:** `bug_review_targets` drops a series' debdiff when its bug task is
  closed (Fix Released/Committed, Won't Fix, Invalid, Opinion, Expired --
  the plain "(Ubuntu)" task standing for devel when there's no devel task)
  or the series is no longer supported. When anything is dropped the
  per-series path is kept even with one series left, so the dropped
  debdiff (often the newest) can't come back as the single review target;
  when everything is dropped, Checks 5-16 aren't run on the debdiffs, and a
  bug-level bounce falls back to every open task.
* No new wording: a dropped series simply isn't mentioned.
* Tests: Fix Released series dropped, plain task as devel, EOL series
  dropped, all dropped, and end to end the closed series' debdiff never
  reviewed.

## 158. The LLM Goes Through OpenRouter

* **seb128's call:** Canonical's service accounts use OpenRouter or Gemini;
  Copilot seats are for developers. So the bot's opencode login is an
  OpenRouter API key -- a credential made for a service, revocable on its
  own, with a spending cap, and with per-token billing so the `cost` in the
  audit trail and `stats` is close to what is actually paid (Copilot's
  premium-request multipliers made it a list-price estimate).
* **Only the OpenRouter entry goes in `opencode-auth`.** With the Copilot
  login still in `auth.json`, opencode contacted `api.githubcopilot.com` (and
  `models.opencode.ai`) on every run even though the selected model was an
  OpenRouter one -- seen in a DNS capture on the unit. With an
  OpenRouter-only file, the same triage looked up only `openrouter.ai` and
  Launchpad. Simpler setup, fewer firewall rules (seb128).
* `llm-model` pinned to an exact version
  (`openrouter/anthropic/claude-sonnet-5.5`, the model already in use), not
  the `~anthropic/claude-sonnet-latest` alias, so the model can't change
  silently.
* Live-verified on `testing` (2026-10-07): an SRU template review on
  openblas bug #2169719 returned a parsed verdict; the saved session
  reports `providerID: openrouter`. CHARM.md's secret block now builds the
  OpenRouter-only file, and its firewall table drops the Copilot hosts.

## 159. The Proxy Shows in the Unit File, and the Environment File Is Documented

* **Found by seb128 deploying to production** (behind an HTTP proxy):
  `frontdesk.service` had no proxy lines, where
  every other ubuntu-* charm's unit (ubuntu-sponsors included) ends with
  `Environment=HTTP_PROXY=...`. It looked like the charm had lost the
  proxy. It hadn't: the charm writes it into `/etc/frontdesk/environment`,
  which the `frontdesk` wrapper loads -- the timer, the actions and manual
  runs all go through it (#146's choice, so a manual run sees exactly the
  timer's environment). The file had the model's proxy, correctly.
* What made it confusing is real, though: nothing said where the
  environment comes from, and running `opencode` or `curl` directly on the
  unit sees no proxy, because a plain shell doesn't load the file.
* **So:** the service now also carries the proxy as `Environment=` lines
  (house style, same values, the file stays the source), its comment and
  the environment file's header say who loads the file and how to load it
  by hand, and CHARM.md documents the file -- what it holds, what sources
  it, what doesn't.
* `Environment=` quoting: systemd quotes the whole assignment
  (`Environment="KEY=value"`), not the value.
* Tests: the proxy lines appear (and nothing when the model has no proxy),
  and the comments point at the file. **Not deployed** (seb128): the local
  model has no proxy to show it; to be confirmed at the next charm refresh
  in production.

## 160. add-apt-repository Gets the Proxy

* **Found in production** (behind an HTTP proxy): the unit came up with
  "no ubuntu-lint (Check 13 silent)" and no PPA source in
  `/etc/apt/sources.list.d/`. seb128 reproduced it on the VM: a plain
  `sudo add-apt-repository -y ppa:enr0n/ubuntu-lint` hangs. The tool fetches
  the PPA's signing key from api.launchpad.net itself, and needs the usual
  `https_proxy` for that.
* **Cause:** a hook gets Juju's model proxy only as `JUJU_CHARM_*_PROXY`,
  which add-apt-repository ignores -- the same as a plain shell. apt and
  snapd were fine: Juju configures their proxies itself. `testing` has no
  proxy, so it never showed there.
* **Fix:** add-apt-repository runs with the hook's environment plus the
  proxy variables the charm already computes for the bot (#159). A failure
  now also logs the tool's own last lines, not just its exit status -- the
  debug-log said nothing useful here.
* Tests: the proxy reaches add-apt-repository, and a failure's own message
  is logged (both fail without the fix).
* **Verified in production:** seb128 ran the same command with the proxy
  from `/etc/frontdesk/environment` by hand -- it added the PPA at once --
  then removed the source again so the refresh would show the charm doing
  it alone. After uploading a clean revision and refreshing, the unit had
  the PPA source and `python3-ubuntu-lint` 0.2.3 installed by the charm.

## 161. A New Devel Series Before distro-info-data Knows It

* **Found in production** (tigervnc bug #2161717, the week tenacious
  opened): every SRU item ended inconclusive, nothing posted. ubuntu-lint
  asks distro-info for the devel series, and the unit's distro-info-data
  (0.72) didn't know tenacious yet -- the update was still in
  resolute-proposed. Check 13 read the resulting `DistroDataOutdated` as
  "couldn't determine", and an inconclusive check holds back the whole
  item (#31). It recurs every six months: a series opens before its
  distro-info-data SRU lands.
* The bot's own series list had the same gap, silently: it comes from
  `ubuntu-distro-info --supported` (#83), which ended at stonking. So
  Check 7 didn't ask about tenacious, a tenacious debdiff would have been
  dropped as unsupported (#157), and the plain "(Ubuntu)" task was read as
  stonking.
* **Fix (seb128's option B):**
  - `supported_series_ordered` appends Launchpad's current series as devel
    when distro-info doesn't list it, logging that the data is outdated.
    distro-info stays the source otherwise (#83: it has the real EOL dates).
  - Check 13 treats `DistroDataOutdated` like ubuntu-lint being absent:
    silent, not inconclusive, so the rest of the review still happens.
  - The unit status says "distro-info-data outdated (Check 13 silent)", so
    an operator sees why and updates the package.
* Tests: the devel series appended (and not duplicated, and a Launchpad
  failure keeps the distro-info list), outdated data silent while other
  ubuntu-lint failures stay inconclusive -- both behaviour tests fail
  without the fix -- and the status note. Live-verified: redeployed to
  production and re-triaged bug #2161717 (`juju run ... triage`,
  dry-run) -- no "distro-info-data outdated" note, item no longer
  inconclusive. Not yet exercised with `--interactive`/`--yes` against a
  real item (dry-run only, per the write-gate rule for Launchpad-posting
  checks).

## 162. #129's Dotted-Revision Skip Tested the Wrong Part

* **Found in production** (tigervnc bug #2161717, jammy debdiff): Check 13
  skipped with "previous version `1.12.0+dfsg-4ubuntu0.22.04.1` has a
  dotted Debian revision". It doesn't: `4ubuntu0.22.04.1` is an ordinary
  re-SRU revision, and its only dots are in the **Ubuntu** part
  (`ubuntu0.22.04.1`), not the Debian one (`4`). #129's skip tested the
  whole revision string for a dot, so Check 13 was silently skipped on
  most re-SRUs of a package that had already had one -- seen earlier on
  `testing` too (pipewire, `1ubuntu1.2`) without anyone noticing.
* **Fix:** split the revision at `ubuntu` first and test only the part
  before it -- the actual Debian/NMU revision #129 is about. A genuine
  dotted Debian revision (`4.1`, with or without an Ubuntu suffix after
  it) still skips, unchanged.
* **Effect:** more SRU-version-convention advisories from now on, on
  packages with a prior SRU -- that's the check doing its job again, not a
  new behaviour.
* Tests: the live trigger shape is no longer skipped (the real check runs),
  a genuine dotted Debian revision (with and without an Ubuntu suffix)
  still is -- all three fail against the pre-fix code. Live-verified: the
  trigger MP/bug shape with a fake ubuntu_lint (the real package isn't
  installed on this host); re-triaged live in production (bug #2161717,
  dry-run) -- jammy's debdiff no longer logs the dotted-Debian-revision
  skip, confirming Check 13 runs on it again.

## 163. Check 7: the Archive Can Already Show a Series Is Fixed

* **Found alongside #162, same run** (tigervnc bug #2161717): Check 7
  asked the LLM about stonking, with "no evidence of it being resolved" --
  but stonking had no task, no linked MP and no attachment at all; it
  simply **published the exact version** that tenacious's Fix Released
  task names. The archive already showed the fix had landed there; the
  bug's own metadata just never said so.
* **Fix:** `_series_covered_by_archive_version`, tried only once the
  existing mechanical evidence (`_series_evidence`) finds nothing, since
  unlike it this costs an archive lookup per candidate series. For each of
  the bug's Fix Released/Committed series tasks (the plain `(Ubuntu)` task
  standing for devel), it fetches that series' published version; if the
  series being checked publishes the same version or newer
  (`archive_lookup.is_at_least`), it counts as fixed too.
* **Fails open, not inconclusive.** This is an optimization over a
  mechanical check that already existed, not a new source of truth: a
  lookup failure here just means the shortcut doesn't apply, and the
  series falls through to the LLM question exactly as before -- it must
  never make an otherwise-complete pass inconclusive.
* Tests: the live trigger shape resolved without an LLM call, an older
  archive version still reaching the LLM, and a lookup failure falling
  through rather than going inconclusive -- the first fails against the
  pre-fix code. Live-verified: re-triaged bug #2161717 in production
  (dry-run) -- `check_sru_newer_series` now logs `unhandled=[]` for
  jammy's `newer=['noble', 'resolute', 'stonking', 'tenacious']`, where
  stonking previously had no task/MP/attachment and was flagged
  unhandled.

## 164. An Identical Finding Across Series Is Shortened, Not Repeated

* **Found reviewing #154/#156's output live** (tigervnc bug #2161717): a
  check that doesn't look at series-specific content, like Check 12
  (XSBC-Original-Maintainer), fires the same way on every series' debdiff,
  so its exact message was repeated verbatim in each `=== series ===`
  block. Discussed with seb128 as two options -- merge into one
  bug-level bullet naming every series it applies to, or keep each
  series' block but shorten repeats to a reference. Picked the second:
  merging would make an affected series' block disappear entirely under
  #156 whenever this was its only finding, reading as "nothing to report
  here" when there is something, just filed under the bug-wide section.
* **Fix:** a finding identical to one already shown under an earlier
  series (same tier, kind and message -- Finding carries no check name,
  and an identical message from two different checks doesn't happen in
  practice) is replaced with "Same as {series}." -- the series name
  alone, not the "(attachment)" part of its label. A third series
  sharing the same finding still points at the first, not the second, so
  the reference is never a few links deep.
* **Deliberately mechanical, no invented summary.** The wording proposed
  in discussion ("Same as noble: missing `XSBC-Original-Maintainer`")
  was illustrative prose, not something to generate from an arbitrary
  message -- summarizing would mean guessing, which the project avoids.
  Shown to seb128 before writing any code.
* Tests: a later series' identical finding shortened, a third series
  pointing at the first, different messages not merged, and a
  series-less (filename-only) label used whole as the reference -- the
  first three fail without the fix.

## 165. A Closed Kernel Task Doesn't Put a Bug Out of Scope

* **Found before a production pass** (libnl3 bug #2169812, an FTBFS):
  seb128 first suspected a `linux-libc-dev` UAPI header regression, opened
  a `linux (Ubuntu)` task, then found the real cause in libnl3 itself and
  marked that task Invalid -- the record of a ruled-out guess, not a live
  ask of the kernel team. `is_kernel_item` (#136) read every bug task's
  package name regardless of status, so that one Invalid task alone put
  the whole bug out of the bot's scope, including its own still-open
  `libnl3` task.
* **Fix:** a task in `_CLOSED_TASK_STATUSES` doesn't count. A kernel task
  that's still open (New, Confirmed, Triaged, ...) still claims the bug,
  unchanged -- #136's "stay out of the kernel team's way" is unaffected
  when the kernel is genuinely still in play.
* Tests: the libnl3 shape (Invalid `linux` task, open `libnl3` task) no
  longer kernel, a still-open kernel task alongside another package still
  is -- the first fails without the fix. Not yet live-verified (found by
  manual review while preparing the production `--interactive` pass, not
  from a triage run).

## 166. The Tool-less Agent Is Pinned on Every Call and Verified First

* **Prompted by** the LLM-hardening review (seb128, 2026-11-08, comparing
  frontdesk with startriage's AI pipeline). #99 relied on opencode finding
  `sponsoring-reviewer` in the home config, and caught the case where it
  didn't only afterwards, by matching opencode's exact stderr warning. New
  finding there: on opencode 1.19.5 the default `build` agent -- what
  opencode silently falls back to -- has `"*": allow`. Not passing
  `--dangerously-skip-permissions` was meant as #99's backstop, but on the
  fallback path it does nothing. So one changed warning string would let a
  full-permission agent read contributor-written prompts, and this gap
  matters more once the bot runs unattended (`mode=yes`).
* **Pinned, not just looked up.** The agent's definition now lives in
  `usf/opencode_agent.py` (standard library only), and every call passes it
  in `OPENCODE_CONFIG_CONTENT`. Checked on 1.19.5:
  - opencode **merges** both `OPENCODE_CONFIG` and `OPENCODE_CONFIG_CONTENT`
    with the home config. A home-only agent still shows up, and keys we
    don't set (e.g. the model) still apply.
  - A **project** `opencode.json` in the working directory overrode
    `OPENCODE_CONFIG`: its `bash: allow` won. It did not override
    `OPENCODE_CONFIG_CONTENT`, the highest-precedence source, where our
    `bash: deny` held. Hence the inline variable.
  - The model stays out of the pinned config, so it still merges in from
    the home config: the charm's `llm-model`, or a developer's own.
  The charm loads the same module by path to write the unit's
  `opencode.jsonc` (definition plus model), and a unit test asserts the
  two are identical.
* **Verified before the first call.** Once per run, on the first LLM call,
  the bot reads `opencode agent list` under the same environment. Observed
  1.19.5 format: a `name (mode)` line at column 0, then the agent's
  effective rules as an indented JSON array. The format isn't documented,
  so it is parsed defensively and anything unreadable fails closed. The
  safety test comes from opencode's source:
  - Rules are evaluated last-match-wins.
  - A tool is dropped only when the last rule matching its name is a
    `*`-pattern deny.
  - The effective list always starts with the defaults, `* * allow`
    included, so "no allow anywhere" can't be the test.
  The agent counts as tool-less when there is a catch-all `* * deny` and
  every rule after it is a deny. The one exception is
  `external_directory`: opencode appends it for its own tool-output
  directory, and it is a path guard consulted by tools, not a tool itself.
  This is stricter than opencode's own logic, so unknown future tool names
  are covered. `ask` counts as unsafe, since an asked-for tool is still
  offered to the model.
* **Failure mode.** A missing agent, an unsafe one, an unreadable
  listing, or opencode failing to run all have the same result:
  - every LLM call for the rest of the run returns the existing
    `FAIL: LLM agent misconfigured.`;
  - each check takes its current fail-safe path, so verdicts defer to a
    human and MP review stays silent;
  - nothing is spent, and the per-run budget isn't counted;
  - the operator is notified once, reusing #100's run-budget pattern.
  The next run checks again. The stderr fallback check and the `tool_use`
  discard stay as backups.
* Tests: listing present and tool-less / missing / allow or ask rule after
  the catch-all / no catch-all; allows before the catch-all overridden;
  unreadable or failing listing and missing opencode fail closed; every
  call carries the pinned config; a refused agent fails every call of the
  run without invoking opencode or spending budget, checked and notified
  once. The three wiring tests fail without the change. Checked by hand
  against the real opencode 1.19.5 binary: agent undefined, pinned,
  pinned over a hostile project config, and defined without tool
  restrictions all gave the expected verdicts. Not yet deployed, and
  `make charm-integration` wasn't run locally (seb128: left to CI, then
  a staging deploy): the charm now loads `usf/opencode_agent.py` from
  the packed charm, which the unit tests only exercise against the repo.

## 167. The Agent Pre-flight Reads `opencode debug agent`

* **Found while starting the LLM-hardening handover's item 2**, before
  #166 was deployed. Item 2 wants each LLM call's audit record to name
  the model. opencode's reply stream doesn't carry it (checked on 1.19.5:
  `step_start`, `text` and `step_finish` events, no model field), and the
  bot never chose the model -- it merges in from the home config.
  `opencode debug agent <name>` reports it, along with more of the agent
  than `opencode agent list` showed:
  - it prints JSON, not a text listing that had to be cut into blocks;
  - it exits non-zero, saying "Agent <name> not found", when the agent
    isn't defined;
  - besides the effective permission rules, it includes the *resolved
    tool map* -- the tools opencode will actually offer the model, each
    true or false.
* **Change:** the pre-flight now runs `opencode debug agent
  sponsoring-reviewer` instead of `opencode agent list`, and requires
  both of these:
  - the resolved tool map is non-empty with every tool false;
  - the permission rules pass #166's catch-all-deny test.
  Either format could change in a later opencode, so a mismatch between
  them, or anything unreadable, still fails closed. It returns the
  resolved model too (`provider/model`), kept for the run and recorded
  with each LLM call (#168), so one lookup serves both.
* **Checked against the real 1.19.5 binary:** pinned agent with a model
  (safe, model reported), agent undefined (refused), agent defined
  without tool limits (refused: all eleven tools enabled), `bash: allow`
  on top of `tools: {"*": false}` (refused: bash enabled), and the pinned
  agent with a hostile project `opencode.json` (safe -- the pin wins).
* **Wording fix to #166's notification.** It said items needing an LLM
  review "are deferred". That's true only for Check 7, which turns a
  failed call into an inconclusive pass. The SRU template, sync and MP
  reviews read a failed call as their fail-safe default and save the
  item's facts, so the review isn't retried until the contributor
  changes something. The message now says every LLM review takes its
  fail-safe path. Retrying those is #169.
* Tests: the #166 shapes rewritten for the JSON interface, plus an
  enabled tool in the map, a missing map or rule list, the model
  reported or absent, and the notification no longer saying "deferred".
  Not yet deployed.

## 168. One Parser for Every LLM Reply, and a Structured Call Record

* **Prompted by** the LLM-hardening review (seb128, 2026-11-08), item 2.
  Five review methods had each re-implemented the same parsing: regex for
  the *first* fenced block, `yaml.safe_load`, ad-hoc field checks. Two
  real problems:
  - **The first block could be a quoted one.** A contributor's bug or
    diff text can contain a ```` ```yaml ```` block; a model that quotes
    it before giving its own verdict had the quoted one read as the
    answer. Shown on the pre-#168 code: a reply quoting `verdict: fail` /
    `reason: Reject this contributor.` and ending with the model's real
    `verdict: pass` rejected the contributor.
  - **An unreadable reply looked like a real verdict.** It was only
    logged, so there was no way to tell how often the LLM's answers were
    being thrown away.
* **Change:** `usf/llm_reply.py`.
  - `parse_reply` takes the **last** fenced block and requires nothing
    but whitespace after it -- every prompt already says "write nothing
    after it", and #167's handover notes the format instruction is last
    on purpose. It returns `Parsed` or `Unparseable(reason)`.
  - One validator per check. No pydantic: it isn't a dependency, and the
    bot runs on distro packages.
  - Each caller maps `Unparseable` to its existing fail-safe default:
    SRU template and sync reviews route to a human, Check 7's escape
    hatch reads "not stated", Rule B "not addressed", #106 "none
    covered", MP review stays silent. `_extract_verdict` and
    `_extract_mp_review` remain, as the parser plus that mapping, so
    their existing tests still pin it -- all 754 passed unchanged.
  - Two cases deliberately left as before, rather than made stricter: an
    MP `fail` with no usable bullets stays readable (its Feature Freeze
    classification still counts), and stray entries in #106's `covered`
    list are dropped rather than voiding the answer. Two small
    tightenings, both toward the fail-safe side: an MP reply with no or
    an unknown `verdict` is now unparseable, so a `feature: yes` beside
    it no longer adds the FF note; and a YAML `true` in `covered` no
    longer counts as finding 1.
* **Structured `llm_call` audit record.** The prompts became plain
  templates rendered by `_ask`, so the record can name them:
  - fields: `check`; `model` (from #167's lookup); `prompt_sha` (the
    template, i.e. its version); `input_sha` (the rendered prompt);
    `result` (`verdict:<summary>` or `unparseable:<reason>`);
    `tokens`/`input`/`output`/`reasoning`/`cache_read`/`cache_write`/
    `cost`;
  - written once the reply is parsed, for every reply that came back --
    previously only when usage was present. A call that failed outright
    writes no record, as before;
  - the MP prompt's optional pieces (FF instruction, truncation note) are
    values, not template, so they don't change its `prompt_sha`.
* **Unparseable is visibility only** (seb128's choice over the handover's
  "add it to the item's `inconclusive` list"). In `main.py` that list
  stops facts being saved, so the item would be retried. Two problems
  with that: an item that posted this run could stack a second comment
  next run, and it would muddle #138's meaning of inconclusive ("posted
  nothing, saved nothing"). So the triage row's `llm` usage gains an
  `unparseable` list of checks, and the item is otherwise unaffected.
  Whether to retry or re-ask (handover 2C) waits for the numbers.
* **`stats.py`** gains "LLM calls per check": calls, unparseable count
  and rate, tokens, cache read/write and cost per review method, plus
  unparseable reasons. Rows from before #168 are counted under "(before
  #168)".
* Deferred items (re-ask 2C, raw prompt/reply storage 5B, replay 5C,
  token access level 3) are in STATUS.md's backlog.
* Tests: the last block winning over a quoted one -- the pre-#168 code
  rejected that contributor -- and the reverse; trailing text
  unparseable; each unparseable shape named; each caller's fail-safe
  mapping for both unparseable and failed calls; the structured record
  (same `prompt_sha` across inputs, different `input_sha`); per-item
  unparseable list; stats aggregation and `--json`. Not yet deployed.

## 169. A Failed LLM Call Is Retried, Not Saved as Reviewed

* **Found while working out #168's fail-safe mappings**, and behind the
  wording #167 corrected in #166's notification. When an LLM *call* failed
  (an outage, a timeout, the run budget, #166's refused agent), only
  Check 7 turned that into an inconclusive pass. The SRU template and
  sync reviews read it as "pass, ready for a human"; the MP review as
  silence. Both were saved like real results, so the facts gate skipped
  the item until its contributor changed something, and the review never
  happened. Under `mode=yes`, one OpenRouter outage mid-pass would
  silently cost every SRU item in that pass its template review. seb128
  chose this as its own change after #168.
* **Change:** `_ask` lists each review whose call failed in a way worth
  retrying, per item. Right after the LLM phase, before anything is
  posted, `main.py` checks that list. If any review failed:
  - the item is marked inconclusive as `llm-failed:<review>`;
  - nothing is posted, and facts aren't saved;
  - it's retried next run, as Check 7's `None` already was.
  Because this happens before posting, the retried pass posts the whole
  aggregate once rather than stacking a second comment.
* **Two failures are deliberately *not* retried**, and keep each check's
  fail-safe default as before:
  - *The per-item call budget.* It trips the same way on the same item
    every run, so a retry would spend the budget again on every pass,
    forever.
  - *opencode not installed.* That's the documented checks-only mode,
    warned about at startup and used by developers without opencode.
    Retrying there would stop deterministic findings ever posting on any
    item that reaches the LLM.
  Every other failure, including ones the code doesn't know, is retried --
  the safe side.
* **Not touched:** #106's findings-covered call runs after the decision
  to post, and its contract on failure is "post every finding unchanged"
  -- a possibly redundant post, not a lost review. Rule B's sweep already
  treated a failed call as inconclusive. And an *unparseable* reply isn't
  a failed call: that's #168's visibility-only path.
* #100's run-budget notification ("the remaining items this pass are
  deferred") and #166's are now true. The latter says items are left
  untouched and retried next run.
* Tests: a failed MP review posts nothing, saves no facts and records
  `llm-failed:mp_review` -- it fails without the `main.py` gate -- while
  a completed one still posts and saves; transient and unknown failures
  are listed; the per-item budget, a missing opencode and an unparseable
  reply are not; the list resets per item and names each review once.
  Flow chart and CHECKS.md updated. Not yet deployed.

## 170. Every Green Commit on `main` Goes to `latest/edge`

* **Noticed by seb128** comparing with his other charms: langpacks,
  packages, transition-tracker, manpages and desktop-versions all publish
  to `latest/edge` from CI. This one had only `ci.yml` (lint and unit
  tests) and `promote.yml`. Uploads were by hand, so `edge` lagged `main`
  -- it still had #158-era code while #161-#169 were committed. Checking
  this also showed that CI **doesn't run `make charm-integration`**: #166
  had assumed it would, so the staging deploy is the only real-model check
  #166/#167 get.
* **Change:** `.github/workflows/publish.yml`, a separate workflow as in
  the house charms, with their steps: pack,
  `canonical/charming-actions/channel`, then
  `canonical/charming-actions/upload-charm` with `built-charm-path`, both
  pinned to the same commit the house charms use. The action is the
  standard (seb128), and besides uploading it creates a `rev<N>` tag and
  GitHub release on the commit, mapping each Charmhub revision to its
  source. The `channel` action maps a push to the default branch to
  `latest/edge` (read in its source).
* **One difference from most house workflows: it's gated on the tests.**
  - langpacks, packages and transition-tracker publish every push to
    `main`, red or not. Here that matters more, because production tracks
    `latest/edge`.
  - Following manpages' `release.yaml`, `publish.yml` first runs `ci.yml`
    as a reusable workflow (which gains a `workflow_call:` trigger) and
    publishes only if it passes. The cost: on a push to `main` the tests
    run twice, once for CI and once here, about a minute.
  - Two other shapes were tried and dropped. A separate workflow triggered
    by `workflow_run` after CI: under that trigger `GITHUB_SHA` is
    wherever `main` points by then, and the action tags `GITHUB_SHA` (read
    in its source), so a push during CI would tag the wrong commit. A job
    inside `ci.yml`: correct, but unlike the house layout, where
    publishing is its own file.
  - Triggered by the push itself, `GITHUB_SHA` here is the commit that was
    tested and packed. The same gate would suit the other charms,
    optionally.
* Uploads queue rather than cancel each other (a cancelled upload can
  leave a revision uploaded but not released). The job needs `contents:
  write` for the tag and release; the rest of the workflow, the test run
  included, is read-only.
* Verified on its first run: the push of #170 itself packed, uploaded and
  released revision 4 to `latest/edge` (Charmhub review approved
  automatically). The action still declares Node 20, so it warns like the
  old checkout/setup-uv pins until an upstream release moves to Node 24.

## 171. A Template Reason Starting With "[" Is No Longer Lost

* **Found live in seb128's first production `--interactive` pass**
  (git-diff-html bug #2173887), visible only because #168 now logs
  unreadable replies. The SRU-template review answered
  `verdict: fail` with `reason: [Test Plan] and [Where problems could
  occur] are missing, ...`. In YAML, a value starting with `[` is a flow
  sequence, and this one never closes, so the block didn't parse and the
  review fell back to "pass". The prompt invites exactly this, since it
  asks the model to name the missing sections in brackets. It has been
  that way since #9: whenever the model led with a section name, a real
  template bounce was silently dropped. The audit trail can't say how
  often it happened before -- replies were never recorded -- but
  `stats.py` now can (see below).
* **Two parts:**
  - *The prompts* -- SRU template, sync delta, sync version -- now ask for
    the reason on a single line inside double quotes, as the MP review
    already does for its bullets.
  - *A narrow fallback* for when the block still isn't valid YAML:
    `llm_reply.verdict_lines` reads the block as exactly two plain lines,
    `verdict: pass|fail` (optionally followed by a comment) and
    `reason: <the rest of that line>`, removing one pair of enclosing
    quotes. Anything else -- another key, an indented continuation, a
    second verdict, no verdict -- is still unparseable, reported with the
    original YAML error. Nothing is inferred: it accepts only replies
    whose meaning is unambiguous when read as plain text. Only the
    verdict reviews use it (the `verdict` validator names it); the other
    reviews' answers are lists or booleans, where YAML is the only
    reading.
* A reply read this way records `verdict:<value>+lines` in its
  `llm_call` record, so `stats.py`'s per-check table shows whether the
  quoting instruction is being followed.
* On this particular item the bounce would have been wrong anyway: it's
  a backport, not an SRU (#172). The bug matters for real SRUs.
* Tests: the exact live reply now rejects with its full reason, through
  `review_sru_template`, and is recorded as `+lines`; the sync reviews
  get the fallback too; what the fallback reads and what it refuses;
  other reviews have no fallback; the three prompts ask for a quoted
  single-line reason. The live-reply and prompt tests fail without the
  change. Not yet deployed.

## 172. Uploads to a `-backports` Pocket Are Skipped, For Now

* **Found live in seb128's first production `--interactive` pass**
  (git-diff-html bug #2173887, declined at `[y/N]`): no-change backports
  of a tenacious-only package to noble, resolute and stonking, suites
  `<series>-backports`, versions `1.2.1-1~24.04.1` and so on. Everything
  per-series assumed a regular upload:
  - the pocket is stripped to name the series, so each debdiff read as a
    plain noble/resolute/stonking upload;
  - Check 15 bounced all three as no-change rebuilds that should be
    `1.2.1-1build1`;
  - the `[Impact]` section made it an SRU, so it also got Check 7's
    newer-series question and the SRU-template review.
  The backports process
  (https://ubuntu.com/project/docs/how-ubuntu-is-made/processes/backports/)
  has its own rules, and the doc doesn't say enough to check them.
* **Change (seb128's call): stay out, for now.** `checks.is_backports_upload`
  is true when the new changelog entry targets a `-backports` suite:
  - bugs: the newest debdiff per series, picked the way
    `bug_review_targets` picks them, so an iteration the contributor has
    since replaced doesn't count. One backport among them is enough;
    mixed bugs go to a human;
  - MPs: the preview diff's new entry.
  `main.py` checks this right after the facts gate and before Check 1:
  nothing posted, nothing persisted, audit outcome `skipped-backports`.
  - *After the facts gate*, so items that haven't changed never pay for
    the attachment reads.
  - *Before Check 1*, so no closing logic -- "already uploaded" and the
    like, also written for the regular pockets -- runs on a backport
    either.
  - *Nothing persisted*, like the kernel skip, so a backport later
    re-targeted as a regular upload still gets reviewed.
  - *An unreadable attachment or diff doesn't count:* the checks that
    follow read the same content and go inconclusive on their own.
* Detecting by the suite, not the `[BPO]` title convention or the
  `~YY.MM.N` version: the suite is what the upload actually targets.
* Backlog in STATUS.md: real backports support once the process is
  documented, including whether `~ubuntu-sponsors` is the right team for
  them. Also noted there: Check 15's message explains an `ubuntuN`
  revision even for a version with none.
* Tests: the live shape (three backports debdiffs) detected; release,
  proposed, updates and devel suites not; one backport among regular
  debdiffs detected; a replaced backports iteration not; an unreadable
  attachment not; an MP's new entry read both ways; and end to end, the
  item skipped with no comment, no saved state, no LLM call and
  `skipped-backports` recorded -- which fails without the `main.py`
  gate. Flow chart and CHECKS.md updated. Not yet deployed.

## 173. A Consistent Per-Release Version Across a Multi-Release SRU Is Fine

* **Found live in seb128's first production `--interactive` pass**
  (lua-bitop bug #2173901, a security update, declined at `[y/N]`):
  debdiffs for jammy (`1.0.2-5ubuntu0.22.04.1`) and noble
  (`1.0.2-7ubuntu0.24.04.1`). Check 13 flagged noble: ubuntu-lint
  expected `1.0.2-7ubuntu0.1`.
* **The bot followed the document:**
  - The version-strings page requires the per-release `YY.MM` only when
    "the same fix is applied to a package that has the same version in
    several releases" -- its multi-release table row is that case, not
    "an SRU covering several releases".
  - madison: `1.0.2-5` is in bionic, focal and jammy, so jammy needs the
    per-release form (and Check 13 was rightly silent there); `1.0.2-7`
    is only in noble, so `ubuntu0.1` is what the rule gives there.
* **But the advisory is noise there (seb128).** One scheme across a
  multi-release update is a consistent, harmless choice: the noble
  version still sorts ahead and can't collide, which the advisory itself
  says is what actually matters. It may also be the security team's
  habit for multi-release updates -- not confirmed, and not why this
  changed.
* **Change:** on a bug, before Check 13 posts its finding for a debdiff
  using the per-release form for its own series, it looks at the bug's
  other series (as `bug_review_targets` picks them). It stays silent only
  if both hold:
  - every one of them also uses the per-release form;
  - for at least one of them, ubuntu-lint itself *expects* that form,
    i.e. its base version really is in several releases.
  The second part reuses ubuntu-lint's verdict on the other series rather
  than re-deriving the rule. That's more than convenience: jammy's case
  depends on bionic and focal, which the bot's own supported-series list
  doesn't include and madison does. `_sru_version_convention_verdict`'s
  core now tells "ubuntu-lint ran and accepted it" apart from "not
  applicable / skipped". Only an explicit acceptance counts, so a skip --
  ubuntu-lint absent, the dotted-revision workaround -- never vouches for
  anything. A failed lookup for another series makes the item
  inconclusive (retried), not "accepted".
* Unchanged: single-series bugs and MPs, mixed schemes, and a
  per-release form needed nowhere are flagged as before.
* Tests (fake ubuntu-lint applying the documented rule): the live shape
  not flagged, jammy still accepted; the per-release form needed nowhere,
  an inconsistent scheme, and a single-series bug still flagged; a failed
  lookup for the other series inconclusive. The live-shape and
  inconclusive tests fail without the change. CHECKS.md updated. Not yet
  deployed.

## 174. The `[y/N]` Prompt Ignores Type-ahead and Re-asks on a Bad Answer

* **Found live in seb128's first production `--interactive` pass**
  (hwloc bug #2171267). A `y` typed while the bot was still working sat
  in the terminal's buffer and joined the next answer: the prompt read
  `yy`, which `_decide` counted as a decline. The comment and the first
  task's Incomplete went through; the second task's didn't. Nothing was
  saved, so the item is re-triaged next run: the identical comment is
  deduplicated, and only the missing write is asked again.
* The worse variant of the same thing: a buffered `y` *and Enter* is a
  valid answer, and would approve the next write before it was even on
  screen.
* **Change (seb128):**
  - Before each `[y/N]` prompt, keystrokes already buffered on the
    terminal are discarded (`termios.tcflush`, best effort -- a
    non-terminal stdin is left alone). Only an answer typed after the
    prompt appeared counts.
  - An answer that's neither yes (`y`, `yes`) nor no (`n`, `no`, or Enter
    alone) is asked again instead of being read as no. Case doesn't
    matter.
  - Enter alone stays "no", the `[y/N]` default (seb128).
* Tests: `yy` then `y` re-asks and writes; Enter alone declines without
  re-asking; `Y`/`Yes`/`N` in any case; the flush runs before every
  prompt; a non-terminal stdin doesn't break it. They fail without the
  change. Not yet deployed.

## 175. Check 14 Reads the Other Series' Debdiffs on the Same Bug

* **Found live in seb128's first production `--interactive` pass**
  (tp-smapi bug #2173763, declined at `[y/N]`): debdiffs for resolute
  and stonking (`0.45-1ubuntu2` each) and tenacious (`0.45-1.1ubuntu1`),
  with all three series publishing `0.45-1ubuntu1`. Two problems:
  - **A false bounce.** Check 14 said the fix hadn't landed in the newer
    series ("tenacious is still at `0.45-1ubuntu1`"), but tenacious's own
    debdiff was on the same bug, and `0.45-1.1ubuntu1` sorts above
    `0.45-1ubuntu2` (checked with apt_pkg). A linked MP in flight already
    counted (#124); a debdiff didn't, while Check 7 already counted it
    (`unhandled=[]`). The contributor did what SRU policy asks; uploading
    devel first is the sponsor's part.
  - **A missed collision.** resolute and stonking proposed the *same*
    version. A version can be uploaded only once across all series, so
    one of them could never be uploaded. Check 14's "can't be used" part
    only knew versions already published elsewhere. Check 13's advisories
    hinted at it (expected `...ubuntu1.26.04.1`/`...26.10.1`) but call
    themselves "not necessarily wrong" -- here it was.
* **Change (wording reviewed by seb128 before building):**
  - *Not landed:* a newer series is covered when the same bug carries its
    debdiff (the newest per series, as `bug_review_targets` picks them)
    with a version at or above the proposed one. A lower version there
    would still break the upgrade path, so it doesn't count. An equal one
    is the duplicate below, reported once rather than also as "not
    landed".
  - *Can't be used:* a new bullet when the bug proposes the identical
    version for another series: "`{version}` is also proposed for
    `{other}` on this bug -- a version can only be uploaded once across
    all series, so each series' upload needs its own". It goes under the
    existing heading and closing line, so it's blocking like the rest of
    that part, and it appears in each affected series' block, naming the
    other.
  - An unreadable debdiff among them makes the item inconclusive
    (retried), not a guess.
* Also on this item: the SRU-template review answered `fail` ("Compile
  test" isn't a test plan), but production was on revision 4, without
  #171, so the reply was unreadable and became "pass". After the refresh
  that bounce is read.
* Tests (live shape): the duplicate reported exactly, with no "not
  landed" alongside, in both series' blocks; newer debdiffs sorting above
  cover their series; a devel debdiff sorting below still leaves it "not
  landed"; without a devel debdiff, unchanged; an unreadable other debdiff
  is inconclusive. The behaviour tests fail without the change.
  CHECKS.md updated. Not yet deployed.

## 176. A Debdiff Without Path Prefixes Is Still a Debdiff

* **Found live in seb128's first production `--interactive` pass, after
  the write was approved** (nvidia-graphics-drivers-595 bug #2173513).
  The attachment was a real debdiff -- new changelog entry plus patches
  under `debian/dkms_nvidia/patches/` and `debian/open-kernel/patches/` --
  made with `git diff --no-prefix` inside the package tree, so its headers
  read `+++ debian/changelog`: no `a/`/`b/`, no version directory.
  `attachments._norm_path` always stripped the first path component,
  which turned `debian/changelog` into `changelog`. With no `debian/`
  path left, Check 10 bounced it as "a plain code patch", the bug was set
  Incomplete, and the contributor was told to build the debdiff they had
  already attached. The log contradicted itself: Checks 5 and 6 read the
  new changelog entry fine, because they find it by its `+` header lines,
  not by path.
* **Change:** a path that already starts with `debian/` is kept as is.
  The exception is when what follows is itself `debian/...` -- a top-level
  directory that happens to be named `debian` -- which still has its first
  component stripped. Prefixed paths (`a/...`, `pkg-1.2/...`) behave as
  before. Every bug-side consumer goes through this one function:
  `classify_diff` (Checks 8, 10, 16, 17 and the changelog section) and
  Check 15's per-path diff. MP diffs come from Launchpad with `a/`/`b/`
  prefixes and were never affected.
* The live attachment, re-classified with the fix: seven `debian/` files,
  nothing else, and the changelog section found.
* The posted comment and the Incomplete status were wrong: seb128 to
  correct the bug by hand (status back to New, and a note to the
  contributor).
* Tests: a prefix-less debdiff classified with its `debian/` paths and
  changelog section, and not called a plain patch; path normalisation
  across the prefixed, debdiff, prefix-less and top-dir-named-`debian`
  shapes. They fail without the fix. Not yet deployed.

## 177. The MP Review Doesn't Flag How a File Is Named

* **Found live in seb128's first production `--interactive` pass**
  (golang-github-googleapis-gax-go MP #514148, declined at `[y/N]`). The
  MP content review (#47, question 2) flagged a "please verify"
  mismatch: the stanza says it dropped `d/p/go1.27-jsonschema-more.patch`,
  while the diff deletes `debian/patches/go1.27-jsonstream-more.patch`. A
  one-word typo -- the file meant was obvious, the only patch the diff
  deletes. Technically right, but a misspelt name in a changelog isn't
  worth asking a contributor about (seb128). The prompt said nothing about
  how strictly names should match, so the model compared them exactly.
  `d/`/`d/p/` abbreviations, very common in Ubuntu changelogs, were at the
  same risk.
* **Change (prompt wording reviewed by seb128):** question 2 now says not
  to flag how the stanza names a file when the file it means is
  unambiguous -- `d/` for `debian/`, `d/p/` for `debian/patches/`, or a
  small typo in a name that clearly refers to a file the diff does
  change -- and to flag a name only when it points at a change the diff
  doesn't contain and no file in the diff plausibly matches. A stanza
  claiming a patch that isn't there, or a real unmentioned change, is
  still flagged.
* Prompt-only: the reply format and every mapping are unchanged. The
  template's `prompt_sha` changes, so `llm_call` records from here on are
  distinguishable from earlier ones (#168).
* Tests: the guidance is in the prompt; fails without the change. Not
  yet deployed, and not yet seen on a live reply -- worth watching that
  the model doesn't now wave through a stanza naming a patch that's
  genuinely absent.

## 178. A Feature Freeze Date Only Applies to Its Own Series

* **Found live in seb128's first production `--interactive` pass**
  (alsa-ucm-conf MP #514634, a tenacious hardware-enablement MP, declined
  at `[y/N]`). The MP review asked for the Feature Freeze classification
  and, on "feature: yes", posted the FFe note -- in November, with
  tenacious freshly opened. `release_schedule.FEATURE_FREEZE` was
  stonking's date (2026-08-20). It is hand-maintained per cycle (#52), and
  a stale entry is already in the past, so it claimed a freeze for the
  whole of the next cycle until someone edited it.
* **Change:** the date is stored with its series (`FEATURE_FREEZE_SERIES`),
  and `is_after_feature_freeze(devel_series)` is true only while that
  series is the development release (from Launchpad, as everywhere else).
  A forgotten update now fails safe: no FF notes once the next series
  opens, rather than wrong ones for a whole cycle. An unknown devel series
  (lookup failed) also counts as "no freeze".
* Still hand-maintained: seb128 sets tenacious's series and date once the
  schedule is known. Sourcing them from Launchpad or the release schedule
  stays the module's backlog note.
* Tests: the live shape (stonking's date, tenacious devel, "feature: yes")
  gets no FF question and no note -- fails without the change; the
  date/series combinations in `test_release_schedule.py`. Not yet
  deployed.

## 179. Check 18: a Fix Pasted Into a Comment Isn't "Nothing to Sponsor"

* **Found live in seb128's production `--interactive` pass**
  (gnome-remote-desktop bug #2174636, declined at `[y/N]`). The
  submitter wrote a full SRU description and pasted the upstream patch
  (c82b4ed4) into comment #2, indented like a Markdown code block, with
  nothing attached and no merge proposal. Check 1b's no-patch path closed
  the bug: "There doesn't seem to be a patch ... attached", and
  unsubscribed ~ubuntu-sponsors. That's factually wrong, and it would
  have dropped a real contribution from the queue. Unlike the
  stale-base case (STATUS.md), this will keep happening with regular
  runs: pasting a fix into a comment is a common newcomer pattern.
* **Change (wording reviewed by seb128):**
  - Detection: the description or any comment contains a unified-diff
    hunk -- `--- path`, then `+++ path`, then an `@@ -a,b +c,d @@` line,
    consecutive, leading whitespace allowed. Prose that merely uses
    `---` or `@@` doesn't match all three in a row.
  - Check 1b's no-patch path leaves such a bug open instead of closing it.
  - **Check 18** (`check_patch_in_comment`, right after Check 1b, bugs
    only) posts an incomplete finding asking for a debdiff or a merge
    proposal, worded like Check 10's plain-patch bounce. The bug goes
    Incomplete and the team stays subscribed, so the usual flow applies:
    the contributor attaches a debdiff and sets it back to New, or Rule B's
    sweep runs.
* **Skipped** when a patch is attached (Checks 8/10 handle it), a live
  merge proposal is linked, the bug is a sync request, or a human
  reviewer is engaged in the comments. The last one matches Check 1b's
  own no-patch path: a sponsor pasting a suggested fix is a conversation,
  not a contribution waiting for review. Without that skip, #94 would
  keep a blocking finding even with a reviewer engaged.
* Tests: the live shape (indented) detected, in a comment or the
  description; prose with dashes and a hunk without its `@@` line not;
  Check 1b leaves it open but still closes a bug with no patch anywhere;
  Check 18's exact wording; the skips; end to end, the bug bounced to
  WAITING_ON_CONTRIBUTOR rather than unsubscribed. The behaviour tests
  fail without the change. CHECKS.md and the flow chart updated. Not yet
  deployed.

## 180. Check 7 Answers Per Series, and Names an Explicit Skip as Such

* **Found live in seb128's production `--interactive` pass** (appstream
  bug #2172814, an SRU to resolute, declined at `[y/N]`). The text said
  "appstream 1.2.2-1 fixes the bug, it is in tenacious already" and, with
  a reason, "I am not submitting anything for Stonking". The LLM read it
  correctly: tenacious fixed, stonking not. But Check 7's escape hatch
  asked whether ALL newer series were fixed, so its single `not-stated`
  made the finding say "no evidence of it being resolved in stonking and
  tenacious". That's wrong about tenacious, and it asks the contributor to
  "check" a choice they had already explained.
* **Change (wording reviewed by seb128):**
  - The prompt asks per series. The reply lists `fixed` series and
    `declined` ones -- those the text explicitly says won't get the fix,
    giving a reason. A series the text doesn't mention is in neither. The
    inheritance rule stays (a fix stated for a release covers the later
    ones listed).
  - Fixed series drop out of the finding entirely, as when all of them
    were fixed before.
  - Not-stated series keep today's wording, now naming only them.
  - Declined series get a sentence of their own, same verify tier: "The
    description explains why {series} won't get this fix. SRU policy
    normally requires newer supported releases to be fixed first, so the
    SRU team will need to agree to skipping {it/them}." seb128 chose to
    post this over saying nothing: it tells a contributor this is an
    exception someone has to approve.
  - On appstream the comment becomes only the stonking sentence.
* The validator keeps only names from the series asked about, with or
  without the prompt's "(Ubuntu YY.MM)" label; a series in both lists
  counts as fixed. An unreadable reply means nothing stated, which is
  today's full advisory, and a failed call stays inconclusive (#169).
* Tests: the live shape (fixed + declined -> only the declined sentence);
  fixed + not stated -> only the uncovered series named; declined + not
  stated -> both sentences; all fixed -> silent; nothing stated ->
  unchanged; the reply parsed per series with labels and unknown names;
  the prompt carries the declined list. The behaviour tests fail without
  the change. CHECKS.md updated. Not yet deployed.

## 181. A Reviewer Naming the Cause Covers Its Consequences

* **Found live in seb128's production `--interactive` pass**
  (network-manager bug #2174507, declined at `[y/N]`). The debdiff was
  meant for the development release, but its changelog said `stonking`
  (#182's case). seb128 had already commented "your changelog targets
  stonking but that's targetting tenacious right?". The bot still
  posted Check 14's blocking "the fix hasn't landed in tenacious", a
  consequence of that same wrong target. #94 keeps blocking findings
  when a human is engaged; #106's LLM call can drop the ones the
  reviewer already covered, but its prompt asked for the SAME problem,
  and the model correctly judged the root cause a different one.
* **Change (wording reviewed by seb128):** the #106 prompt now also counts
  a finding as covered when the reviewer raised its *direct cause* --
  with the wrong-series target as its example. It still requires the
  reviewer to actually name it, not merely touch a related topic.
  Considered and rejected: going back to suppressing every finding when a
  human is engaged (pre-#94), which would undo a deliberate choice.
* Fail-safe unchanged: a failed or unreadable reply posts every finding.
* Tests: the prompt carries the cause clause; fails without the change.
  Not yet seen on a live reply.

## 182. Check 19: a Development-Style Version for a Released Series

* **Found live in seb128's production `--interactive` pass**
  (network-manager bug #2174507, declined at `[y/N]`, same item as #181).
  The debdiff -- titled "debdiff for devel" -- bumped `1.58.1-1ubuntu3` to
  `1.58.1-1ubuntu4`, a development-release upload, but its changelog said
  `stonking`: right after a release, `dch -i` reuses the previous entry's
  series. The bot reviewed it as a stonking SRU, and three findings
  restated that one mistake from different angles: Check 13's SRU
  version convention, Check 14's "not landed in tenacious", and Check 7's
  "no evidence in tenacious". The mistake will recur after every release.
* **Change (wording and tier reviewed by seb128):** Check 19
  (`check_devel_version_on_released_series`, deterministic, before Check
  13). It fires when the new changelog entry's suite (pocket stripped)
  is a supported series other than the development release, and the
  version's Ubuntu part is a plain `ubuntuN`. Every SRU form has a dot
  there (`ubuntu0.1`, `ubuntu3.1`, `ubuntu3.26.10.1`), and backports were
  already skipped (#172). So the combination is always wrong: either a
  development upload with the wrong series, or an SRU without an SRU
  version. The finding is blocking and names both readings.
  - When it fires, Checks 13 and 14 are skipped for that target, and Check
    7 when it fires on every target.
  - The expected SRU version isn't given: its form depends on whether the
    base version is shared across series (#173), which only ubuntu-lint
    works out, and that would mean running it just for the message.
* Fixture note: `test_human_engaged`'s `FakeRoot` said noble was the
  development release while its diffs targeted stonking with `ubuntuN`
  versions -- exactly this shape. It now says stonking.
* Tests: the live shape with its exact wording; the development release
  itself, the SRU version forms, `buildN` and an unknown suite don't
  fire; a pocket suffix is read as its series; end to end, the finding
  replaces Checks 7/13/14. They fail without the change. CHECKS.md and
  the flow chart updated. Not yet deployed.

## 183. Check 7 Takes the SRU Target From What's Attached

* **Found live in seb128's production `--interactive` pass** (hwloc bug
  #2171267, declined at `[y/N]`). The bug has Noble/Resolute/Stonking/
  Tenacious tasks and an SRU-style description ("tested with a patched
  build of the Noble source"), but the only debdiff under review targets
  tenacious (`2.15.0-2ubuntu1`), the development release. The other
  checks rightly treated it as a devel upload (ubuntu-lint: "applies to
  SRUs only"). Check 7 still took the oldest open series task, noble, as
  the SRU target, and asked for resolute and stonking "before this SRU can
  be sponsored" -- about an SRU that isn't in the queue yet.
* That rule (#58) predates per-series debdiff review (#154): back then the
  task table was the only signal of intent. Now the bot knows which series
  each attached debdiff is for.
* **Change:** on a bug, Check 7 first reads the series of the attached
  debdiffs (each patch attachment's new changelog entry, pocket stripped).
  - If any names a supported series, the SRU target is the oldest *stable*
    one among them.
  - If they all target the development release, this round of sponsoring
    isn't an SRU and Check 7 says nothing; the planned SRU gets asked about
    once its debdiff arrives.
  - With no such debdiff, the task table decides, as before -- including
    #115's fallback.
  - An unreadable attachment makes the item inconclusive (retried).
  MPs are unchanged (their target branch decides).
* The SRU-template review still runs on such bugs (stable tasks plus
  `[Impact]` sections): it reviews the description for the planned SRU,
  which is harmless and passed here. Left as is.
* `test_series_attachment_content_does_not_match_the_wrong_series` pinned
  the old behaviour on exactly this shape (a Noble task, only a devel
  debdiff, resolute flagged); it now expects silence. New: the oldest
  attached stable debdiff sets the target even with an older task open --
  a pin, since the old code reached the same message by another route.
  The live-shape test fails without the change. CHECKS.md and the flow
  chart updated. Not yet deployed.

## 184. A Thin SRU Template Isn't "Not Following the Template"

* **Found live in seb128's production `--interactive` pass** (tp-smapi bug
  #2173763, declined at `[y/N]`). The description has every SRU section;
  [Test Case] is just "Compile test" and [Regression potential] only says
  no regression is expected. The posted bullet still opened with "the bug
  description doesn't follow the official SRU bug template". That's
  untrue, and it tells a contributor who did use the template that they
  didn't. The reason also carried a clause meant for absent sections ("the
  Fix/Discussion text ... don't cover these"), which is noise when every
  section is there.
* **Change** (wording agreed with seb128 before implementing): the reply
  gains `problem: missing|thin`. `missing` keeps the existing bullet.
  `thin` posts "This looks like an SRU, and the bug description uses the
  SRU bug template (<link>), but some sections need more detail.
  <reason>", and the prompt asks for a reason that names each thin
  section and what it lacks, nothing else. A fail with no or an unknown
  `problem` reads as `missing`, the long-standing wording; #171's line
  fallback also reads the field.
* Strictness unchanged: seb128 agreed a bare "no regression expected"
  stays a thin section.
* The multi-bug MP bullet ("the following don't follow the official SRU
  bug template") is unchanged: its new wording hasn't been agreed yet.
* Tests: the thin/missing bullets, the default, and the line fallback;
  the thin and fallback tests fail without the change. Not yet deployed
  or live-verified.

## 185. SRU Template Points One Per Line; Re-triage Doesn't Re-post Them

* **Found live in seb128's production `--interactive` pass**
  (ezurio-qcacld-2.0-dkms bug #2173882), three problems in one item:
  - **412 on a conjoined task.** Every status write was approved, but
    the Tenacious one failed with HTTP 412 Precondition Failed.
    Tenacious is the development release, and Launchpad conjoins its
    task with the plain `(Ubuntu)` one: setting `(Ubuntu)` already
    moved Tenacious on the server, so our copy was stale. The failure
    counted as an ineffective write, so the facts weren't persisted
    and the bug was triaged again on the next pass.
  - **Reworded duplicate.** That re-triage asked the LLM again: same
    verdict, same sections, different sentence. The dedup only
    suppresses an exact match, so a second comment went up (09:12 and
    11:10 the same day). Any LLM-written bullet could do this before;
    #184's fixed lead-in only made it visible.
  - **No-op prompts.** The next pass asked "Set ... to Incomplete (was
    Incomplete)" for every task: the status loop skipped closed tasks
    but not ones already at the target status (its docstring claimed it
    did).
* **Changes:**
  - Status writes go through `_save_status`: on a 412, refresh the task;
    already at the target status means done (an effective write),
    otherwise retry once. Tasks already Incomplete are skipped without a
    prompt or a write.
  - seb128 suggested the SRU template bullet list its points rather than
    one sentence, and dedup ignore the points' details. The reply now
    has one field per template section (`impact`, `test_plan`,
    `where_problems_could_occur`, empty when fine), and the bullet ends
    in `:` followed by one `- [Section]: <what it lacks>` line each. The
    bot writes the labels; the model only writes the text after them. A
    fail naming no section is unparseable (routed to a human, as a fail
    without a reason was). The MP bullet for several linked bugs gets a
    `Bug #N:` sub-list per failing bug; its lead-in is unchanged.
  - The duplicate check compares comments with the text after each
    `- [Section]:` dropped. The same sections flagged is the same
    comment; a different set, or missing vs thin, is posted.
* **Limits:** other LLM-written bullets (the MP changelog reviews) still
  dedup on exact text; they don't post blocking bounces, but a
  re-triage after a partial write could repeat them. And comments
  already posted in the one-sentence shape won't match the list shape:
  a bug the bot already bounced gets one more comment on its next
  re-triage.
* Tests: the 412 refresh/retry, the already-Incomplete skip, the live
  reworded pair counting as a duplicate (each fails without the change),
  plus the rendered bullets and pins for what still posts. Not yet
  deployed or live-verified.

## 186. The Multi-Bug SRU Template Bullet Says Missing or Thin Per Bug

* Follow-up to #184/#185, not a live case: on an MP linked to several
  bugs, the SRU template bullet still opened with "the following don't
  follow the official SRU bug template" -- untrue for a bug whose
  description uses the template with thin sections, the very thing #184
  fixed for the single-bug bullet -- and nothing per bug said which case
  applied.
* **Change** (wording agreed with seb128 from a rendered example): the
  lead-in covers both cases ("... but some of their descriptions don't
  follow the SRU bug template (<link>) or need more detail:"), and each
  failing bug's sub-list is labelled "Bug #N, doesn't follow the
  template:" or "Bug #N, uses the template but needs more detail:".
  Dedup is unaffected: the labels are fixed text, and #185 already
  ignores the per-point details.
* Test: a missing bug and a thin bug in one bullet (fails without the
  change). Not yet deployed or live-verified.

## 187. A Bug Already in the Upload Queue Leaves the Sponsoring Queue

* **Found live in seb128's production `--interactive` pass** (xwayland
  bug #2150325): the resolute SRU `2:24.1.10-1ubuntu0.1` was already
  waiting in resolute's Unapproved queue with matching content. #55
  deferred such items silently, kept ~ubuntu-sponsors subscribed and
  re-triaged them every run until the version published, on the theory
  that a queue rejection makes it a sponsoring item again. seb128: in
  practice there's nothing left to do, and after a rejection it's up to
  the uploader to review the bug status. Meanwhile the bug sat in the
  sponsoring queue for every human reader, possibly for weeks.
* **Change:** on a bug, a matching queued upload gets a one-line note
  and ~ubuntu-sponsors is unsubscribed (wording agreed with seb128):
  "This upload is already waiting in the <series> upload queue for SRU
  team review (`<pkg> <version>`), so there's nothing left to sponsor;
  unsubscribing ~ubuntu-sponsors." A multi-series bug does this only
  once every series is published or queued, naming the queued ones;
  with a series still to review, it stays as before. When a development
  release upload is among them, "SRU team review" reads "archive review"
  instead (a devel upload isn't the SRU team's -- my call, flagged for
  review). Outcome stays PENDING_UPLOAD_QUEUE; the bug is no longer in
  the queue, so it isn't triaged again, and a re-run before the
  unsubscribe lands dedups the comment. MPs are unchanged: they can't be
  unsubscribed and still defer silently.
* Tests: the single-debdiff bug path, the multi-series all-done/queued
  path, a still-to-review series staying quiet, and the devel wording
  (fail without the change). Not yet deployed or live-verified.

## 188. Check 19 Stays Quiet When Every Newer Series Is Already Above

* **Found live in seb128's production `--interactive` pass** (golang-1.27
  MP #514652, declined at `[y/N]`): a stonking SRU, `1.27.1-1` ->
  `1.27.1-1ubuntu1`, from a branch named `fix-lp2169165-stonking`.
  Tenacious already has a newer version, so the plain `ubuntuN` can't
  collide with anything and is in line with the version guidelines --
  yet Check 19 bounced it as "numbered like a development-release
  upload". seb128: too little to nag the submitter about.
* #182's premise was too strong: "every SRU form has a dot, so the
  combination is always wrong". A plain `ubuntuN` on a released series is
  only a problem when a newer series could reach the same or a higher
  version -- the network-manager case (`1.58.1-1ubuntu3` -> `ubuntu4`, the
  same base in tenacious), where it's really the `dch` series slip.
* **Change:** Check 19 stays quiet when every newer supported series
  publishes the package (any pocket) above the proposed version. A newer
  series without the package, or not above it, still fires as before; a
  failed lookup is inconclusive. No wording change. When it's quiet,
  Checks 13/14/7 run as usual.
* **Open, to check live:** Check 13 asks ubuntu-lint for the expected SRU
  version. If it insists on `ubuntu0.1` for a base unique to the series,
  the bot nags about the same thing from another angle -- a unit test
  can't pin ubuntu-lint's answer, so re-run this MP in `--interactive`
  and decide then whether Check 13 needs the same exception.
* Tests: every newer series above is quiet, one not above still fires,
  a failed lookup is inconclusive; the live-shape fixture now gives
  tenacious the same base. The quiet case fails without the change. Not
  yet deployed.

## 189. Check 19 Is Advice, With ubuntu-lint's Expected Version; #188 Reverted

* **Prompted by #188's live re-run** (golang-1.27 MP #514652). With
  Check 19 quiet, Check 13 ran and ubuntu-lint asked for
  `1.27.1-1ubuntu0.1` -- the bot now gave two different answers to one
  question. seb128 pointed at the version-strings table: every SRU form
  is dotted (`2.0-2` -> `2.0-2ubuntu0.1`, `2.0-2ubuntu2` ->
  `2.0-2ubuntu2.1`, ...), whatever newer series carry. So #182's premise
  was right after all and #188's exception was wrong: **#188 is
  reverted.**
* What was wrong in #182 was the tier: both readings (the `dch` series
  slip, an SRU without an SRU version) are trivial for the sponsor to fix
  before uploading, not worth bouncing the contributor -- but the
  contributor should still learn the right form (seb128).
* **Change** (wording agreed with seb128): Check 19 is question-tier,
  kind advisory ("nice to have"; no Needs Fixing vote, no Incomplete). The
  bullet says what the SRU form would be, "The sponsor can adjust this
  before uploading, but please keep it in mind for next time." It still
  skips Checks 13/14 (and 7 on every target), so the point is made once.
* The example version: #182 left it out because Check 19 couldn't tell
  whether the base is shared across releases. ubuntu-lint can (it looks
  the package up in the archive), so Check 19 runs the same ubuntu-lint
  call as Check 13 and quotes its "expected version" (read from its
  message text, the only place it gives it). When ubuntu-lint is missing,
  skips, fails or the text doesn't match, the example is left out rather
  than the item going inconclusive -- it's illustration, not the finding.
  Costs one more archive lookup on items where Check 19 fires.
* Tests: tier/kind, the example from ubuntu-lint's text, no example on
  no answer, end to end not bouncing. Not yet deployed; re-run the
  golang MP in `--interactive` to see the real example.

## 190. Check 19's ubuntu-lint Lookup Doesn't Log as a Finding

* Seen on #189's live re-run (golang-1.27 MP #514652): Check 19's lookup
  of ubuntu-lint's expected version went through Check 13's code path,
  which logs "proposed version doesn't follow the SRU version-string
  convention ... Adding an advisory finding." -- reading like a second
  finding when nothing was added. Log-only change: that path is quiet
  when called for the lookup, and Check 19 logs "ubuntu-lint expects X"
  at debug. Nothing posted changes.

## 191. A Sponsor's Changelog Edit Isn't a Version Collision

* **Found live by seb128** (libvirt MP #513129): `10.0.0-2ubuntu8.20` is
  published in noble-proposed, created by the MP's author (~kicchou) and
  signed by the sponsor (~hectorcao). The only difference from the MP is
  one changelog line the sponsor corrected before uploading (`d/p/u/` to
  `d/p/u-aa/`, where the patch actually lives). Check 6 compared the
  entries for exact equality and asked the contributor to rebase with a
  new version -- for their own, already-uploaded change. Sponsors make
  such small fixes routinely.
* **Change** (option (c), agreed with seb128): one shared `_same_upload`
  decides for the archive and the upload-queue comparisons, MP and bug:
  - equal apart from whitespace and the ` -- ` trailer (now ignored on
    the archive side too, as the queue side already did: a sponsor
    re-dating the entry isn't a different change);
  - else the publication's `package_creator` is the MP's registrant or
    the reviewed debdiff's uploader;
  - else same header line, same `LP: #` set, same line count and every
    line pair at difflib ratio >= 0.85 (the live edit is 0.98; a
    different bullet is ~0.5).
  Anything else is still the collision bounce. The queue side has no
  creator to compare, so only the content rules apply there.
* Tests: the live pair, the author's own upload, and what still
  collides (different change, bug, header, an added bullet); the live
  pair and the creator case fail without the change. Not yet deployed.

## 192. A Failed opencode Call Logs What opencode Printed

* **Seen by seb128** running the bot from his own checkout (libvirt MP
  #513129): both LLM calls failed with "opencode returned 1. Stderr: "
  and nothing else, leaving nothing to debug from. The bot behaved
  correctly (no post, retried next run, #169), but the cause was
  invisible: with `--format json` opencode reports errors in its event
  stream on stdout, which wasn't logged.
* **Change:** the failure warning includes the last 20 lines (at most
  2000 characters) of stdout as well as stderr, each "(empty)" when
  empty. Log-only; the stdout may echo bits of the model's partial
  output, which is no more than the verbose prompt/reply logging
  already shows.
* Also noted for local runs: `opencode debug agent sponsoring-reviewer`
  only finds the agent with the bot's OPENCODE_CONFIG_CONTENT exported
  (#166 defines it there, not in any config file).
* Tests: a failure with an empty stderr logs opencode's error from
  stdout (fails without the change); `_tail` keeps the end.

## 193. Operator Console: Colours, and the Item With Every Prompt

* **Asked by seb128** during the production `--interactive` passes: in
  a long verbose log, errors don't stand out, and the item's URL is
  printed once at the start of its triage, often several screens above
  the `[y/N]` prompt that needs it.
* **Change** (display only; nothing posted or persisted changes):
  - every `[ACTION]` prompt is followed by `  Item: <url>`, in all modes,
    so dry-run logs and the audit-free console show it too;
  - `--color=auto|always|never` (`usf/logcolor.py`): warnings yellow,
    errors red, `[ACTION]` prompts bold cyan, the rest plain. `auto`
    colours only on a terminal without `NO_COLOR`, so cron, the charm
    and `| tee` runs stay plain unless `always` is passed;
  - the three "inconclusive, posting nothing" lines are now warnings and
    start with "Inconclusive", the pre-LLM one naming the checks that
    failed -- they're the lines worth spotting in a pass.
* Tests: when colour applies, the colours per level/prompt, the item
  line. Not yet tried on a real terminal.

## 194. Each Item's Log Section Starts With a Rule

* **Asked by seb128** after #193: copying one item's log out of a long
  pass means finding where its section starts, and "--- Starting triage
  for: <url> ---" doesn't stand out among the other lines.
* **Change** (display only): a blank line and a full-width `=` rule
  before each item, printed without the `[verbose] name:` prefix (a
  record flagged `bare`), and its start/finish lines read "=== Starting
  triage for: <url> ===" / "=== Finished triage for: <url> ===". With
  colour on (#193), only the Starting line is bold magenta (seb128, on
  the first try: the prefix-only line, the rule and the header all in
  magenta was too much). The rule is there without colour too, so piped
  logs and the charm's get it.
* Tests: the separator has no prefix and no colour, with either
  formatter; only the Starting line is coloured.

## 195. ubuntu-lint 0.3 From the Archive: PPA and #129 Workaround Gone

* **Prompted by seb128:** ubuntu-lint 0.3.1 has been SRUed to resolute
  (accepted, in -proposed, to -updates the following week) and the PPA has
  0.3.0, which seb128 installed by hand on the production unit. He
  doesn't plan to redeploy in the next weeks, so there was no reason to
  carry a transition period: drop 0.2.x support and the PPA now.
* **Bot:**
  - ubuntu-lint >= 0.3 looks versions up through Launchpad (it used
    madison on people.canonical.com before), with an anonymous login per
    `Context` unless given a handle. Checks 13/19 now pass the bot's own
    connection (`launchpad_handle`).
  - #129's skip of dotted (NMU) Debian revisions is deleted, with #141's
    probe that existed to tell us when it could go: 0.3 has the fix, so
    Check 13 covers NMU'd packages again.
  - An ubuntu-lint older than 0.3 (no `launchpad_handle` argument) is
    warned about once per run, and the checks stay silent -- the same as
    ubuntu-lint being absent, never a crash or an inconclusive item.
* **Charm:** `python3-ubuntu-lint` joins `PACKAGES`; the
  `add-apt-repository` step, `UBUNTU_LINT_PPA` and `_proxy_environ`
  (#160, which existed only for that call) are gone with their tests.
  It's now a hard dependency, like the other runtime packages. **Until
  0.3.1 reaches resolute-updates, a fresh install fails** (the package
  is only in -proposed) -- accepted, as no redeploy is planned before
  then. A refresh of the existing unit is fine: the package is already
  installed. The PPA's source file stays on that unit, harmless. CHARM.md
  drops the PPA and people.canonical.com firewall rows; the workshop
  image installs the package from the archive, best effort.
* Tests: dotted revisions now reach ubuntu-lint and are judged by it,
  the handle is passed, an old ubuntu-lint is silent and warned once
  (each fails without the change); the real-library tests get a fake
  empty Launchpad archive to stay off the network, and the "devel MP
  isn't an SRU" test pins ubuntu-lint's own distro-info view (it
  depended on the host's data and failed on an up-to-date one). Run
  against ubuntu-lint's upstream main in the sandbox. The charm change
  hasn't been deployed (seb128 isn't redeploying; `make charm-integration`
  would need 0.3.1 in -updates anyway).

## 196. Check 2: Every Pocket Branch of the Right Series Is Advice or "Behind"

* **Found live in seb128's production `--interactive` pass** (roctracer
  MP #515016, declined at `[y/N]`): the previous upload,
  `7.2.4-1~exp1ubuntu0.1`, was only in resolute-proposed, and the
  follow-up MP targeted `ubuntu/resolute-proposed`. Check 2 knew only
  `ubuntu/<series>-devel` and (#128) the plain release-pocket branch, so
  any other branch of the right series fell through to the
  "wrong series" bounce -- "update the target branch to match the series
  you're fixing", untrue when the series does match.
* **Decision** (seb128, after checking with a colleague on the security
  side): contributors should always target `-devel`, security updates
  included -- only the changelog's distribution picks the landing pocket,
  and `-devel` is the newest by design (`-proposed` mustn't mask a
  security update). So every pocket branch of the right series
  (`ubuntu/<series>`, `-updates`, `-proposed`, `-security`) gets #128's
  treatment: `-devel` recommended as non-blocking advice when the branch
  isn't behind, the existing "is behind ... please target -devel and
  rebase" bounce when a newer version is published in another pocket. A
  branch of another series still gets the "wrong series" bounce. No new
  wording.
* "What the branch carries": its own pocket's published version, else
  the first pocket below it that publishes (`-proposed` -> `-updates` ->
  `-security` -> release), as an empty git-ubuntu pocket branch follows
  the pockets below it. Roctracer: `-proposed` carries
  `ubuntu0.1`, nothing newer -> advice only, no Needs Fixing.
* Tests: advice for each pocket when not behind, the bounce for each
  when behind, the empty-pocket fallback (fail without the change). Not
  yet deployed.

## 197. Thin SRU Template Sections Are Advice, With What Each Should Do

* **Prompted by seb128 and the reporter of ezurio-qcacld-2.0-dkms bug
  #2173882**: setting the bug Incomplete over sections that are all there
  but thin was too strong, and the bullet ("some sections need more
  detail" plus the model's terse gaps) didn't make clear what was
  expected.
* **Tier:** `thin` is now question-tier advice ("nice to have"): no
  Incomplete, no vote, and on an MP the changelog/diff review still runs,
  its findings joined to the SRU bullet. `missing` stays blocking. The
  multi-bug MP bullet blocks when any bug is missing a section, and is
  advice otherwise.
* **Wording** (iterated with seb128 on rendered examples): the thin
  lead-in says the description follows the template and that more detail
  "will make the SRU team's review easier", linking the SRU requirements
  page, its two sentences on separate lines (seb128, after a rendered
  preview: one long line with two links was hard to read). Each thin
  section is its own paragraph, blank-line separated:
  fixed guidance taken from that page ("[Test Plan] should be precise
  enough that someone else following it would run exactly the same
  steps.") then "Here it <gap>." from the model. seb128 preferred the
  expectation first: the gap-first variant read like an echo of the
  contributor's own text before the explanation. The prompt now asks for
  a phrase completing "Here it ...". The `missing` points read
  "- [Test Plan] is missing." (label then that phrase; was
  "- [Test Plan]: missing") -- my rendering choice, flagged to seb128.
* Rendering: a bullet's blank lines stay empty instead of carrying the
  two-space indent, and dedup ignores trailing whitespace, so a stored
  comment compares equal whatever Launchpad does with it. Dedup keeps
  the fixed guidance and drops only the model's "Here it" part.
* **Also fixed:** #189's CHECKS.md edit had deleted the whole "LLM-assisted
  reviews" intro and table (a section rewrite ran to the next `###`
  heading, swallowing a `##` section); restored, the SRU row updated.
  The doc test couldn't catch it: it checks quotes, not completeness.
* Tests: thin is advice on bugs and MPs (the MP review continues), the
  exact thin rendering, the missing rendering, multi-bug blocking, blank
  lines and dedup. Not yet deployed or live-verified.

## 198. Check 12 Asks the Previous .dsc Before Calling It a First Delta

* **Found by a colleague of seb128** (hwloc bug #2171267, arighi): Check
  12 told the noble SRU debdiff (`2.10.0-1build1` -> `2.10.0-1ubuntu0.1`)
  it was the package's first Ubuntu delta and should add
  `XSBC-Original-Maintainer`. But noble's `2.10.0-1build1` .dsc already
  has `Maintainer: Ubuntu Developers` and `Original-Maintainer: Samuel
  Thibault` -- the `buildN` upload had run update-maintainer. #93's
  assumption (seb128's, from the bug thread) was that no-change rebuilds
  don't; some do.
* **Change** (agreed with seb128): the version test stays the cheap first
  filter. Only when it says "first delta" and the diff doesn't add the
  field, the previous version's .dsc (in the target series, any status)
  is fetched: `Original-Maintainer:` there -- what the debian/control
  field becomes in a .dsc -- means already done, no finding. No such
  field, or no publication of that version, keeps the finding as
  before. A failed lookup or fetch is inconclusive, retried next run
  (seb128's choice over keeping the finding: retrying beats a false
  positive). Advisory tier and wording unchanged.
* seb128 is handling the reply on the bug himself.
* Tests: the live shape is quiet, a failed lookup is inconclusive, no
  fetch when the diff adds the field, the .dsc parsing with and without
  the field, no publication. Not yet deployed.

## 199. Debdiffs Named Only in the Title; a Plain Patch Beside Them Is Fine

* **Found live in seb128's production pass** (orca bug #2190891): Check 10
  asked for a debdiff because "DEP-3 patch (50.3)" is a plain code patch
  -- on a bug carrying debdiffs for resolute, stonking (plus a corrected
  one) and tenacious. Those debdiffs were invisible: attached as
  "Unspecified" with titles like "resolute 50.3-0ubuntu0.2 debdiff" and
  `.txt` files, they matched neither the Patch flag nor the
  `.debdiff/.diff/.patch` title rule. The plain patch, flagged Patch,
  was the only contribution the bot saw.
* **Changes** (agreed with seb128):
  - An attachment whose title contains the word "debdiff" is a
    contribution too (`attachments.is_contribution`, now the one test
    used everywhere: review targets, Check 1b, Check 18). Its content is
    still checked for being a usable diff. Free: titles are already
    loaded. Sniffing every plain-text attachment's content would catch
    more but download logs on many bugs; not done until more cases show.
  - seb128's rule for Check 10: a plain patch is only flagged when no
    contribution attachment on the bug touches debian/ -- a plain patch
    next to debdiffs is supplementary, even when it's the newest.
  No wording change. On orca the debdiffs are now reviewed per series and
  the plain patch is ignored.
* Tests: the live attachment set -- titles recognised, the corrected
  debdiff is the review target, a plain patch beside debdiffs (even
  newest) is quiet, one alone still fires. Not yet deployed.
* Also: the sandbox checkout was found rolled back to #155 (as once
  before) while making this change; reset to GitHub's main (#198) and
  the change redone on it.
