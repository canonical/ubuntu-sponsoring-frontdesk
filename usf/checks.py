import contextlib
import datetime
import difflib
import logging
import os
import re
from typing import NamedTuple

# ubuntu_lint (python3-ubuntu-lint, >= 0.3, #195) is a system package, not
# pip-installable (same shape as apt_pkg in archive_lookup.py) -- present on
# the bot's own VM (from the archive, 26.04 and later) but not on GitHub
# Actions' runner. Import defensively: check_sru_version_suffix_
# convention fails safe (returns None, "can't determine") rather than
# taking the whole module down with an ImportError when it's absent.
try:
    import ubuntu_lint
    from debian import changelog as debian_changelog
except ImportError:
    ubuntu_lint = None
    debian_changelog = None

import archive_lookup
import attachments
import git_history
import llm_reviewer
import notify

logger = logging.getLogger(__name__)


class Finding(NamedTuple):
    """
    One reviewable point a check found (design_journal.md #31). Checks in the
    `incomplete`/`question` tiers no longer post their own comment; they
    return a Finding and main.py aggregates every fired Finding from the
    whole pass into one templated comment (see render_findings_comment).
    `closing`-tier outcomes (check_administrative_state, check_empty_diff,
    check_stale_version's "done") keep their own terse comment and
    short-circuit as before -- they mean "already resolved", not "feedback".

    tier: "incomplete" -- a hard requirement, the contributor must act
          before this can be sponsored; drives a Needs Fixing vote.
          "question" -- advisory, never blocks and never votes. Reserved
          for future soft findings; nothing produces it yet.

    kind: only meaningful within tier "question" (seb128, 2026-07-09):
          "advisory" -- genuinely optional, address whenever or never.
          "verify" -- if true this would actually be a problem, but the
          check isn't confident enough (an LLM judgment) to vote/block
          on it -- ask the sponsor/contributor to double-check instead.
          Ignored by "incomplete"/"closing" findings.
    """

    tier: str
    message: str
    kind: str = "advisory"
    # #154: on a bug with debdiffs for several series, the review target
    # this finding is about ("resolute (fix.debdiff)"); None for findings
    # about the bug as a whole, and for everything else.
    group: str | None = None


def render_findings_comment(findings, for_bug=False, groups=None):
    """
    Render the one aggregated comment for a pass's fired findings
    (design_journal.md #31): a single intro, a "needs fixing" section, an
    optional "nice to have" section, and a single closing line -- instead
    of one comment per check. Individual finding messages are bullets and
    deliberately carry no greeting/sign-off of their own.

    for_bug: a blocking bounce on a bug also sets its tasks Incomplete
    (#70), so the closing line tells the contributor how to re-enter the
    queue: set the status back to New. (Rule B's sweep would also notice a
    new attachment or reply on its own, but the explicit route shouldn't
    depend on that.)

    groups (#154): for a bug whose debdiffs target two or more series, the
    ordered (label, note) review targets. Each with something to say gets
    an "=== label ===" block with its own findings (Finding.group ==
    label), or `note` instead when it needs no review (already uploaded);
    a series with neither is left out (#156). A finding identical (tier,
    kind and message) to one already shown under an earlier series is
    replaced with "Same as <series>." (#164), so a check that doesn't
    look at series-specific content isn't repeated verbatim per series.
    Fewer than two groups renders exactly as before.
    """

    def bullets(items):
        # Continuation lines are indented so a multi-line message stays
        # visually attached to its bullet in Launchpad's plain-text renderer.
        return "\n".join(_bullet_text(f.message) for f in items)

    def sections(items):
        incomplete = [f for f in items if f.tier == "incomplete"]
        verify = [f for f in items if f.tier == "question" and f.kind == "verify"]
        advisory = [f for f in items if f.tier == "question" and f.kind == "advisory"]
        out = []
        if incomplete:
            out.append("Needs fixing before this can be sponsored:\n\n" + bullets(incomplete))
        if verify:
            out.append(
                "Please verify (not confirmed -- if any of these are real they'd "
                "need fixing, but the automated review isn't confident enough to "
                "block on them):\n\n" + bullets(verify)
            )
        if advisory:
            out.append(
                "Nice to have (non-blocking -- none of these block the upload, "
                "but you may want to address them now, before a sponsor reviews "
                "this, or in a future contribution):\n\n" + bullets(advisory)
            )
        return out

    blocking = any(f.tier == "incomplete" for f in findings)
    # #152: one bullet reads "the following point" / "the point above is".
    one = len(findings) == 1
    points = "point" if one else "points"
    parts = [f"Thanks for your contribution! The automated review spotted the following {points}:"]
    if groups and len(groups) >= 2:
        # #154: one block per series, each reading like its own ticket --
        # findings about the bug as a whole first, ungrouped.
        parts += sections([f for f in findings if f.group is None])
        # #156: a series with nothing to say gets no block at all -- its
        # absence already reads "fine", and "Nothing to fix." blocks were
        # noise in practice (systemd bug #2170538: one bug-level bullet over
        # two empty series blocks).
        # #164: the SAME finding (tier, kind and message all equal) on two
        # or more series -- a check that doesn't look at series-specific
        # content, e.g. the XSBC-Original-Maintainer advisory, fires
        # identically on each -- is spelled out once, then referenced by
        # the first series that had it, rather than repeating the whole
        # bullet per series.
        first_label_for = {}
        for label, note in groups:
            mine = [f for f in findings if f.group == label]
            if note:
                parts += [f"=== {label} ===", note]
                continue
            if not mine:
                continue
            rendered = []
            for finding in mine:
                key = (finding.tier, finding.kind, finding.message)
                first_label = first_label_for.get(key)
                if first_label is None:
                    # The series name alone, not the "(attachment)" part --
                    # used only if this SAME finding shows up again later.
                    first_label_for[key] = label.split(" (")[0]
                    rendered.append(finding)
                else:
                    rendered.append(finding._replace(message=f"Same as {first_label}."))
            parts += [f"=== {label} ==="] + sections(rendered)
    else:
        parts += sections(findings)
    if blocking:
        if for_bug:
            parts.append(
                "The bug status is being set to Incomplete while waiting. "
                f"Once the {points} above {'is' if one else 'are'} addressed, please "
                "set it back to New so the request re-enters the review queue!"
            )
        else:
            parts.append(
                f"Once the {points} above {'is' if one else 'are'} addressed, please let us know!"
            )
    return "\n\n".join(parts)


# The bot's own Launchpad username. Env-overridable (same convention as the
# credentials/cache paths in launchpad_client.py) rather than a bare literal,
# so an account rename is a config change, not a code change. checks.py's own
# engagement logic (_check_human_engaged, _engaged_reviewer_comment_texts)
# doesn't actually need this -- it excludes the bot dynamically by comparing
# each comment's author against lp_client.lp.me.self_link, whichever account
# the running process is actually authenticated as. But facts.py and
# sweep.py filter comments by author *username* without a live lp_client in
# scope, so they need the name available as data, not just a runtime
# identity check.
BOT_USERNAME = os.environ.get("SPONSORING_BOT_LP_USERNAME", "ubuntu-sponsoring-bot")

# Service accounts whose comments must not count as "a human reviewer is
# engaged" (design_journal.md #45 follow-up). Checked live (2026-07-06, all
# 52 tracked MPs): NO service account has ever commented on a sponsoring MP
# -- git-ubuntu closes MPs via a status change, not a comment -- so today
# this list is future-proofing, not a fix. ~janitor comments on BUGS ("This
# bug was fixed in the package ..."), so it becomes load-bearing when the
# bug side of #35 ships. Maintained by editing this constant.
SERVICE_ACCOUNTS = frozenset(
    {
        f"~{BOT_USERNAME}",
        "~git-ubuntu-bot",
        "~git-ubuntu-import",
        "~janitor",
        # The needs-packaging Wishlist automation ("*** This is an automated
        # message ***", wiki.ubuntu.com/QATeam/Specs/NeedsPackagingBugs)
        # still posts with Brian Murray's token although he has left Ubuntu
        # work (#80, seen live on bug #2158959). Remove once the automation
        # moves to a dedicated account -- seb128 to arrange, STATUS backlog.
        "~brian-murray",
    }
)


# Per-item memo for check_human_engaged (#73): main consults it both before
# the token-spending phases and at the aggregate, and the comment history
# doesn't change mid-pass. Reset per item alongside the other memos.
_human_engaged_cache = {}


def reset_human_engaged_cache():
    _human_engaged_cache.clear()


def check_human_engaged(lp_obj, lp_client):
    key = getattr(lp_obj, "self_link", None)
    if key in _human_engaged_cache:
        return _human_engaged_cache[key]
    result = _check_human_engaged(lp_obj, lp_client)
    if key is not None:
        _human_engaged_cache[key] = result
    return result


def _check_human_engaged(lp_obj, lp_client):
    """
    True if a human reviewer is actively engaged on this item -- i.e. the
    most recent qualifying comment since the current diff/attachment is from
    someone other than the submitter or the bot itself (design_journal.md
    #35, revised by #96). main.py uses this to suppress the aggregated
    incomplete/question findings: the bot exists for early feedback *before*
    a sponsor spends time on an item, so once one is actively reviewing, a
    bot bounce is redundant at best and confusing at worst. Only suppresses
    findings-tier output -- closing-tier outcomes (already resolved) are
    decided before this is ever consulted.

    #96: engagement is decided by who has the LAST word, not merely whether
    a reviewer ever commented. Found live on ghostty bug #2155110: a
    reviewer asked for an SRU template, the submitter replied with one on
    the same attachment, and the old "any qualifying comment counts" rule
    kept the bot silent forever even though the ball was back with the
    review queue. If the submitter's own comment is the most recent one
    since the anchor, the item is treated as not engaged (a fresh look is
    due); a comment without a timestamp can't be ordered against the rest,
    so its presence forces the older, more conservative "any comment counts"
    behavior rather than guessing.

    Deliberately counts a comment from ANY non-submitter account, not just
    ~ubuntu-dev members: non-core contributors leave real review feedback
    too. Known service accounts (SERVICE_ACCOUNTS above) are excluded so an
    automated comment can never silence the bot, and the bot's own comments
    are excluded from the ordering entirely (never "the submitter's last
    word" nor "a reviewer's last word").

    A comment only counts if made after preview_diff.date_created (the same
    anchor as #30's grace period): a fresh push generates a new diff, so a
    stale comment on an old revision can't suppress the bot forever on a new,
    unreviewed push. If the diff carries no timestamp, any qualifying comment
    counts (erring toward staying quiet).

    Bugs too since #72 (the anchor #35 left open): "since the current
    submission" is the newest usable diff attachment's upload date (the
    #62 foundation); a bug without one counts any qualifying comment. The
    submitter is the bug's reporter. Besides suppressing the findings
    aggregate, main.py-independent callers use it too:
    check_nothing_to_sponsor consults it before the no_patch close (an
    engaged reviewer contradicts "nothing is happening here"), while
    archive-fact closes (already uploaded/released) stay unaffected.

    Returns True/False, or None if the comment history couldn't be read
    (per the codebase-wide convention, #28: don't act either way on an
    infra failure; the caller posts nothing and retries next run).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]

    lp = getattr(lp_client, "lp", None)
    me = getattr(getattr(lp, "me", None), "self_link", None)
    try:
        if resource_type == "branch_merge_proposal":
            submitter = lp_obj.registrant_link
            diff = lp_obj.preview_diff
            anchor = getattr(diff, "date_created", None) if diff is not None else None
            comments = [
                (c.author_link, getattr(c, "date_created", None)) for c in lp_obj.all_comments
            ]
            anchor_desc = "diff"
        elif resource_type in ("bug", "bug_task"):
            # Bug-side (#35's open half, built as #72): the anchor is the
            # current proposed fix -- the newest usable diff attachment's
            # upload date (the #62 foundation). No attachment or no date
            # means any qualifying comment counts, erring toward staying
            # quiet, same as an MP diff without a timestamp.
            bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
            submitter = getattr(bug, "owner_link", None)
            target = attachments.review_target(bug)
            anchor = None
            if target:
                attachment, _text = target
                anchor = getattr(getattr(attachment, "message", None), "date_created", None)
            comments = [
                (m.owner_link, getattr(m, "date_created", None))
                for m in bug.messages
                if (m.content or "").strip()
            ]
            anchor_desc = "attachment"
        else:
            return False

        qualifying = []
        for author, date in comments:
            if author == me:
                continue
            if author.rsplit("/", 1)[-1] in SERVICE_ACCOUNTS:
                logger.debug(
                    "  [engaged] ignoring comment by %s: known service account.",
                    author,
                )
                continue
            if anchor is not None and date is not None and date <= anchor:
                logger.debug(
                    "  [engaged] ignoring comment by %s: predates the current %s (%s <= %s).",
                    author,
                    anchor_desc,
                    date,
                    anchor,
                )
                continue
            qualifying.append((author, date))

        if not qualifying:
            return False

        # #96: rank by timestamp to find who has the last word. A comment
        # without one can't be ordered against the rest -- fall back to the
        # pre-#96 conservative rule (any qualifying non-submitter comment
        # means engaged) rather than guessing at an order.
        if any(date is None for _, date in qualifying):
            if all(author == submitter for author, _ in qualifying):
                return False
            logger.info(
                "  [engaged] human reviewer already engaged: comment(s) "
                "since the current %s (a timestamp is missing, so the most "
                "recent can't be determined).",
                anchor_desc,
            )
            return True

        latest_author, _ = max(qualifying, key=lambda item: item[1])
        if latest_author == submitter:
            logger.info(
                "  [engaged] most recent comment since the current %s is "
                "from the submitter; resuming review.",
                anchor_desc,
            )
            return False
        logger.info(
            "  [engaged] human reviewer already engaged: most recent "
            "comment since the current %s is from %s.",
            anchor_desc,
            latest_author,
        )
        return True
    except Exception as e:
        logger.warning(
            "  [engaged] could not read the comment history (%s); "
            "cannot tell whether a human is engaged.",
            e,
        )
        return None
    return False


def _engaged_reviewer_comment_texts(lp_obj, lp_client):
    """The text of the qualifying reviewer comment(s) that make
    check_human_engaged return True for this item -- same anchor/exclusion
    rules (since the current diff/attachment, excluding the submitter, the
    bot, and SERVICE_ACCOUNTS), but returning content instead of just
    author/date. Only meaningful when check_human_engaged already returned
    True for this item; deliberately mirrors its logic instead of sharing
    code so a future change to the engagement threshold doesn't silently
    start feeding the LLM comments that don't actually qualify (#106).

    Returns a list of comment texts, oldest first, or [] if the comment
    history can't be re-read -- a transient failure here just means #106's
    covered-finding check is skipped for this pass (findings post as
    usual), not that engagement itself is reconsidered.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    lp = getattr(lp_client, "lp", None)
    me = getattr(getattr(lp, "me", None), "self_link", None)
    try:
        if resource_type == "branch_merge_proposal":
            submitter = lp_obj.registrant_link
            diff = lp_obj.preview_diff
            anchor = getattr(diff, "date_created", None) if diff is not None else None
            comments = [
                (c.author_link, getattr(c, "date_created", None), c.message_body or "")
                for c in lp_obj.all_comments
            ]
        elif resource_type in ("bug", "bug_task"):
            bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
            submitter = getattr(bug, "owner_link", None)
            target = attachments.review_target(bug)
            anchor = None
            if target:
                attachment, _text = target
                anchor = getattr(getattr(attachment, "message", None), "date_created", None)
            comments = [
                (m.owner_link, getattr(m, "date_created", None), m.content or "")
                for m in bug.messages
            ]
        else:
            return []

        texts = []
        for author, date, content in comments:
            if author in (me, submitter):
                continue
            if author.rsplit("/", 1)[-1] in SERVICE_ACCOUNTS:
                continue
            if anchor is not None and date is not None and date <= anchor:
                continue
            if content.strip():
                texts.append(content)
        return texts
    except Exception as e:
        logger.warning(
            "_engaged_reviewer_comment_texts: couldn't re-read the comment history (%s).",
            e,
        )
        return []


# Teams whose direct bug subscription puts an item on a sponsoring queue
# (direct subscription is the only mechanism the report uses -- #76).
SPONSORING_TEAMS = frozenset({"~ubuntu-sponsors", "~ubuntu-security-sponsors"})


def check_sponsoring_team_subscribed(url, lp_obj):
    """
    Queue-membership guard (#76): is a sponsoring team directly subscribed?

    Bugs only reach the sponsoring report via a direct ~ubuntu-sponsors /
    ~ubuntu-security-sponsors subscription. A bug without one is not a
    sponsoring request (typically a mistaken --url run, e.g. the bug an MP
    links to), and the bot must not write to it -- no "cleaning up the
    queue" comment, no Incomplete bounce, no unsubscribe no-op.

    MPs always pass: they queue via their own review-request mechanics.
    Returns True (subscribed / MP), False (not a queue item), None
    (subscription lookup failed -- skip and retry, #28 convention).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type == "branch_merge_proposal":
        return True
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    try:
        subscribers = {s.person_link.rsplit("/", 1)[-1] for s in bug.subscriptions}
    except Exception as e:
        logger.warning(
            "check_sponsoring_team_subscribed: could not read subscriptions "
            "(%s); cannot tell whether [%s] is a queue item.",
            e,
            url,
        )
        return None
    subscribed = sorted(SPONSORING_TEAMS & subscribers)
    logger.debug(
        "check_sponsoring_team_subscribed: sponsoring teams subscribed=%s",
        subscribed or "none",
    )
    return bool(subscribed)


# A task that has landed in Ubuntu.
DONE_STATUSES = ("Fix Released", "Fix Committed")
# Statuses that mean "this series no longer needs sponsor action": either it
# landed, or it was never targeted (untargeted series are set Won't Fix/Invalid).
CLOSED_STATUSES = DONE_STATUSES + ("Won't Fix", "Invalid")


def _relevant_ubuntu_tasks(bug, source_package):
    """
    Return the bug's Ubuntu tasks for the package this sponsorship is about.

    Upstream and Debian tasks never count -- an upstream 'Fix Released' says
    nothing about whether the Ubuntu upload happened. We match 'pkg (Ubuntu)'
    (devel) and 'pkg (Ubuntu <Series>)' (SRU). When the package is unknown
    (e.g. a single --url run with no queue context) we fall back to every
    '(Ubuntu' task on the bug.
    """
    tasks = []
    for task in bug.bug_tasks:
        name = task.bug_target_name or ""
        if source_package:
            if name.startswith(f"{source_package} (Ubuntu"):
                tasks.append(task)
        elif "(Ubuntu" in name:
            tasks.append(task)
    return tasks


def check_administrative_state(url, lp_obj, lp_client, source_package=None):
    """
    Check if the request is already fixed/uploaded for Ubuntu.

    Bug-side: closed-and-landed Ubuntu tasks alone are not enough (#112)
    -- a single task only reflects the most recent status transition, so
    a bug with more than one linked MP over its lifetime could have its
    task closed by an earlier MP while a later one is still under
    review. Checked before concluding anything is administratively
    done; see the live-MP guard below.

    Returns True if we handled it (closed silently, or commented +
    unsubscribed), False if there's nothing conclusive (including a
    closed task with a still-live linked MP -- leave it be), or None if
    a Launchpad lookup failed (retry next run).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]

    if resource_type == "branch_merge_proposal":
        # MPs use queue_status; they drop off the sponsor queue automatically
        # when merged/rejected.
        logger.debug("check_administrative_state: MP queue_status=%r", lp_obj.queue_status)
        if lp_obj.queue_status in ("Merged", "Rejected"):
            logger.info("[%s] is %s. No action needed.", url, lp_obj.queue_status)
            return True
        return False

    # Bug or bug task: evaluate across all relevant Ubuntu series tasks. The
    # request is complete only when none of them is still open -- one series
    # landing must not drop the whole bug off the queue.
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    tasks = _relevant_ubuntu_tasks(bug, source_package)
    if not tasks:
        # Can't identify the Ubuntu task(s); leave it for a human.
        logger.debug(
            "check_administrative_state: no relevant Ubuntu task(s) for "
            "source_package=%r; skipping (left for a human).",
            source_package,
        )
        return False

    all_closed = all(task.status in CLOSED_STATUSES for task in tasks)
    any_landed = any(task.status in DONE_STATUSES for task in tasks)
    logger.debug(
        "check_administrative_state: tasks=%s all_closed=%s any_landed=%s",
        {t.bug_target_name: t.status for t in tasks},
        all_closed,
        any_landed,
    )
    if all_closed and any_landed:
        # A single Ubuntu task only reflects the most recent status
        # transition -- a bug can accumulate more than one linked MP over
        # its lifetime, and a task going Fix Committed when the FIRST MP
        # merged does not mean a SECOND, later MP is reviewed too. Found
        # live (design_journal.md #112): backport-iwlwifi-dkms bug
        # #2166733, task Fix Committed from MP #511049 (0ubuntu1,
        # merged), but a follow-up debdiff/MP #511345 (0ubuntu2) was
        # still Needs review on the very same bug -- this check closed
        # it and unsubscribed ~ubuntu-sponsors regardless.
        try:
            live_mps = [
                mp
                for mp in bug.linked_merge_proposals
                if mp.queue_status not in _INACTIVE_MP_STATUSES and mp.queue_status != "Merged"
            ]
        except Exception as e:
            logger.warning(
                "check_administrative_state: couldn't read linked MPs (%s); can't determine.",
                e,
            )
            return None
        if live_mps:
            logger.debug(
                "check_administrative_state: task(s) closed, but %d live "
                "linked MP(s) remain (e.g. %s); not administratively done.",
                len(live_mps),
                live_mps[0].web_link,
            )
            return False

        # #126 (live, sabnzbdplus bug #2164656): a multi-series SRU set can
        # carry one debdiff per series while only the devel upload has
        # landed -- and nobody nominated series tasks for the rest (that
        # needs privileges most submitters lack), so the task table alone
        # says "all done". Read each debdiff's own upload target (#97) and
        # keep the bug in the queue when one names a series no closed task
        # covers.
        try:
            attachment_series = _bug_attachment_target_series(bug)
        except Exception as e:
            logger.warning(
                "check_administrative_state: couldn't read the bug's "
                "attachments (%s); not closing this pass.",
                e,
            )
            return False
        if attachment_series:
            devel_name = archive_lookup.devel_codename(lp_client.lp)
            covered = set()
            for task in tasks:
                if task.status not in CLOSED_STATUSES:
                    continue
                match = _UBUNTU_TASK_SERIES_RE.search(task.bug_target_name or "")
                series = match.group("series") if match else None
                if series:
                    covered.add(series.lower())
                elif devel_name:
                    covered.add(devel_name)
            pending = attachment_series - covered
            if pending:
                logger.debug(
                    "check_administrative_state: debdiff(s) target %s, which "
                    "no closed task covers (covered: %s); not administratively done.",
                    ", ".join(sorted(pending)),
                    ", ".join(sorted(covered)) or "none",
                )
                return False

        summary = ", ".join(sorted(f"{task.bug_target_name}: {task.status}" for task in tasks))
        if any(task.status == "Fix Committed" for task in tasks):
            # Fix Committed (an upload waiting in -proposed/the SRU queue,
            # possibly for weeks) does NOT drop off the sponsoring report on
            # its own -- confirmed live on bug #2159516 (#81). Unsubscribe,
            # and say why: seb128 prefers the bot to explain its actions,
            # at least early on, to avoid pushback -- sponsors who find it
            # verbose can unsubscribe the team themselves when uploading.
            logger.info(
                "[%s] uploaded and awaiting release (%s). Unsubscribing ~ubuntu-sponsors.",
                url,
                summary,
            )
            # No task summary in the comment: the bug page already shows the
            # statuses, it just made the post longer (seb128).
            lp_client.comment(
                bug,
                "This request has been uploaded and is awaiting release, so "
                "there is nothing left for a sponsor to do here. Cleaning up "
                "the queue by unsubscribing ~ubuntu-sponsors.",
            )
            lp_client.unsubscribe_sponsors(bug)
            return True
        # All landed tasks are Fix Released: silent, like the MP branch --
        # the bug drops off the next sponsoring-report build on its own, so
        # a comment would be noise and unsubscribing changes nothing (#75).
        logger.info(
            "[%s] all relevant Ubuntu tasks resolved (%s). No action needed.",
            url,
            summary,
        )
        return True

    return False


# Attachment filenames that read as a proposed fix even when the submitter
# forgot to tick Launchpad's "patch" flag. Lives in attachments.py (#62)
# so the content-fetching foundation and this metadata check agree.

# Linked MPs in these states are no longer a review venue.
_INACTIVE_MP_STATUSES = ("Rejected", "Superseded")

# A merge MP's target: debian/sid or debian/experimental, which lands via
# the devel series (see check_target_branch).
_DEBIAN_MERGE_TARGET_RE = re.compile(r"debian/(sid|experimental)$")

# 'pkg (Ubuntu)' or 'pkg (Ubuntu Noble)' -- the series a bug task asks about.
_UBUNTU_TASK_SERIES_RE = re.compile(r"\(Ubuntu(?: (?P<series>[A-Za-z]+))?\)$")

# Task statuses that no longer ask for sponsoring in that series.
_CLOSED_TASK_STATUSES = (
    "Fix Released",
    "Fix Committed",
    "Won't Fix",
    "Invalid",
    "Opinion",
    "Expired",
)


# Source packages the kernel team owns: `linux` itself and everything
# derived from it (linux-signed*, linux-meta*, linux-hwe-*, linux-oem-*,
# per-cloud and per-flavour kernels, linux-firmware, ...). They run their
# own SRU/upload workflow, so the bot stays out of the way entirely
# (#136, seb128: "I don't want to step on their toes").
_KERNEL_SOURCE_RE = re.compile(r"^linux(-|$)")


def is_kernel_item(lp_obj, source_package=None):
    """True when the item is about a kernel-team source package, from any
    name we can see: the queue's own `source_package`, the MP's URL, or an
    Ubuntu bug task. Metadata only -- no lookups -- so it can gate the
    pass before anything else runs.

    Deliberately prefix-based rather than an explicit list: a new
    per-flavour kernel (linux-<cloud>, linux-<vendor>) must be out of
    scope the day it appears, not the day we notice. DKMS drivers
    (backport-iwlwifi-dkms and friends) do NOT match and are triaged
    normally -- they go through the regular sponsoring queue.

    A bug task in `_CLOSED_TASK_STATUSES` doesn't count (#165): a `linux`
    task marked Invalid/Won't Fix isn't a live ask of the kernel team, just
    the record of someone ruling it out -- libnl3 bug #2169812 had exactly
    that (an FTBFS wrongly first suspected to be a kernel header
    regression, confirmed and marked Invalid, the real fix a libnl3
    debdiff), and without this the bug's own package never got a look."""
    names = [source_package] if source_package else []
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type == "branch_merge_proposal":
        names.append(_source_package_from_mp(lp_obj))
    else:
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        try:
            for task in bug.bug_tasks:
                if task.status in _CLOSED_TASK_STATUSES:
                    continue  # #165: a closed/invalid task isn't a live ask
                match = re.match(r"(?P<pkg>\S+) \(Ubuntu", task.bug_target_name or "")
                if match:
                    names.append(match.group("pkg"))
        except Exception as e:
            logger.debug("is_kernel_item: couldn't read the bug's tasks (%s).", e)
    return any(_KERNEL_SOURCE_RE.match(name.lower()) for name in names if name)


def _new_entry_suite(text):
    """The suite of the new changelog entry a diff adds, lower-cased, or
    None when it adds no complete entry."""
    stanza = llm_reviewer._new_changelog_stanza(text)
    header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0]) if stanza else None
    return header.group("suite").lower() if header else None


def is_backports_upload(lp_obj):
    """#172: True when the upload under review targets a `-backports`
    pocket -- the new changelog entry's suite is e.g. `noble-backports`.

    Backports follow their own process
    (https://ubuntu.com/project/docs/how-ubuntu-is-made/processes/backports/)
    that the checks don't model: their `~YY.MM.N` versions aren't no-change
    rebuilds (Check 15), they aren't SRUs (the template review, Check 7),
    and the rest of the per-series logic assumes the release/updates
    pockets. Trigger: git-diff-html bug #2173887, three no-change
    backport debdiffs each bounced by Check 15. Until the process is
    documented well enough to check, the bot stays out (seb128).

    Bugs: the newest debdiff per series, as bug_review_targets picks them
    (an older iteration a contributor since replaced doesn't count); any
    one targeting -backports puts the whole item out of scope, mixed ones
    included. MPs: the preview diff's new entry. An attachment or diff that
    can't be read doesn't count -- the checks that follow read the same
    content and go inconclusive on their own -- so this never returns None.
    Metadata and memoized content only: the same fetches the checks use.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type == "branch_merge_proposal":
        text = diff_text(lp_obj)
        suite = _new_entry_suite(text) if isinstance(text, str) else None
        return bool(suite and suite.endswith("-backports"))
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    try:
        candidates = attachments.patch_attachments(bug)
    except Exception as e:
        logger.debug("is_backports_upload: couldn't list attachments (%s).", e)
        return False
    newest = {}
    for attachment in candidates:  # Launchpad lists them oldest first
        text = attachments.attachment_text(attachment)
        if not isinstance(text, str):
            continue
        suite = _new_entry_suite(text)
        if suite:
            newest[_POCKET_SUFFIX_RE.sub("", suite)] = suite
    return any(suite.endswith("-backports") for suite in newest.values())


def is_packaging_mp(lp_obj):
    """False when a merge proposal isn't about an Ubuntu source package at
    all, so the pass can stop before any check runs (#139).

    The sponsoring report lists a merge proposal when any uploading team is
    a requested reviewer, and the team doesn't have to be a sponsoring one:
    24 abandoned proposals from 2009-2016 on upstream *projects* (ufc,
    jockey, backintime, click-webapps, ...) reached the queue the day
    Launchpad handed the defunct `ubuntugnome` package-set permissions to
    Registry Administrators, which put `registry` into the report's uploader
    set. Those have no `debian/` directory, so Check 9 fired on all of them
    and would have asked long-departed contributors for a changelog entry.

    Anything that isn't a merge proposal is left alone: a bug reaches the
    queue by a sponsoring team's subscription and is already filtered by
    check_sponsoring_team_subscribed.

    Metadata only, no lookups, so it can gate the pass like is_kernel_item.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type != "branch_merge_proposal":
        return True
    # A git-ubuntu proposal: '.../ubuntu/+source/<pkg>/+git/<pkg>/+merge/N'.
    if _source_package_from_mp(lp_obj) is not None:
        return True
    # A proposal whose target follows the git-ubuntu branch convention,
    # even if the repository path doesn't say '+source' (team forks).
    target = getattr(lp_obj, "target_git_path", "") or ""
    if re.match(r"(refs/heads/)?(ubuntu|debian)/", target.split("://")[-1].lstrip("/")):
        return True
    # bzr: a packaging branch lives under the distribution, e.g.
    # '~owner/ubuntu/<series>/<pkg>/<branch>'. An upstream project branch
    # ('~fenics-core/ufc/main') does not.
    branch = getattr(lp_obj, "target_branch_link", "") or ""
    if "/ubuntu/" in branch:
        return True
    logger.info(
        "Not an Ubuntu packaging merge proposal (target %r); skipping.",
        target or branch or "?",
    )
    return False


def _bug_sponsoring_venue_series(mp):
    """The Ubuntu series (codename, or 'devel') an MP would land in if it is
    a git-ubuntu sponsoring MP -- None when its target branch doesn't follow
    the git-ubuntu convention at all (e.g. a team packaging fork's master/
    stable/* branches, which are never sponsoring-queue venues; found live
    on gnocchi bug #2148798, ~ubuntu-openstack-dev's fork)."""
    target = getattr(mp, "target_git_path", "") or ""
    if _DEBIAN_MERGE_TARGET_RE.search(target):
        return "devel"
    match = _TARGET_SERIES_RE.search(target)
    return match.group("series") if match else None


def _bug_open_ubuntu_series(bug):
    """(devel_open, {series codenames with an open task}) -- which series
    this bug still asks sponsoring for. The plain 'pkg (Ubuntu)' task is
    the devel ask."""
    devel_open = False
    series_open = set()
    for task in bug.bug_tasks:
        match = _UBUNTU_TASK_SERIES_RE.search(task.bug_target_name or "")
        if not match or task.status in _CLOSED_TASK_STATUSES:
            continue
        series = match.group("series")
        if series is None:
            devel_open = True
        else:
            series_open.add(series.lower())
    return devel_open, series_open


# A plausible link to a proposed package build/source, for needs-packaging
# bugs (design_journal.md #50). A brand-new package has no existing branch
# to attach a patch/debdiff to, so pointing at a PPA (the build) and/or a
# git repo (the source) is the normal, expected shape of a contribution
# there -- unlike an ordinary bug, where the same link is unusual enough
# that guessing at it risks more false "yes, reviewable" positives than it's
# worth. Deliberately broad (github.com/salsa.debian.org too, not just
# Launchpad): the goal is "don't wrongly close", not "verify the link is
# good" -- a human still has to judge it.
_PROPOSED_SOURCE_LINK_RE = re.compile(
    r"launchpad\.net/~[\w.+-]+/\+archive"  # PPA
    r"|launchpad\.net/~[\w.+-]+/\+git"  # LP git repo, non-code. subdomain form
    r"|code\.launchpad\.net/~[\w.+-]+/\+git"  # LP git repo, code. subdomain form
    r"|github\.com/[\w.-]+/[\w.-]+"
    r"|salsa\.debian\.org/[\w.-]+/[\w.-]+",
    re.IGNORECASE,
)


def _is_needs_packaging(bug):
    """True if any of the bug's tasks targets plain 'ubuntu' (no package,
    no series) -- Launchpad's shape for 'this package doesn't exist in
    Ubuntu yet' requests (STATUS.md's known residual edge). There is, by
    definition, no existing packaging branch to diff against, so having no
    patch/debdiff attached is normal here, unlike an ordinary bug."""
    return any((task.bug_target_name or "").strip().lower() == "ubuntu" for task in bug.bug_tasks)


# The sponsoring-report/bug-title convention for new-package requests.
_NEEDS_PACKAGING_TITLE_RE = re.compile(
    r"^\s*\[needs-packaging\]\s+(?P<pkg>[a-z0-9][a-z0-9.+-]*)\s*$", re.IGNORECASE
)


def _needs_packaging_uploaded(url, bug, lp_client):
    """
    A needs-packaging request whose package has since been uploaded (#79,
    trigger: cloud-hypervisor bug #2158959, sponsored into stonking's NEW
    queue): the sponsor's job -- the upload itself -- happened, so there is
    nothing left for the queue. Deterministic, no LLM: the devel archive
    (published) and the devel upload queue (New/Unapproved/Accepted, any
    version) are the authoritative signals.

    Unlike #55's silent defer for queued SRUs, this CLOSES (comment +
    unsubscribe): seb128 -- don't worry about a queue rejection, the
    uploader is emailed about it and the archive admin may comment on the
    bug; the closing comment still says how to re-enter the queue.
    Task statuses are left untouched (publication/NEW review isn't the
    sponsor queue's business).

    Returns "uploaded" (handled: commented + unsubscribed), False (not
    uploaded / package name unparseable), or None (a lookup failed).
    """
    match = _NEEDS_PACKAGING_TITLE_RE.match(getattr(bug, "title", "") or "")
    if not match:
        logger.debug("_needs_packaging_uploaded: no package name in the title; skipping.")
        return False
    package = match.group("pkg").lower()

    devel = archive_lookup.devel_codename(lp_client.lp)
    if devel is None:
        return None
    versions = archive_lookup.ubuntu_versions(lp_client.lp, package, [devel])
    if versions is None:
        return None
    published = versions.get(devel) or _max_published_version(versions)
    if published:
        note = f"`{package} {published}` is now published in {devel}"
    else:
        upload = archive_lookup.upload_in_queue(lp_client.lp, package, devel)
        if upload is None:
            return None
        if upload is False:
            return False
        note = (
            f"`{upload.package_name} {upload.package_version}` has been "
            f"uploaded and is waiting in the {devel} NEW queue for archive "
            "admin review"
        )

    logger.info(
        "[%s] needs-packaging request already uploaded (%s). Unsubscribing ~ubuntu-sponsors.",
        url,
        note,
    )
    lp_client.comment(
        bug,
        f"{note}, so there is nothing left for a sponsor to do here. "
        "Cleaning up the queue by unsubscribing ~ubuntu-sponsors; should "
        "the upload be rejected, please subscribe ~ubuntu-sponsors again "
        "to get back in the review queue.",
    )
    lp_client.unsubscribe_sponsors(bug)
    return "uploaded"


def _has_proposed_source_link(bug):
    """Whether the bug's description or any comment mentions what looks
    like a PPA or git repository -- the usual way a needs-packaging
    contributor points at their proposed work when there's no packaging
    branch to attach a patch to. Best-effort text scan, not a fetch/build
    of anything: false negatives (an unusual hosting choice) just mean the
    bug is closed as before; false positives (a link that doesn't pan out)
    just mean a human looks and closes it anyway -- errs toward the
    cautious side per seb128's live examples (bug #2129955: PPA + git repo
    named in comment #1, wrongly auto-closed as 'no_patch'; #2142921
    similarly)."""
    texts = [getattr(bug, "description", "") or ""]
    try:
        for message in bug.messages:
            texts.append(getattr(message, "content", "") or "")
    except Exception as e:
        logger.debug(
            "_has_proposed_source_link: could not read bug comments (%s); "
            "scanning the description only.",
            e,
        )
    return any(_PROPOSED_SOURCE_LINK_RE.search(text) for text in texts)


def is_sync_shaped(lp_obj):
    """True when the item is a bug that reads as a sync request -- whose
    LLM phase can conclude SYNCED, an archive-fact close that the engaged-
    human skip (#73) must never bypass. Metadata-only, no Launchpad
    lookups."""
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return False
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    return llm_reviewer._is_sync(getattr(bug, "title", ""), getattr(bug, "description", ""))


def check_nothing_to_sponsor(url, lp_obj, lp_client):
    """
    Closing-tier check, bugs only: is there actually anything here for the
    sponsors team to review?

    Two cases (seb128, 2026-07-06, found live on bug #2139024):

    - "mp_review": every series the bug still asks sponsoring for is covered
      by a linked merge proposal that names ~ubuntu-sponsors as a requested
      reviewer or has already received a review vote (#82: coverage, not
      first-match -- multi-series SRUs come with one MP per series, and a
      series whose fix lives only on the bug must not vanish from the
      report). The MPs are the better review venue and (in the reviewer
      case) already their own sponsoring-queue entries -- the bug is a
      duplicate, so unsubscribe ~ubuntu-sponsors from it and let the review
      continue on the MPs. A linked MP with neither signal proves nothing
      (it may not be in the queue at all); partial coverage is left for a
      human. Qualifying MPs must
      actually be sponsoring venues (seb128, found live on gnocchi bug
      #2148798 whose linked MPs were a team packaging fork's): not Merged,
      target branch following the git-ubuntu convention (`ubuntu/devel`,
      `ubuntu/<series>[-devel]`, or `debian/sid`/`debian/experimental` for
      a merge, which lands via devel), and that series still open on the
      bug (a series task, or the plain Ubuntu task for devel). A Merged MP
      is excluded as a coverage source but (#95, found live on ghostty bug
      #2155110) must not shield the queue from the no_patch fallback below
      either -- its review is over and it offers no signal on a still-open
      series, so a bug whose only linked MP is Merged falls through exactly
      like a bug with no linked MP at all.

    - "no_patch": no linked MP and no patch attached (Launchpad's patch flag,
      or a *.debdiff/*.diff/*.patch filename) -- nothing to sponsor yet, so
      say so, unsubscribe ~ubuntu-sponsors, and invite re-subscribing once a
      fix is proposed. Sync requests are exempt: they legitimately carry no
      patch (the LLM phase reviews those).

    Plus, for needs-packaging bugs (#79): "uploaded" -- the requested
    package is already published in devel or waiting in its upload queue
    (see _needs_packaging_uploaded), an archive-fact close.

    Returns "mp_review"/"no_patch"/"uploaded" (handled: commented +
    unsubscribed), False (a fix is present, or not a bug, or nothing
    conclusive), or None (a Launchpad lookup failed; retry next run).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return False
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj

    try:
        active_mps = [
            mp for mp in bug.linked_merge_proposals if mp.queue_status not in _INACTIVE_MP_STATUSES
        ]
        devel_open, series_open = _bug_open_ubuntu_series(bug)
        live_mps = [mp for mp in active_mps if mp.queue_status != "Merged"]

        # Multi-series SRUs come with one MP per series (found live on
        # libinput bug #2156749, three MPs for noble/resolute/stonking).
        # Unsubscribing the bug is only safe when EVERY series the bug
        # still asks sponsoring for has its own qualifying MP -- those are
        # the queue entries the review continues on; a series covered only
        # by a debdiff on the bug would silently vanish from the report
        # otherwise (#82). So: coverage check, not first-match.
        # The plain '(Ubuntu)' task and a 'devel'-venue MP match without
        # knowing the devel codename ('devel' is its own ask key); the
        # codename lookup only happens when one side is explicit and the
        # other says 'devel', exactly like the pre-#82 first-match code.
        open_asks = set(series_open)
        if devel_open:
            open_asks.add("devel")

        covered = set()
        covering_mps = 0
        for mp in live_mps:
            # Only a git-ubuntu MP whose target branch corresponds to a
            # series this bug still asks sponsoring for is "the review
            # venue" -- a team fork's master/stable/* MP is not, however
            # reviewed it is (gnocchi bug #2148798). Merged is also out:
            # that review is over, it can't be where the review continues.
            venue_series = _bug_sponsoring_venue_series(mp)
            if venue_series is None:
                continue
            # Which open asks does this MP satisfy? A 'devel'-venue MP and
            # the devel codename's series task are the same upload (live on
            # #2156749: the ubuntu/devel MP is the stonking fix, and the bug
            # has both the plain (Ubuntu) task and a Stonking task open), so
            # either devel spelling covers both asks.
            asks = {venue_series} & open_asks
            if (venue_series == "devel" and series_open) or (
                venue_series != "devel" and devel_open
            ):
                devel_name = archive_lookup.devel_codename(lp_client.lp)
                if devel_name is None:
                    return None
                if venue_series == "devel":
                    asks |= {devel_name} & series_open
                elif venue_series == devel_name:
                    asks.add("devel")
            if not asks:
                continue
            sponsors_requested = False
            reviewed = False
            for vote in mp.votes:
                if vote.reviewer_link.rsplit("/", 1)[-1] == "~ubuntu-sponsors":
                    sponsors_requested = True
                if vote.comment_link is not None:
                    reviewed = True
            logger.debug(
                "check_nothing_to_sponsor: linked MP %s (series %s) "
                "sponsors_requested=%s reviewed=%s",
                mp.web_link,
                ", ".join(sorted(asks)),
                sponsors_requested,
                reviewed,
            )
            if sponsors_requested or reviewed:
                covered |= asks
                covering_mps += 1
        if open_asks and open_asks <= covered:
            plural = "s" if covering_mps > 1 else ""
            logger.info(
                "[%s] fix is under review on the linked MP%s (all open "
                "series covered: %s). Unsubscribing ~ubuntu-sponsors from "
                "the bug.",
                url,
                plural,
                ", ".join(sorted(covered)),
            )
            lp_client.comment(
                bug,
                f"The fix proposed here is being reviewed on the merge "
                f"proposal{plural} linked to this bug, so there is no need "
                "for a separate sponsoring-queue entry for the bug itself. "
                "Cleaning up the queue by unsubscribing ~ubuntu-sponsors; "
                f"the review continues on the merge proposal{plural}.",
            )
            lp_client.unsubscribe_sponsors(bug)
            return "mp_review"
        if live_mps:
            # Live (non-Merged) MPs exist but don't cover every open series
            # with a review signal; can't tell which entries the queue
            # should keep. Leave it for a human. A Merged MP alone doesn't
            # trigger this: it's already landed, offers no review-venue
            # coverage for a still-open series, and shouldn't block falling
            # through to the no_patch case below (#95, found live on
            # ghostty bug #2155110: a Merged devel MP was blocking the
            # resolute task's no-patch unsubscribe).
            if open_asks - covered:
                logger.debug(
                    "check_nothing_to_sponsor: series without a qualifying "
                    "MP: %s; leaving for a human.",
                    ", ".join(sorted(open_asks - covered)),
                )
            return False

        # Sync requests legitimately have no patch to attach.
        if llm_reviewer._is_sync(getattr(bug, "title", ""), getattr(bug, "description", "")):
            logger.debug("check_nothing_to_sponsor: sync request; no patch expected.")
            return False

        for attachment in bug.attachments:
            if attachments.is_contribution(attachment):
                logger.debug(
                    "check_nothing_to_sponsor: found patch attachment %r.",
                    attachment.title,
                )
                return False

        # needs-packaging bugs have no existing branch to attach a
        # patch/debdiff to, so a PPA/git-repo link in the description or
        # comments is the normal shape of a contribution there (unlike an
        # ordinary bug). Cautious by design (#50): a link just means
        # "leave it for a human", not "treat it as a real patch" -- no
        # comment, no unsubscribe, no judgment on whether the link is any
        # good.
        if _is_needs_packaging(bug):
            # First: has the requested package been uploaded already
            # (published in devel, or waiting in its NEW queue)? That's an
            # archive-fact close (#79) -- nothing left to sponsor.
            uploaded = _needs_packaging_uploaded(url, bug, lp_client)
            if uploaded is not False:
                return uploaded
            if _has_proposed_source_link(bug):
                logger.info(
                    "[%s] needs-packaging bug references a possible PPA/git "
                    "repo; leaving for a human instead of closing as "
                    "no_patch.",
                    url,
                )
                return False
    except Exception as e:
        logger.warning(
            "check_nothing_to_sponsor: could not read the bug's linked MPs/"
            "attachments (%s); skipping, will retry next run.",
            e,
        )
        return None

    # #179: a fix pasted into a comment is a contribution, not "nothing to
    # sponsor" -- Check 18 asks for it as a debdiff instead.
    pasted = _comment_with_pasted_patch(bug)
    if pasted is None:
        return None
    if pasted:
        logger.info(
            "[%s] no patch attached, but a comment carries a pasted patch; "
            "leaving it to Check 18 instead of closing.",
            url,
        )
        return False

    # An engaged reviewer contradicts "nothing is happening here" -- e.g.
    # security bug #2069291, where the fix was being worked out in the
    # comments (PPA links, patch lists) with a sponsor participating (#72).
    engaged = check_human_engaged(bug, lp_client)
    if engaged is None:
        return None
    if engaged:
        logger.info(
            "[%s] no patch attached, but a human is engaged in the "
            "comments; leaving for the ongoing conversation.",
            url,
        )
        return False

    logger.info(
        "[%s] no patch attached and no linked merge proposal: nothing to "
        "sponsor yet. Unsubscribing ~ubuntu-sponsors.",
        url,
    )
    lp_client.comment(
        bug,
        "There doesn't seem to be a patch or merge proposal attached to this "
        "bug yet, so there is nothing for the sponsors team to review at this "
        "point. Cleaning up the queue by unsubscribing ~ubuntu-sponsors -- "
        "please subscribe them again once a proposed fix is available.",
    )
    lp_client.unsubscribe_sponsors(bug)
    return "no_patch"


# --- Check 19: a development-style version for a released series (#182) -------

# An Ubuntu revision with no dot after `ubuntu`: `1.2-3ubuntu4`, the shape of
# a development-release upload. Every SRU form has one (`ubuntu0.1`,
# `ubuntu3.1`, `ubuntu3.26.10.1`); backports (`~YY.MM.N`) are skipped
# before any check (#172).
_DEVEL_STYLE_UBUNTU_RE = re.compile(r"ubuntu\d+$")


def check_devel_version_on_released_series(url, lp_obj, lp_client):
    """
    Check 19 (#182; trigger: network-manager bug #2174507): the new
    changelog entry targets a released series, but the version is numbered
    like a development-release upload (`1.58.1-1ubuntu4` for `stonking`).
    That's always wrong (#189: the version-strings table gives every SRU a
    dotted form): either the upload is meant for the development release
    -- `dch` reuses the previous entry's series, an easy mistake right
    after a release -- or it's an SRU without an SRU version. Advisory,
    not blocking (#189): the sponsor can fix either before uploading. The
    finding names both readings, with ubuntu-lint's expected version when
    it gives one; main.py skips Checks 13/14 for the target
    (and Check 7 when every target fired), which would only restate it.

    MP or bug (the debdiff in focus), via _sru_proposal_inputs; the series
    is read from the entry's own suite, the one the upload would go to.
    Returns an advisory (question-tier) Finding, False, or None (a lookup
    failed).
    """
    result = _sru_proposal_inputs(lp_obj, lp_client)
    if result is None:
        return None
    if result is False:
        return False
    package, _target, proposed_version, proposed_entry = result
    header = _CHANGELOG_HEADER_RE.match(proposed_entry.splitlines()[0])
    if not header:
        return False
    series = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())
    devel = archive_lookup.devel_codename(lp_client.lp)
    if devel is None:
        return None
    if series == devel or not _DEVEL_STYLE_UBUNTU_RE.search(proposed_version):
        return False
    supported = archive_lookup.supported_series_ordered(lp_client.lp)
    if supported is None:
        return None
    if series not in (name for name, _version in supported):
        return False
    logger.info(
        "[%s] %r targets the released series %s with a development-style "
        "version. Adding an advisory finding.",
        url,
        proposed_version,
        series,
    )
    expected = _lint_expected_sru_version(url, lp_client, package, series, proposed_entry)
    example = f" (e.g. `{expected}`)" if expected else ""
    # #189: advice, not a bounce -- the sponsor can fix either reading
    # before uploading (seb128), but the contributor should learn it.
    return Finding(
        "question",
        f"The changelog entry targets `{series}`, a released series, but "
        f"`{proposed_version}` is numbered like a development-release upload. "
        "If it's a stable release update, the version needs the SRU form"
        f"{example}; if it's meant for the development release, the changelog "
        f"should target `{devel}` instead (`dch` reuses the previous entry's "
        "series). The sponsor can adjust this before uploading, but please "
        "keep it in mind for next time. See "
        "https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/version-strings/",
        kind="advisory",
    )


_LINT_EXPECTED_RE = re.compile(r"expected version (?P<version>[^\s,)]+)")


def _lint_expected_sru_version(url, lp_client, package, series, proposed_entry):
    """#189: the SRU version ubuntu-lint expects (it knows whether the base
    is shared across releases), read from Check 13's finding text; None
    when it can't say -- the example is then left out."""
    try:
        # quiet: no "Adding an advisory finding" log line -- this is only a
        # lookup, nothing gets added (#190).
        verdict = _sru_version_convention_verdict(
            url, lp_client, package, series, proposed_entry, quiet=True
        )
    except Exception as e:
        logger.debug("_lint_expected_sru_version: %s", e)
        return None
    match = _LINT_EXPECTED_RE.search(getattr(verdict, "message", "") or "")
    expected = match.group("version").rstrip(".") if match else None
    logger.debug("Check 19: ubuntu-lint expects %s.", expected or "nothing usable")
    return expected


# --- Check 18: a patch pasted into a comment (#179) --------------------------

# A unified-diff hunk in comment text: `--- path`, `+++ path`, then an
# `@@ -a,b +c,d @@` line. Leading whitespace allowed -- the live case
# indented the whole patch like a Markdown code block.
_PASTED_OLD_RE = re.compile(r"^\s*--- \S")
_PASTED_NEW_RE = re.compile(r"^\s*\+\+\+ \S")
_PASTED_HUNK_RE = re.compile(r"^\s*@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


def _text_has_pasted_patch(text):
    lines = (text or "").splitlines()
    for i in range(len(lines) - 2):
        if (
            _PASTED_OLD_RE.match(lines[i])
            and _PASTED_NEW_RE.match(lines[i + 1])
            and _PASTED_HUNK_RE.match(lines[i + 2])
        ):
            return True
    return False


def _comment_with_pasted_patch(bug):
    """#179: True when the bug's description or a comment carries a pasted
    unified-diff hunk, False when none does, None when the comments
    couldn't be read (retriable)."""
    try:
        texts = [getattr(bug, "description", "") or ""]
        texts += [getattr(m, "content", "") or "" for m in bug.messages]
    except Exception as e:
        logger.debug("_comment_with_pasted_patch: couldn't read the comments (%s).", e)
        return None
    return any(_text_has_pasted_patch(text) for text in texts)


def check_patch_in_comment(url, lp_obj, lp_client):
    """
    Check 18 (#179; trigger: gnome-remote-desktop bug #2174636): the fix is
    pasted into a comment, with no patch attached and no merge proposal.
    Check 1b used to close such a bug as "nothing to sponsor" and
    unsubscribe the team, dropping a real contribution from the queue.
    Like Check 10's plain patch, a pasted one isn't sponsorable as is, so
    this asks for a debdiff or a merge proposal (incomplete: Incomplete,
    the team stays subscribed).

    Bugs only. Skipped when a patch is attached (Checks 8/10 handle it), a
    live merge proposal is linked, the bug is a sync request, or a human
    reviewer is engaged in the comments (as Check 1b's own no-patch path
    does: the patch may be part of an ongoing conversation). Returns an
    incomplete Finding, False, or None (a read failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return False
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    try:
        if any(
            mp.queue_status not in _INACTIVE_MP_STATUSES + ("Merged",)
            for mp in bug.linked_merge_proposals
        ):
            return False
        if any(attachments.is_contribution(a) for a in bug.attachments):
            return False
    except Exception as e:
        logger.debug("check_patch_in_comment: couldn't read the bug (%s).", e)
        return None
    if llm_reviewer._is_sync(getattr(bug, "title", ""), getattr(bug, "description", "")):
        return False
    pasted = _comment_with_pasted_patch(bug)
    if not pasted:
        return pasted
    engaged = check_human_engaged(bug, lp_client)
    if engaged is None:
        return None
    if engaged:
        logger.info(
            "[%s] a patch is pasted in a comment, but a human is engaged; "
            "leaving it to the conversation.",
            url,
        )
        return False
    logger.info("[%s] the fix is pasted in a comment. Adding an incomplete finding.", url)
    return Finding(
        "incomplete",
        "The proposed fix appears to be pasted into a comment. Thank you for working "
        "on it! To be ready for sponsoring it needs to be attached as a source package "
        "update (debdiff) -- include the patch under `debian/patches` and add a new "
        "`debian/changelog` entry with an incremented version number describing the "
        "change -- or proposed as a merge proposal. See "
        "https://ubuntu.com/project/docs/contributors/updating/work-with-debian-patches/",
    )


_MISSING_DIFF_GRACE = datetime.timedelta(hours=1)


def _diff_missing_is_still_generating(lp_obj):
    """`lp_obj.preview_diff` was fetched cleanly and is None -- Launchpad
    hasn't (yet, or ever) computed a diff for this MP. To a human this shows
    as a yellow "Launchpad is generating the diff" box on the MP page, and it
    normally clears within minutes of the MP being opened (or a new commit
    being pushed). Distinguishes that normal, brief window from an MP that's
    been sitting without a diff far longer than diff generation should ever
    take -- which live data shows really happens (MP #503471, missing since
    creation ~3 months prior) and looks like a stuck/failed Launchpad job
    Launchpad itself never retried.

    Returns True (caller should return None -- retriable, still expected to
    resolve) when the MP's `date_created` is under `_MISSING_DIFF_GRACE` old,
    or when the age can't be determined at all (fails safe to the more
    conservative "keep waiting" assumption). Returns False once the grace
    period has elapsed -- callers should treat the missing diff as a stable
    "no diff data available" fact (as with an MP whose diff has no
    debian/changelog section) rather than retrying forever: without this,
    an MP stuck like #503471 would stay "inconclusive" on every single run
    indefinitely, never settling into the facts cache (see design_journal.md
    #28) and re-invoking the LLM phase pointlessly every time.

    NOTE: `date_created` is the MP's creation date, not "time of the most
    recent push" -- a diff that goes missing again after a later push (rare)
    could in theory hit the non-generating branch sooner than a fresh MP
    would. Good enough for now; revisit if that turns out to matter.

    The service-maintainer notification #30 asked for here (a human-
    actionable Launchpad-side problem, not something the contributor can
    fix) was built as design #48 -- but it fires from main.py's LLM phase
    (where `diff_text(lp_obj) is False` is observed exactly once per MP),
    not from this function, precisely because of the not-memoized note
    below.

    NOT memoized: up to four checks (conflicts, empty diff, changelog bug
    reference, stale version) can each hit this same missing-diff path for
    the same MP within one `triage_url` call, so the WARNING below prints up
    to four times per stuck MP per run (confirmed live, MP #503471) --
    `functools.lru_cache` was tried and reverted, since real launchpadlib
    `Entry` objects aren't hashable (`TypeError: unhashable type: 'Entry'`,
    caught live before this shipped) and an `id(lp_obj)`-keyed dict risks
    incorrect cache hits from id reuse after garbage collection across a
    long `--all` run. Repeated printing is harmless.
    """
    created = getattr(lp_obj, "date_created", None)
    if created is None:
        return True
    try:
        age = datetime.datetime.now(datetime.timezone.utc) - created
    except TypeError as e:
        logger.debug(
            "_diff_missing_is_still_generating: couldn't compute MP age (%s); "
            "assuming still generating.",
            e,
        )
        return True

    if age < _MISSING_DIFF_GRACE:
        logger.debug(
            "_diff_missing_is_still_generating: MP created %s ago (< %s); "
            "probably still generating.",
            age,
            _MISSING_DIFF_GRACE,
        )
        return True

    logger.warning(
        "preview_diff has been missing for %s (MP created %s) -- longer than "
        "Launchpad's diff generation should ever take. This likely means "
        "Launchpad hit a bug generating the diff and never retried. Treating "
        "as 'no diff data available' rather than retrying forever (a human "
        "should look at this MP directly).",
        age,
        created,
    )
    return False


def check_mp_conflicts(url, lp_obj, lp_client):
    """
    Check: Merge Conflicts
    Rejects MPs that have conflicts.

    `preview_diff` is fetched lazily by launchpadlib on first access -- a
    network/API failure there (or reading its `conflicts` attribute) would
    otherwise propagate straight out of this function and crash the whole
    triage run (a `--all` run would die mid-queue on a single transient
    failure). Returns None ("couldn't determine", see checks.py's general
    None/False convention -- e.g. _is_merge_proposal, check_stale_version)
    rather than letting that happen or guessing False ("no conflicts").

    A `preview_diff` that's cleanly None (no exception -- Launchpad simply
    hasn't produced one) is its own case, handled by
    `_diff_missing_is_still_generating`: None while within the grace period,
    False once it's clearly stuck (see that function's docstring).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type != "branch_merge_proposal":
        return False

    # Conflict info lives on the preview diff (the MP has no `has_conflicts`).
    # `conflicts` is a string listing conflicting files; empty means none.
    try:
        diff = getattr(lp_obj, "preview_diff", None)
        if diff is None:
            if _diff_missing_is_still_generating(lp_obj):
                return None
            return False
        conflicts = (getattr(diff, "conflicts", "") or "").strip()
    except Exception as e:
        logger.debug(
            "check_mp_conflicts: couldn't read preview_diff (%s); can't determine.",
            e,
        )
        return None
    logger.debug("check_mp_conflicts: conflicts=%r", conflicts)
    if conflicts:
        logger.info("[%s] has conflicts. Adding an incomplete finding.", url)
        return Finding(
            "incomplete",
            "This Merge Proposal has merge conflicts and cannot be cleanly "
            "merged. Please rebase your branch, resolve the conflicts, and "
            "push the updated branch.",
        )
    return False


_MERGE_BRANCH_RE = re.compile(r"merge", re.IGNORECASE)
_MERGE_BUG_TITLE_RE = re.compile(r"^(please\s+)?merge\b", re.IGNORECASE)


def _is_merge_proposal(lp_obj):
    """
    Best-effort, fail-safe-to-'not a merge' detection of a git-ubuntu "merge"
    (rebase onto a newer Debian revision) MP, as opposed to a plain fix or an
    SRU MP. Only merge MPs are required to target `debian/sid` or
    `debian/experimental` -- fix MPs and SRUs correctly target `ubuntu/devel`
    / `ubuntu/<series>`, and the old check bounced them unconditionally.

    Launchpad has no field that says "this MP is a merge", so this is a
    heuristic, validated against the live ~ubuntu-sponsors queue (2026-07-02,
    52 open MPs, seb128): every merge MP's source branch name contains
    "merge" (e.g. "merge/1.2-3", "merge-lp1234567-stonking"); every fix MP's
    doesn't -- zero mismatches. Checked first since `source_git_path` is
    already on the object (no extra API call).

    Falls back to linked-bug titles (git-ubuntu merge bugs are titled "Merge
    <pkg> from Debian ..." / "Please merge ...") for merge MPs that don't
    follow the branch-naming convention -- costs one extra API call
    (`lp_obj.bugs`), so only made when the cheap check didn't already decide.

    Both of those are naming *convention*, not proof: contributors/tooling
    call any "bump to a new upstream version" MP a "merge" colloquially even
    when it isn't a git-ubuntu rebase onto Debian. When the changelog diff is
    available, `_old_version_is_ubuntu_upload` overrides a branch/bug-title
    "yes" to "no" if the entry the new stanza sits on top of is already an
    Ubuntu upload (has an `ubuntuN` suffix) -- direct evidence this is a
    version bump done in Ubuntu, not a rebase onto a Debian revision
    (trigger: rust-sequoia-sq MP #508836, "merge-lp2161399-stonking"/"Please
    merge 1.4.0 into Stonking", but based on 1.3.1-10ubuntu1).

    Returns True/False/None: None means the branch name wasn't decisive and
    the `lp_obj.bugs` fallback call itself failed (a genuine API/network
    error), as opposed to succeeding and finding no merge-shaped bug title
    (real False). Callers must treat None as "couldn't determine" -- not
    "confirmed not a merge" -- since a network blip is retriable and a
    caller that persists this as a definitive False would incorrectly cache
    "not a merge" until the contributor changes something.
    """
    source_branch_name = getattr(lp_obj, "source_git_path", "") or ""
    if _MERGE_BRANCH_RE.search(source_branch_name):
        if _old_version_is_ubuntu_upload(lp_obj):
            logger.debug(
                "_is_merge_proposal: source branch %r looks like a merge "
                "branch, but the changelog diff shows it's based on a "
                "previous Ubuntu upload, not Debian; not a merge.",
                source_branch_name,
            )
        else:
            logger.debug(
                "_is_merge_proposal: source branch %r looks like a merge branch.",
                source_branch_name,
            )
            return True

    try:
        bugs = list(lp_obj.bugs)
    except Exception as e:
        logger.debug(
            "_is_merge_proposal: source branch %r isn't merge-shaped and "
            "linked bugs couldn't be checked (%s); can't determine.",
            source_branch_name,
            e,
        )
        return None

    for bug in bugs:
        if _MERGE_BUG_TITLE_RE.match(bug.title or ""):
            if _old_version_is_ubuntu_upload(lp_obj):
                logger.debug(
                    "_is_merge_proposal: linked bug %r looks like a merge "
                    "bug, but the changelog diff shows it's based on a "
                    "previous Ubuntu upload, not Debian; not a merge.",
                    bug.title,
                )
                continue
            logger.debug(
                "_is_merge_proposal: source branch %r isn't merge-shaped, "
                "but linked bug %r looks like a merge bug.",
                source_branch_name,
                bug.title,
            )
            return True

    logger.debug(
        "_is_merge_proposal: source branch %r and linked bug titles (%s) "
        "don't look like a merge; not a merge.",
        source_branch_name,
        [b.title for b in bugs],
    )
    return False


def _old_version_is_ubuntu_upload(lp_obj):
    """True if the changelog entry this MP's new stanza sits on top of
    already carries an `ubuntuN` suffix -- i.e. it's a previous Ubuntu
    upload, not a Debian one. None when the base version isn't visible in
    the diff context (short context, fetch failure): callers must not
    override a merge-shaped branch/bug-title name without this evidence."""
    old_version = _old_changelog_version(lp_obj)
    if old_version is None:
        return None
    return bool(_UBUNTU_SUFFIX_RE.search(old_version))


_CHANGELOG_HEADER_RE = re.compile(
    r"^(?P<pkg>\S+)\s+\((?P<version>[^)]+)\)\s+(?P<suite>[a-zA-Z][\w.-]*);\s*urgency="
)
_UBUNTU_SUFFIX_RE = re.compile(r"ubuntu\d+$", re.IGNORECASE)
_SOURCE_PACKAGE_FROM_URL_RE = re.compile(r"/\+source/(?P<pkg>[^/]+)/\+git/")


def _strip_ubuntu_suffix(version):
    """'1.2-3ubuntu1' -> '1.2-3' (keeps any epoch). None-safe."""
    if not version:
        return None
    return _UBUNTU_SUFFIX_RE.sub("", version)


def _source_package_from_mp(lp_obj):
    """Best-effort source package name from the MP's own URL
    ('.../+source/<pkg>/+git/...'). None if it can't be found."""
    for attr in ("web_link", "self_link"):
        url = getattr(lp_obj, attr, "") or ""
        match = _SOURCE_PACKAGE_FROM_URL_RE.search(url)
        if match:
            return match.group("pkg")
    return None


# One-entry memo for diff_text, (diff_self_link, result) or None.
# Checks 2/5/6 -- and, since #47, the LLM MP review -- each need the same
# diff content within a single item's triage; without this they re-fetched
# it independently -- doubling both the time (the two slowest checks in
# every timing capture, design_journal.md #33) and the exposure to librarian
# slow-trickle timeouts (seen live on grub2 #507575: check 5's fetch
# succeeded, check 6's identical re-fetch timed out seconds later,
# design_journal.md #37). Keyed on the preview diff's self_link -- a stable,
# hashable string that changes when the contributor pushes (new diff, new
# link), unlike the launchpadlib Entry itself (unhashable, see #30's
# reverted lru_cache) or id(lp_obj) (GC reuse risk). One entry only: checks
# for the same item run consecutively, so memory stays bounded and
# cross-item reuse is structurally impossible. Failures (None) are cached
# too, deliberately: the second caller re-attempting a fetch that just
# failed is exactly the compounding this exists to remove -- the item is
# inconclusive either way and retries next run (#28). The memo holds the
# FULL diff text (not the extracted changelog section, as pre-#47) so the
# LLM phase can reuse the same fetch.
_diff_text_cache = None


def reset_diff_lines_cache():
    """Drop the per-item diff-content memo. Called by main at the start of
    each item (hygiene; distinct real MPs can't share a diff self_link) and
    by the test suite between tests (fakes CAN reuse links like '/d/1')."""
    global _diff_text_cache
    _diff_text_cache = None


def diff_text(lp_obj):
    """The full preview-diff text for this MP, memoized per preview diff
    per item. Costs one extra API call (fetching the diff content itself,
    beyond the metadata check_mp_conflicts/check_empty_diff already use).

    Returns a str, or one of two different falsy values that callers must
    NOT treat interchangeably:
    - None: the diff itself couldn't be fetched (an exception reading
      diff_text -- typically a network/API failure -- or a missing
      preview_diff that's still within its generation grace period, see
      `_diff_missing_is_still_generating`). This is retriable -- a caller
      must propagate it as "couldn't determine", not as a confirmed negative.
    - False: preview_diff has been missing far longer than diff generation
      should ever take -- no diff data exists. A stable fact that won't
      change on retry (barring the contributor pushing new commits or
      Launchpad belatedly generating the diff -- both already caught by the
      facts-change gate, since a new/real diff changes the fingerprinted
      diff_id/diff_lines_count in facts.build_facts).
    """
    global _diff_text_cache
    try:
        diff = getattr(lp_obj, "preview_diff", None)
        key = getattr(diff, "self_link", None) if diff is not None else None
    except Exception:
        key = None
    if key is not None and _diff_text_cache and _diff_text_cache[0] == key:
        logger.debug("diff_text: reusing already-fetched diff content")
        return _diff_text_cache[1]
    result = _diff_text_fetch(lp_obj)
    if key is not None:
        _diff_text_cache = (key, result)
    return result


def _diff_text_fetch(lp_obj):
    diff = getattr(lp_obj, "preview_diff", None)
    if diff is None:
        if _diff_missing_is_still_generating(lp_obj):
            return None
        return False
    try:
        return diff.diff_text.open().read().decode(errors="replace")
    except Exception as e:
        logger.debug("diff_text: could not fetch diff text: %s", e)
        return None


def _changelog_diff_lines(lp_obj):
    """The unified-diff lines for the debian/changelog hunk in this MP's
    preview diff. Same None/False contract as `diff_text` (which this
    extracts from), with one addition: False also means the diff was
    fetched fine but has no debian/changelog section at all."""
    text = diff_text(lp_obj)
    if not isinstance(text, str):
        return text

    for section in re.split(r"^diff --git a/", text, flags=re.MULTILINE):
        if section.startswith("debian/changelog "):
            return section.splitlines()
    logger.debug("_changelog_diff_lines: no debian/changelog section in diff.")
    return False


def _debian_target_suite(lp_obj):
    """
    The Debian suite (in branch-name form: 'sid' or 'experimental') a merge
    MP should target, or None if it can't be determined -- callers fail safe
    to a generic message rather than guessing which of the two to name.

    Primary: diff-context. A merge prepends the new Ubuntu changelog entry to
    the top of debian/changelog, so the first unchanged (context) line below
    it is the header of the Debian entry the merge is based on -- same
    version modulo the trailing "ubuntuN", and its suite (unstable/
    experimental) is exactly the Debian suite to target (Debian has no
    experimental->sid auto-migration, so the suite a version was uploaded to
    is where it stays). No extra API call beyond fetching the diff text.

    Fallback: archive_lookup, only tried when diff-context didn't resolve
    it. Derives the Debian version from the proposed Ubuntu version (read
    from the diff's own added changelog header) and checks which suite(s)
    hold exactly that version.
    """
    lines = _changelog_diff_lines(lp_obj)
    new_version = None
    if lines:
        saw_added_entry = False
        for line in lines:
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                continue
            if line.startswith("+"):
                saw_added_entry = True
                if new_version is None:
                    match = _CHANGELOG_HEADER_RE.match(line[1:])
                    if match:
                        new_version = match.group("version")
                continue
            if saw_added_entry and line.startswith(" "):
                match = _CHANGELOG_HEADER_RE.match(line[1:])
                if match:
                    suite = match.group("suite").lower()
                    logger.debug("_debian_target_suite: diff-context suite=%r", suite)
                    return "sid" if suite == "unstable" else suite
                break  # first context line wasn't a changelog header; give up

    package = _source_package_from_mp(lp_obj)
    debian_base_version = _strip_ubuntu_suffix(new_version)
    if not package or not debian_base_version:
        logger.debug(
            "_debian_target_suite: diff-context inconclusive and archive_lookup "
            "fallback can't run (package=%r, debian_base_version=%r).",
            package,
            debian_base_version,
        )
        return None

    versions = archive_lookup.debian_versions(package)
    if not versions:
        logger.debug("_debian_target_suite: archive_lookup found nothing for %r.", package)
        return None

    matches = {
        suite
        for suite in ("unstable", "experimental")
        if versions.get(suite) == debian_base_version
    }
    logger.debug(
        "_debian_target_suite: archive_lookup fallback, debian_base_version=%r "
        "-> matching suites=%s",
        debian_base_version,
        matches,
    )
    if len(matches) == 1:
        suite = matches.pop()
        return "sid" if suite == "unstable" else suite
    return None


def _new_changelog_suite(lp_obj):
    """The suite word (series codename, or a Debian/placeholder value like
    'unstable'/'UNRELEASED') from this MP's new changelog entry header,
    read from the same stanza `_new_changelog_stanza_lines` isolates.
    Tolerant of `git`'s conflict markers showing up among the added lines
    (a merge-conflicted MP's preview diff can embed `<<<<<<<`/`=======`
    literally) -- those simply don't match the header regex and are
    skipped. None when the diff itself couldn't be fetched (retriable);
    '' when the stanza has no parseable header at all."""
    entry_lines = _new_changelog_stanza_lines(lp_obj)
    if entry_lines is None:
        return None
    for line in entry_lines:
        match = _CHANGELOG_HEADER_RE.match(line)
        if match:
            return match.group("suite").lower()
    return ""


_NON_SERIES_SUITES = {"unstable", "experimental", "unreleased"}


# #196: the pockets a git-ubuntu pocket branch falls back to, in order. A
# branch with nothing published in its own pocket follows the ones below it
# (e.g. `-proposed` with nothing staged is the same as `-updates`).
_POCKET_BRANCH_FALLBACK = {
    None: ("",),
    "security": ("-security", ""),
    "updates": ("-updates", "-security", ""),
    "proposed": ("-proposed", "-updates", "-security", ""),
}


def _pocket_branch_version(versions, suite, pocket):
    """#196: the version a pocket branch carries, from ubuntu_versions'
    {suite[-pocket]: version}: its own pocket's, else the first pocket
    below it that publishes; None when none does."""
    for suffix in _POCKET_BRANCH_FALLBACK[pocket]:
        if f"{suite}{suffix}" in versions:
            return versions[f"{suite}{suffix}"]
    return None


def _check_sru_target_series(url, lp_obj, lp_client):
    """Check 2b: an SRU-shaped MP (new changelog entry targets a stable
    series) must target that series' `ubuntu/<series>-devel` branch, not
    `ubuntu/devel` (the current devel series' branch) or another series'
    branch entirely.

    Trigger: krb5 MP #508796 -- source branch named
    'ubuntu/noble-devel-lp2161440' (a real noble fix, LP: #2161440),
    changelog entry for 'noble', but left targeting 'ubuntu/devel'
    (stonking). check_mp_conflicts reported merge conflicts, but that's a
    symptom of comparing noble content against unrelated devel history,
    not the root cause -- the branch mismatch is (seb128, 2026-07-23).

    This is a supplementary signal layered onto check_target_branch's
    merge-detection (which already has its own None for a genuine "can't
    determine"), so it fails safe to False -- not None -- whenever the
    new entry's suite isn't a genuine, confirmed Ubuntu series distinct
    from devel: an unreadable diff, Debian suites
    ('unstable'/'experimental'), 'UNRELEASED' placeholders, a failed
    devel-codename/supported-series lookup, and any suite not found in
    `supported_series_ordered` are all left alone rather than guessed at
    or forced into an indefinite retry.
    """
    suite = _new_changelog_suite(lp_obj)
    if not suite or suite in _NON_SERIES_SUITES:
        return False

    devel_name = archive_lookup.devel_codename(lp_client.lp)
    if devel_name is None:
        logger.debug("_check_sru_target_series: devel codename lookup failed.")
        return False
    if suite == devel_name:
        return False

    supported = archive_lookup.supported_series_ordered(lp_client.lp)
    if supported is None:
        logger.debug("_check_sru_target_series: supported-series lookup failed.")
        return False
    if suite not in {name for name, _ in supported}:
        logger.debug(
            "_check_sru_target_series: %r isn't a recognized supported series; not guessing.",
            suite,
        )
        return False

    target_branch_name = getattr(lp_obj, "target_git_path", "") or ""
    expected = f"refs/heads/ubuntu/{suite}-devel"
    if target_branch_name == expected:
        return False

    # #128 (live, xrdp MP #507677): the RIGHT series, just the plain
    # `ubuntu/<suite>` branch instead of `<suite>-devel`. They are not
    # aliases -- per the git-ubuntu uploads doc, `ubuntu/jammy` is the
    # release pocket as published while `jammy-devel` is the tip including
    # -updates and anything staged in -proposed -- but they point at the
    # same commit whenever nothing has been SRU'd since release, which is
    # the common case and was wrongly blocked. So: always say -devel is
    # the recommended target, but only block when the targeted branch is
    # actually behind in content (a newer version in another pocket).
    # #196 (live, roctracer MP #515016 targeting `resolute-proposed`): the
    # same goes for every pocket branch of the right series -- -updates,
    # -proposed, and -security too (seb128 with the security team: always
    # -devel, the changelog alone picks the landing pocket). Advice when
    # the branch isn't behind, a bounce when it is.
    pocket_match = re.fullmatch(
        rf"refs/heads/ubuntu/{re.escape(suite)}(?:-(?P<pocket>updates|proposed|security))?",
        target_branch_name,
    )
    if pocket_match:
        pocket = pocket_match.group("pocket")
        recommendation = (
            f"This Merge Proposal targets `{target_branch_name}`. The "
            f"recommended target is `{expected}`, which also includes any "
            "SRUs already in `-updates` (and anything staged in "
            "`-proposed`), so the change is based on what is actually "
            "published today -- see https://ubuntu.com/project/docs/"
            "contributors/advanced/handle-git-ubuntu-uploads/"
        )
        package = _source_package_from_mp(lp_obj)
        versions = (
            archive_lookup.ubuntu_versions(lp_client.lp, package, series_names=[suite])
            if package
            else None
        )
        if versions is None:
            logger.debug(
                "_check_sru_target_series: pocket lookup failed for %r; "
                "advising -devel without checking whether it's behind.",
                suite,
            )
            behind = None
        else:
            release = _pocket_branch_version(versions, suite, pocket)
            newest = _max_published_version(versions)
            behind = bool(
                release and newest and archive_lookup.version_compare(newest, release) > 0
            )
        if behind:
            logger.info(
                "[%s] targets the %r pocket branch, which is behind "
                "(%s vs %s). Adding an incomplete finding.",
                url,
                target_branch_name,
                release,
                newest,
            )
            return Finding(
                "incomplete",
                f"The branch this Merge Proposal targets "
                f"(`{target_branch_name}`) is behind: it carries `{release}` "
                f"while `{newest}` is already published, so this change "
                f"would be based on outdated content. Please target "
                f"`{expected}` instead -- it includes any SRUs already in "
                "`-updates` (and anything staged in `-proposed`) -- and "
                "rebase on it. See https://ubuntu.com/project/docs/"
                "contributors/advanced/handle-git-ubuntu-uploads/",
            )
        logger.info(
            "[%s] targets the %r pocket branch rather than "
            "-devel, but it isn't behind. Adding an advisory finding.",
            url,
            target_branch_name,
        )
        return Finding("question", f"{recommendation}.", kind="advisory")

    logger.info(
        "[%s] targets %r but its changelog entry is for %r; expected %r. "
        "Adding an incomplete finding.",
        url,
        target_branch_name,
        suite,
        expected,
    )
    return Finding(
        "incomplete",
        f"This Merge Proposal's changelog entry targets `{suite}`, but the "
        f"MP itself targets `{target_branch_name}` instead of `{expected}`. "
        "Please update the target branch to match the series you're fixing "
        "-- this is very likely also the cause of any reported merge "
        "conflicts, since the branch is being compared against the wrong "
        "history.",
    )


def check_target_branch(url, lp_obj, lp_client):
    """
    Check 2: Target Branch
    Rejects merge MPs (rebase onto a newer Debian revision) that target
    `ubuntu/devel` directly instead of `debian/sid`/`debian/experimental`,
    and SRU-shaped MPs (changelog entry for a stable series) that target
    the wrong series branch -- see _check_sru_target_series.

    Returns True/False/None like every check, but None specifically means
    _is_merge_proposal's `lp_obj.bugs` fallback call failed -- genuinely
    "couldn't determine", not "confirmed not a problem". The SRU-series
    sub-check (_check_sru_target_series) is purely supplementary and fails
    safe to False on any lookup failure of its own -- see its docstring.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type != "branch_merge_proposal":
        return False

    is_merge = _is_merge_proposal(lp_obj)
    if is_merge is None:
        logger.debug(
            "check_target_branch: couldn't determine whether this is a "
            "merge MP; leaving for retry rather than guessing."
        )
        return None
    if not is_merge:
        logger.debug(
            "check_target_branch: not a merge MP; checking for an SRU "
            "targeting the wrong series branch."
        )
        return _check_sru_target_series(url, lp_obj, lp_client)

    target_branch_name = getattr(lp_obj, "target_git_path", "") or ""
    logger.debug("check_target_branch: merge MP, target_git_path=%r", target_branch_name)

    if "debian/" not in target_branch_name:
        suite = _debian_target_suite(lp_obj)
        logger.debug("check_target_branch: suggested target suite=%r", suite)
        target_phrase = (
            f"`debian/{suite}`"
            if suite
            else (
                "`debian/sid` (or `debian/experimental`, matching the "
                "Debian suite you uploaded to)"
            )
        )
        logger.info(
            "[%s] is a merge MP incorrectly targeting %r. Adding an incomplete finding.",
            url,
            target_branch_name,
        )
        return Finding(
            "incomplete",
            "This Merge Proposal is a merge (rebase onto a newer Debian "
            f"revision) but targets `ubuntu/devel`. According to our workflow, "
            f"merge MPs should target {target_phrase} instead (workaround for "
            "LP: #1976112). Please update the target branch. See "
            "https://ubuntu.com/project/docs/contributors/merging/git-ubuntu-merge-proposal/#merge-git-ubuntu-merge-proposal",
        )

    return False


def check_empty_diff(url, lp_obj, lp_client):
    """
    Check 4: Empty Diff
    Rejects MPs where the diff is empty (already landed).

    Same rationale as check_mp_conflicts for the try/except: `preview_diff`
    is fetched lazily, so a network/API failure reading it must return None
    ("couldn't determine"), not crash the run or guess False. A cleanly-None
    `preview_diff` (no exception -- see `_diff_missing_is_still_generating`)
    is None while within the grace period, False once it's clearly stuck.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type != "branch_merge_proposal":
        return False

    try:
        diff = getattr(lp_obj, "preview_diff", None)
        if diff is None:
            if _diff_missing_is_still_generating(lp_obj):
                return None
            return False
        diff_lines_count = getattr(diff, "diff_lines_count", -1)
    except Exception as e:
        logger.debug(
            "check_empty_diff: couldn't read preview_diff (%s); can't determine.",
            e,
        )
        return None

    logger.debug("check_empty_diff: diff_lines_count=%s", diff_lines_count)
    if diff_lines_count == 0:
        comment = (
            "Thanks for your contribution! The proposed change seems to "
            "have landed in the target Vcs, "
            "so the merge request can be closed."
        )
        logger.info(
            "[%s] has an empty diff. Commenting (no status write -- git-ubuntu "
            "MPs don't accept it; a human closes this out).",
            url,
        )
        lp_client.comment(lp_obj, comment)

        return True

    return False


_LP_BUG_BLOCK_RE = re.compile(r"LP:?\s*(#\d+(?:\s*,\s*#\d+)*)", re.IGNORECASE)
_BUG_NUM_RE = re.compile(r"#(\d+)")


def _new_changelog_stanza_lines(lp_obj):
    """Content lines (leading '+' stripped) of the *new* debian/changelog
    stanza this MP adds.

    Bounded to the *first* changelog stanza only (stops at the second entry
    header found among the added lines). This matters more than it sounds:
    a git-ubuntu merge's diff can show far more than just the new entry as
    "+" -- confirmed live against a real merge MP where 1472 of 1697
    debian/changelog diff lines were "+", i.e. most of the file's history,
    not a clean top-of-file insert (git couldn't produce a smaller diff
    against the diverged history). Without this bound we'd sweep in
    long-since dead, unrelated content from entries several merges back.

    Propagates _changelog_diff_lines's None/False distinction (see its
    docstring): None means the diff itself couldn't be fetched (retriable,
    "couldn't determine"); an empty list means the diff was read fine but
    has no debian/changelog section, or has one with nothing added to it
    (stable fact, safe to treat as "nothing to check")."""
    lines = _changelog_diff_lines(lp_obj)
    if lines is None:
        return None
    if lines is False:
        return []
    added = [line[1:] for line in lines if line.startswith("+") and not line.startswith("+++")]
    entry_lines = []
    headers_seen = 0
    for line in added:
        if _CHANGELOG_HEADER_RE.match(line):
            headers_seen += 1
            if headers_seen > 1:
                break
        entry_lines.append(line)
    return entry_lines


def _lp_bug_numbers_from_new_changelog_entry(lp_obj):
    """LP bug numbers cited in the *new* changelog entry (e.g. '(LP:
    #1234567)', also matches the colon-less 'LP #1234567' / 'LP#1234567'
    forms seen in "Remaining changes" bullets, possibly several
    comma-separated), or None if the diff itself couldn't be fetched
    (retriable -- see _changelog_diff_lines). An empty set (not None)
    means the diff was read fine -- whether or not it touches
    debian/changelog at all -- and the new entry (if any) cites no bug."""
    entry_lines = _new_changelog_stanza_lines(lp_obj)
    if entry_lines is None:
        return None
    return _lp_bug_numbers_from_text("\n".join(entry_lines))


def _lp_bug_numbers_from_text(text):
    """LP bug numbers cited in a changelog-entry text -- the extraction
    core shared by the MP path above and the attachment path (#63)."""
    numbers = set()
    for block in _LP_BUG_BLOCK_RE.findall(text):
        numbers.update(int(n) for n in _BUG_NUM_RE.findall(block))
    return numbers


def _proposed_changelog_entry(lp_obj):
    """(version, full_entry_text) for the new (top) debian/changelog stanza
    this MP adds, as read from the diff -- see _new_changelog_stanza_lines
    for the first-stanza bound.

    version is one of three kinds of value, which callers must not treat
    interchangeably:
    - a version string: found it.
    - None: the diff itself couldn't be fetched -- retriable, "couldn't
      determine" (see _changelog_diff_lines).
    - False: the diff was read fine but has no debian/changelog section, or
      its first added block isn't a recognizable changelog header -- a
      stable fact about this MP's diff content.
    entry_text is the full stanza text when version is a string, else None.
    """
    entry_lines = _new_changelog_stanza_lines(lp_obj)
    if entry_lines is None:
        return None, None
    if not entry_lines:
        return False, None
    match = _CHANGELOG_HEADER_RE.match(entry_lines[0])
    if not match:
        return False, None
    return match.group("version"), "\n".join(entry_lines)


def _first_changelog_stanza_text(text):
    """The first stanza (topmost entry) of a plain-text debian/changelog
    file, e.g. as fetched from archive_lookup.changelog_text(). Stops at
    the second header line found, same bounding rule as
    _new_changelog_stanza_lines (a published changelog is the whole file's
    history, not just the latest entry)."""
    headers_seen = 0
    stanza = []
    for line in text.splitlines():
        if _CHANGELOG_HEADER_RE.match(line):
            headers_seen += 1
            if headers_seen > 1:
                break
        stanza.append(line)
    return "\n".join(stanza)


def _normalize_changelog_entry(text):
    """Whitespace-tolerant form of a changelog stanza for equality
    comparison (trailing whitespace per line, and leading/trailing blank
    lines, shouldn't count as a content difference)."""
    return "\n".join(line.rstrip() for line in text.strip("\n").splitlines())


_LP_REF_RE = re.compile(r"LP:\s*#(\d+)(?:\s*,\s*#(\d+))*", re.IGNORECASE)
_SAME_UPLOAD_LINE_RATIO = 0.85


def _lp_refs(text):
    return set(re.findall(r"#(\d+)", " ".join(m.group(0) for m in _LP_REF_RE.finditer(text))))


def _same_upload(proposed_entry, other_entry, creator=None, author=None):
    """#191: is `other_entry` (the archive's or the queue's stanza for the
    same version) this proposal's upload? Sponsors often touch the
    changelog before uploading (live: libvirt MP #513129, `d/p/u/` fixed to
    `d/p/u-aa/`), so exact equality is too strict. In order:
    - identical apart from whitespace and the trailer: yes;
    - the upload was created by the proposal's author: yes;
    - same header, same `LP: #` references, same number of lines, and
      every line nearly identical: yes;
    - otherwise no (the same-version collision bounce)."""
    mine = _normalize_changelog_entry(_strip_changelog_trailer(proposed_entry))
    theirs = _normalize_changelog_entry(_strip_changelog_trailer(other_entry))
    if mine == theirs:
        return True
    if creator and author and creator == author:
        logger.debug("_same_upload: changelog edited, but the upload is the author's own.")
        return True
    a, b = mine.splitlines(), theirs.splitlines()
    if not a or len(a) != len(b) or a[0] != b[0] or _lp_refs(mine) != _lp_refs(theirs):
        return False
    close = all(
        x == y or difflib.SequenceMatcher(None, x, y).ratio() >= _SAME_UPLOAD_LINE_RATIO
        for x, y in zip(a, b)
    )
    if close:
        logger.debug("_same_upload: only small per-line edits; the same upload.")
    return close


def _strip_changelog_trailer(text):
    """Drop a stanza's ' -- maintainer <email>  date' trailer line(s). A
    queued upload's .changes Changes field carries the stanza WITHOUT the
    trailer, so comparing it against a debian/changelog stanza must ignore
    the trailer on both sides (design_journal.md #56)."""
    return "\n".join(line for line in text.splitlines() if not line.startswith(" -- "))


def _bug_targets_package(bug, package):
    """True if any task on `bug` is against `package` -- a bug page can
    legitimately list several packages/projects, so any single match is
    enough (matches 'pkg (Ubuntu)', 'pkg (Debian)', 'pkg (Ubuntu <Series>)',
    or a bare project name equal to `package`)."""
    for task in bug.bug_tasks:
        name = task.bug_target_name or ""
        if name == package or name.startswith(f"{package} ("):
            return True
    return False


def check_changelog_bug_reference(url, lp_obj, lp_client):
    """
    Check: changelog LP bug reference sanity.

    A git-ubuntu changelog entry commonly cites an LP bug, e.g.
    '(LP: #1234567)'. If that bug isn't reported against this source
    package at all, it's very likely a copy-paste/typo'd bug number that
    would otherwise ship into the released changelog permanently -- warn so
    a human can double-check before sponsoring.

    Fail-safe: an unidentifiable source package or no bug reference cited
    (diff read fine, nothing to check) -> skip, definitively nothing wrong.
    An unreadable diff, or every cited bug's lookup failing -> return None
    ("couldn't determine", retriable) rather than a clean False, so a
    network blip doesn't get cached as "no problem" forever -- see
    _changelog_diff_lines and _is_merge_proposal's docstrings for the same
    None/False distinction elsewhere in this module. A confirmed mismatch
    always fires (True) even if some *other* cited bug's lookup failed --
    we already have a definite problem to report.

    Bug-side parity (#63): the same rule applies to the new changelog
    entry inside a debdiff attached to a bug -- see
    _changelog_bug_reference_bug.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        return _changelog_bug_reference_bug(url, bug, lp_client)
    if resource_type != "branch_merge_proposal":
        return False

    package = _source_package_from_mp(lp_obj)
    if not package:
        logger.debug(
            "check_changelog_bug_reference: could not determine source package; skipping."
        )
        return False

    bug_numbers = _lp_bug_numbers_from_new_changelog_entry(lp_obj)
    if bug_numbers is None:
        logger.debug("check_changelog_bug_reference: diff unreadable; can't determine.")
        return None
    if not bug_numbers:
        logger.debug(
            "check_changelog_bug_reference: no LP bug reference in the new "
            "changelog entry; skipping."
        )
        return False

    return _bug_reference_verdict(url, "the changelog", bug_numbers, package, lp_client)


def _bug_reference_verdict(url, where, bug_numbers, package, lp_client, host_bug=None):
    """The shared verification tail of the changelog bug-reference check
    (#63): load each cited bug, compare against `package`, and turn the
    result into a Finding/False/None with the docstring's fail-safe
    semantics. `host_bug`, when given (the attachment path), short-cuts
    a citation of the very bug under triage -- we already hold it, no
    extra API call."""
    mismatched = []
    host_mismatched = False
    lookup_failed = False
    host_id = getattr(host_bug, "id", None) if host_bug is not None else None
    for number in sorted(bug_numbers):
        if number == host_id:
            # #149: citing the bug the debdiff is attached to can't be a
            # typo'd number -- a mismatch there means the bug's task is on
            # another package name (or the debdiff is for the wrong one),
            # which gets its own, non-blocking note below.
            if not _bug_targets_package(host_bug, package):
                host_mismatched = True
            continue
        else:
            try:
                bug = lp_client.lp.bugs[number]
            except Exception as e:
                logger.debug(
                    "check_changelog_bug_reference: could not load bug #%s "
                    "(%s); skipping it rather than guessing.",
                    number,
                    e,
                )
                lookup_failed = True
                continue
        if not _bug_targets_package(bug, package):
            mismatched.append(number)

    logger.debug(
        "check_changelog_bug_reference: package=%r cited=%s mismatched=%s lookup_failed=%s",
        package,
        sorted(bug_numbers),
        mismatched,
        lookup_failed,
    )
    if not mismatched:
        if host_mismatched:
            return _host_bug_package_mismatch(url, host_bug, package)
        if lookup_failed:
            logger.debug(
                "check_changelog_bug_reference: couldn't verify every cited bug; can't determine."
            )
            return None
        return False

    bug_list = ", ".join(f"LP: #{n}" for n in mismatched)
    logger.info(
        "[%s] changelog cites %s, not reported against %r. Adding an incomplete finding.",
        url,
        bug_list,
        package,
    )
    return Finding(
        "incomplete",
        f"The bug reference(s) in {where} ({bug_list}) don't appear to "
        f"be reported against `{package}`. Please double-check the bug "
        "number(s) are correct.",
    )


def _host_bug_package_mismatch(url, bug, package):
    """#149: the debdiff cites the very bug it is attached to, but that
    bug has no task on the debdiff's package -- typically the task was
    filed under another source name (bug #2009138: `oslo.messaging` vs
    `python-oslo.messaging`). The number is right, so "double-check the
    bug number" (which bounced that bug) is the wrong advice; and the bot
    can't tell whether the task or the debdiff is the wrong side, so it
    asks rather than blocks."""
    ubuntu = sorted(
        {
            name.split(" (", 1)[0]
            for name in (t.bug_target_name or "" for t in bug.bug_tasks)
            if " (Ubuntu" in name
        }
    )
    if ubuntu:
        filed = "This bug's Ubuntu task is filed against " + ", ".join(f"`{n}`" for n in ubuntu)
    else:
        filed = "This bug has no Ubuntu task"
    logger.info(
        "[%s] the debdiff cites its own bug, which has no task on %r. Adding a verify finding.",
        url,
        package,
    )
    return Finding(
        "question",
        f"{filed}, but the attached debdiff is for `{package}`, so uploading it "
        "won't close the bug automatically. If the debdiff is for the right "
        f"package, the task needs moving to `{package}` (a sponsor can do this "
        "when uploading).",
        kind="verify",
    )


def _changelog_bug_reference_bug(url, bug, lp_client):
    """
    The bug-side path of the changelog bug-reference check (#63): reads
    the new changelog entry from the newest usable patch/debdiff
    attachment (attachments.review_target -- memoized, free when Check 8
    already fetched it) and verifies its LP: #nnn citations the same way
    the MP path does.

    The package comes from the entry's own header (that's what would be
    uploaded). A plain patch has no changelog entry, so it -- like a
    debdiff citing no bug -- skips naturally; no debdiff/patch
    classification needed. Citing the host bug itself (the common case)
    is checked against the bug object we already hold.

    Returns an incomplete Finding, False, or None (attachment fetch or a
    cited bug's lookup failed with nothing confirmed -- retriable).
    """
    target = attachments.review_target(bug)
    if target is None:
        return None
    if target is False:
        return False
    _attachment, text = target

    stanza = llm_reviewer._new_changelog_stanza(text)
    if not stanza:
        logger.debug(
            "_changelog_bug_reference_bug: no new changelog entry in the attachment; skipping."
        )
        return False
    header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
    if not header:
        logger.debug("_changelog_bug_reference_bug: unparseable entry header; skipping.")
        return False
    package = header.group("pkg")

    bug_numbers = _lp_bug_numbers_from_text(stanza)
    if not bug_numbers:
        logger.debug("_changelog_bug_reference_bug: entry cites no bug; skipping.")
        return False

    return _bug_reference_verdict(
        url,
        "the attached debdiff's changelog",
        bug_numbers,
        package,
        lp_client,
        host_bug=bug,
    )


_RECENT_UPLOAD_GRACE = datetime.timedelta(hours=24)

# git-ubuntu's per-series "tip" branches are named 'ubuntu/<series>-devel'
# (e.g. 'ubuntu/noble-devel' for an SRU targeting noble), distinct from the
# single 'ubuntu/devel' branch that tracks the archive's actual development
# series. Matches either shape; non-greedy so '-devel' is stripped when
# present rather than swallowed into the series name.
# Accepts the git-ubuntu pocket branches too (ubuntu/jammy-updates, ...):
# whatever the branch-choice merits (backlog 5e), the SERIES such a target
# names is unambiguous, and comparing against anything else is wrong --
# found live on nano MP #508284 (#84), a jammy SRU targeting
# ubuntu/jammy-updates that stale-version compared against devel.
_TARGET_SERIES_RE = re.compile(
    r"ubuntu/(?P<series>[a-z0-9.]+?)"
    r"(?:-(?:devel|proposed|updates|security|backports))?$"
)


def _target_ubuntu_series(lp_obj, lp):
    """The Ubuntu series this MP's changes actually target: 'noble' for
    'refs/heads/ubuntu/noble-devel' (an SRU), the current devel codename
    (e.g. 'stonking') for 'refs/heads/ubuntu/devel' or any target that
    doesn't parse as 'ubuntu/<series>' at all (a Debian merge MP not yet
    retargeted to debian/*, which still lands via devel -- see #27).

    Found live (design_journal.md #41): check_stale_version previously
    always compared against the current devel series regardless of what
    the MP actually targets, which wrongly flagged a real SRU (MP #504085,
    targeting noble) as 'older than devel' when devel (an unrelated,
    unreleased series) was simply never the right comparison at all.

    None only when devel_codename() itself fails -- retriable, not a guess.
    """
    target = getattr(lp_obj, "target_git_path", "") or ""
    match = _TARGET_SERIES_RE.search(target)
    series = match.group("series") if match else None
    if series and series != "devel":
        return series
    return archive_lookup.devel_codename(lp)


def _max_published_version(versions):
    """The highest version among a {suite: version} dict (see
    archive_lookup.ubuntu_versions) -- checks every pocket present for the
    series (release, updates, security, proposed), not just release/
    proposed, since for a stable series any of updates/security/proposed
    can be the one currently ahead. None if nothing is published (a stable,
    structural fact -- distinct from the lookup itself failing, which
    ubuntu_versions already signals by returning None for the whole dict,
    checked by the caller before this is ever called)."""
    highest = None
    for version in versions.values():
        if highest is None or archive_lookup.version_compare(version, highest) > 0:
            highest = version
    return highest


def check_stale_version(url, lp_obj, lp_client):
    """
    Check: proposed version vs. archive.

    Compares the version in the MP's new (top) debian/changelog entry
    against what's currently published for this package in the series the
    MP actually targets -- the current devel series for an
    'ubuntu/devel'-targeting MP (including a Debian merge MP still
    targeting debian/*, which lands via devel per #27), or the specific
    stable series for an SRU targeting 'ubuntu/<series>-devel' (see
    _target_ubuntu_series). Checks every pocket published for that series
    (release, updates, security, proposed) and takes the highest version,
    not just release-or-proposed -- whichever pocket is actually ahead is
    what a new upload would land behind (design_journal.md #41: comparing
    an SRU against the unrelated devel series produced a false "stale"
    bounce live).

    1. proposed > archive: nothing to do, this is the normal case.
    2. proposed < archive: normally means someone else's upload already
       landed with a higher version while this MP sat in the queue --
       needs a rebase. But first (design_journal.md #43, found live: MP
       #505086, backport-iwlwifi-dkms): check whether the exact PROPOSED
       version was ever published at all (any status -- Published or
       since Superseded/Deleted). If so, this MP's own change already
       landed and was later superseded by unrelated, newer work -- "please
       rebase" would be the wrong message; instead this runs the same
       content comparison as case 3 against that historical publication
       (3a/3b below apply identically), since the version being older than
       the current archive max doesn't mean it was never uploaded. Only
       when no publication of the exact proposed version exists at all
       does this fall through to the original "needs a rebase" bounce.
    3. proposed == archive: a publication with this exact version already
       exists. Fetch its changelog (SourcePackagePublishingHistory.
       changelogUrl()) and compare content against the proposed entry:
       3a. same content -> this MP's change was already uploaded. If the
           publication is younger than _RECENT_UPLOAD_GRACE, defer instead
           of commenting: git-ubuntu's own importer will notice the merge
           landed and auto-close the MP itself once it catches up, which
           can take a while -- commenting "this can be closed" immediately
           risks doing so right as (or just before) Launchpad closes it on
           its own. Once the publication is old enough that auto-close
           would have already happened if it were going to, comment as
           normal.
       3b. different content -> a *different* upload reused the same
           version number; needs a rebase (new version). Not deferred --
           there's nothing for git-ubuntu's importer to reconcile here, the
           content genuinely differs regardless of how long ago the archive
           upload landed.

    Bug-side parity (#65): the same comparison runs for a debdiff
    attached to a bug -- see _stale_version_bug. The verdict core
    (_stale_version_verdict) is shared; only the input gathering and the
    already-landed handling (_classify_against_publication vs its _bug
    sibling) differ.

    Fail-safe throughout, but distinguishes two kinds of "nothing to
    report" (see _changelog_diff_lines / _is_merge_proposal's docstrings
    for the same distinction elsewhere in this module):
    - a stable, structural fact (e.g. this MP's diff genuinely has no
      parseable changelog version, or genuinely nothing is published for
      this package yet) -> False, safe to cache.
    - an actual lookup/fetch failure (diff unreadable, devel series
      lookup failed, archive lookup failed, publication record or its
      changelog couldn't be fetched) -> None, "couldn't determine" --
      retriable, must NOT be cached as a clean pass. This is what a
      transient network blip on any of these calls looks like; treating
      it as a plain False would silently and permanently suppress this
      check for that MP the moment main.py persists facts on whatever
      conclusive state the pipeline falls through to.

    Returns a Finding (2, 3b -- an incomplete-tier "needs rebasing" point
    for the aggregated comment, design_journal.md #31), "done" (3a, old
    enough -- closing tier, posts its own terse comment), "pending" (3a,
    too recent -- deliberately deferred), "queued" (already uploaded and
    waiting in the target series' upload queue for archive review, #55 --
    deferred silently until it publishes and becomes "done"), False (1, or
    a structural non-applicability), or None (a lookup/fetch failure) --
    unlike every other check in this module, a fired result here can mean
    several different outcomes, so the caller (main.py) needs to know which.
    "pending", "queued" and None are all outcomes the caller must NOT persist a
    facts snapshot for: nothing about the MP itself changes while we wait
    (out the grace period, or for the next retry), so persisting facts
    here would make the top-level "facts unchanged -> skip" gate
    permanently skip re-checking this URL.
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        return _stale_version_bug(url, bug, lp_client)
    if resource_type != "branch_merge_proposal":
        return False

    package = _source_package_from_mp(lp_obj)
    proposed_version, proposed_entry = _proposed_changelog_entry(lp_obj)
    logger.debug(
        "check_stale_version: package=%r proposed_version=%r",
        package,
        proposed_version,
    )
    if not package:
        return False
    if proposed_version is None:
        logger.debug("check_stale_version: diff unreadable; can't determine.")
        return None
    if not proposed_version:
        return False

    target_series = _target_ubuntu_series(lp_obj, lp_client.lp)
    if not target_series:
        logger.debug("check_stale_version: couldn't determine the target series; can't determine.")
        return None

    def classify(version, pub):
        return _classify_against_publication(
            url, lp_obj, lp_client, package, version, proposed_entry, pub
        )

    return _stale_version_verdict(
        url,
        lp_client,
        package,
        proposed_version,
        proposed_entry,
        target_series,
        classify,
    )


def _stale_version_verdict(
    url,
    lp_client,
    package,
    proposed_version,
    proposed_entry,
    target_series,
    classify,
):
    """The input-source-independent core of the stale-version check (#65):
    archive comparison, the upload-queue race (#55/#56), the historical-
    publication rescue (#43). `classify(version, pub)` handles the
    "exact version already published" outcome -- _classify_against_
    publication for MPs (grace defer, rich-history diagnosis), its _bug
    sibling for debdiffs on bugs. Return-value contract is
    check_stale_version's."""
    versions = archive_lookup.ubuntu_versions(lp_client.lp, package, series_names=[target_series])
    if versions is None:
        logger.debug("check_stale_version: archive lookup failed; can't determine.")
        return None
    archive_version = _max_published_version(versions)
    logger.debug(
        "check_stale_version: target_series=%s versions=%s -> using %r",
        target_series,
        versions,
        archive_version,
    )
    if not archive_version:
        return False

    cmp = archive_lookup.version_compare(proposed_version, archive_version)
    logger.debug(
        "check_stale_version: proposed=%r archive=%r cmp=%d",
        proposed_version,
        archive_version,
        cmp,
    )
    if cmp > 0:
        # Newer than anything published -- but it may already have been
        # uploaded and be sitting in the series' upload queue (Unapproved /
        # New / Accepted), where it's invisible to the publication lookups
        # above. Typical for an SRU awaiting SRU-team review (design #55,
        # found live: libp11 MP #507660 sat in noble's Unapproved queue
        # while the bot spent an LLM review concluding "ready for a
        # sponsor"). At that point sponsoring is done -- queue review isn't
        # the sponsors' job -- so nothing should be posted and no LLM
        # tokens spent; once the queue accepts and publishes it, the
        # cmp == 0 path below closes the MP out as usual.
        queued = archive_lookup.upload_in_queue(
            lp_client.lp, package, target_series, proposed_version
        )
        if queued is None:
            logger.debug("check_stale_version: upload-queue lookup failed; can't determine.")
            return None
        if queued:
            # Same version doesn't prove same upload: SRU version increments
            # are convention-fixed, so an independent SRU racing this MP
            # would pick the very same version number (seb128, design #56).
            # Tell them apart by changelog content, same idea as
            # _classify_against_publication -- the queue .changes' Changes
            # field carries the new stanza (sans the ' -- ' trailer, so the
            # trailer is ignored on both sides).
            queue_entry = archive_lookup.queue_changes_text(queued)
            if queue_entry is None:
                logger.debug(
                    "check_stale_version: couldn't read the queued upload's "
                    "Changes field; can't determine whose upload it is."
                )
                return None
            same_content = _same_upload(proposed_entry, queue_entry)
            if not same_content:
                logger.info(
                    "[%s] version %r is waiting in the %s upload queue with "
                    "DIFFERENT content -- a same-version race. Adding an "
                    "incomplete finding.",
                    url,
                    proposed_version,
                    target_series,
                )
                return Finding(
                    "incomplete",
                    f"An upload with the same version (`{proposed_version}`) "
                    "but different content is already waiting in the "
                    f"{target_series} upload queue. Your change needs to be "
                    "rebased (with a new version number) and resubmitted.",
                )
            logger.info(
                "[%s] version %r is already waiting in the %s upload queue "
                "with matching content; nothing left to sponsor while it "
                "awaits archive review.",
                url,
                proposed_version,
                target_series,
            )
            return "queued"
        return False

    if cmp < 0:
        # Before assuming "someone else's newer upload landed, please
        # rebase": check whether the exact PROPOSED version was ever
        # published for this package (any status -- Published or since
        # Superseded/Deleted). If it was, this MP's own change already
        # landed at some point and was later superseded by unrelated,
        # newer work -- "please rebase" is the wrong message; "already
        # uploaded, this MP can be closed" is (design_journal.md #43,
        # found live: MP #505086, backport-iwlwifi-dkms, where the
        # currently-Superseded archive record for the exact proposed
        # version matched its content).
        historical_pub = archive_lookup.published_source(
            lp_client.lp, package, target_series, proposed_version, status=None
        )
        if historical_pub is not None:
            outcome = classify(proposed_version, historical_pub)
            if outcome is not None:
                return outcome
            # Publication exists but its changelog couldn't be fetched --
            # genuinely can't determine whether this is a stale rebase or
            # an already-landed change; don't guess either way.
            return None

        logger.info(
            "[%s] proposes %r, older than the archive's %r. Adding an incomplete finding.",
            url,
            proposed_version,
            archive_version,
        )
        return Finding(
            "incomplete",
            f"The proposed version (`{proposed_version}`) is older than the "
            f"one already in the archive (`{archive_version}` in "
            f"{target_series}). Please rebase on top of the current archive "
            "version.",
        )

    # cmp == 0: same version already published. Tell "this MP's own change,
    # already uploaded" apart from "an unrelated upload reused the version
    # number" by comparing changelog content.
    pub = archive_lookup.published_source(lp_client.lp, package, target_series, archive_version)
    if pub is None:
        # ubuntu_versions() just confirmed a publication with this exact
        # version exists, so this is almost certainly a lookup hiccup, not a
        # genuine "no such publication" -- can't determine, don't cache.
        logger.debug(
            "check_stale_version: version %r already published but couldn't "
            "load the publication record; can't determine.",
            archive_version,
        )
        return None

    outcome = classify(archive_version, pub)
    # None here means the changelog fetch failed -- correctly propagates as
    # "couldn't determine" (see this function's own docstring/return-value
    # contract), same as every other lookup-failure path in this module.
    return outcome


def _classify_against_publication(url, lp_obj, lp_client, package, version, proposed_entry, pub):
    """
    Given an existing publication `pub` of exactly `version`, compare its
    changelog content against `proposed_entry` and post the appropriate
    comment. Shared by check_stale_version's cmp==0 path (the current
    archive version matches the proposal) and its cmp<0 path (the proposal
    is older than the archive, but was itself published and later
    superseded -- design_journal.md #43).

    Returns "done" (matching content -- this MP's change already landed;
    posts its own closing comment), a Finding (different content -- a
    genuine version collision, needs a rebase with a new version number;
    contributed to the aggregated comment per design_journal.md #31),
    "pending" (matching content but the publication is too recent -- see
    _RECENT_UPLOAD_GRACE), or None if the changelog itself couldn't be
    fetched (retriable).
    """
    archive_text = archive_lookup.changelog_text(pub)
    if archive_text is None:
        logger.debug("check_stale_version: couldn't fetch the archive changelog; can't determine.")
        return None

    archive_entry = _first_changelog_stanza_text(archive_text)
    same_content = _same_upload(
        proposed_entry,
        archive_entry,
        creator=getattr(pub, "package_creator_link", None),
        author=getattr(lp_obj, "registrant_link", None),
    )
    logger.debug(
        "check_stale_version: version %r already published (status=%s); content matches=%s",
        version,
        getattr(pub, "status", "?"),
        same_content,
    )

    if same_content:
        # #121 (live, rust-coreutils MP #511575): the grace defer, the #49
        # rich-history diagnosis and the #48 "importer didn't auto-close"
        # ping all assume git-ubuntu will auto-close the MP. A debian/*-
        # targeted MP never lands on its target branch, so none of them
        # apply: just say it's uploaded and can be closed.
        target = getattr(lp_obj, "target_git_path", "") or ""
        if _DEBIAN_MERGE_TARGET_RE.search(target):
            logger.info(
                "[%s] version %r already published with matching content; "
                "debian/* target, so no autoclose expected. Commenting.",
                url,
                version,
            )
            lp_client.comment(
                lp_obj,
                "Thanks for your contribution! This change was already "
                f"uploaded to the archive as `{package} {version}` "
                f"({archive_lookup.published_source_url(package, version)}), "
                "so this merge proposal can be closed.",
            )
            # The bot can't set queue_status on git-ubuntu MPs (#25), and
            # nothing will close this one on its own -- ask the git-ubuntu
            # maintainers to (seb128).
            notify.notify(
                f":information_source: {url} targets `{target}` and was "
                f"uploaded as `{package} {version}`; git-ubuntu doesn't "
                "auto-close debian/* MPs, so it needs to be closed manually."
            )
            return "done"

        date_published = getattr(pub, "date_published", None)
        if date_published is not None:
            try:
                age = datetime.datetime.now(datetime.timezone.utc) - date_published
            except TypeError as e:
                logger.debug(
                    "check_stale_version: couldn't compute upload age (%s); "
                    "proceeding without deferring.",
                    e,
                )
                age = None
            if age is not None and age < _RECENT_UPLOAD_GRACE:
                logger.debug(
                    "check_stale_version: version %r published %s ago (< %s); "
                    "deferring -- git-ubuntu's importer may auto-close this MP "
                    "first once it catches up.",
                    version,
                    age,
                    _RECENT_UPLOAD_GRACE,
                )
                logger.info(
                    "[%s] version %r was published %s ago (< %s); deferring the "
                    "close comment in case git-ubuntu's importer auto-closes "
                    "this MP first.",
                    url,
                    version,
                    age,
                    _RECENT_UPLOAD_GRACE,
                )
                return "pending"

        comment = (
            "Thanks for your contribution! It seems that this change was already "
            f"uploaded to the archive as `{package} {version}`, so this "
            "Merge Proposal can be closed."
        )
        # Launchpad's comment renderer doesn't support Markdown link syntax (a
        # `[text](url)` would show up literally), but it does auto-linkify
        # bare URLs -- so the publication's page is appended as plain text.
        # A SourcePackagePublishingHistory has no web_link (confirmed live:
        # the real launchpadlib object simply lacks the attribute -- this
        # kind of record has no canonical page of its own in Launchpad's
        # object model), so the URL is constructed instead, same shape as
        # any '+source/<pkg>/<version>' release page. Live-verified against
        # a real MP (ipu6-drivers #503576): 200 OK, resolves to the intended
        # publication.
        pub_url = archive_lookup.published_source_url(package, version)
        comment += f"\n\n{pub_url}"

        # Rich-history diagnosis (#49, round one): the importer not closing
        # this MP usually correlates with it not grafting the MP's real git
        # commits either. Cheapest cause first: did the upload's .changes
        # carry the git-ubuntu Vcs keys at all?
        vcs_keys = archive_lookup.changes_file_vcs_keys(pub)
        if vcs_keys is not None and not vcs_keys.get("Vcs-Git-Commit"):
            # Upload carried no rich-history metadata: the MP's git history
            # was dropped and will need redoing next merge. Unlike #48's
            # bare closure housekeeping, this is worth saying ON the MP
            # (the sponsor learns the tooling, the contributor learns their
            # history didn't land) -- plus a terser operator ping so the
            # channel keeps the central tally of how often this happens.
            # Wording agreed with seb128 (design #49).
            logger.info(
                "[%s] version %r was uploaded without Vcs-Git-* headers; "
                "the MP's git history was dropped. Commenting and "
                "notifying (#49).",
                url,
                version,
            )
            lp_client.comment(
                lp_obj,
                "Thanks for your contribution! This change was already "
                f"uploaded to the archive as `{package} {version}` "
                f"({pub_url}), so this merge proposal can be closed.\n\n"
                "Note for sponsors: the .changes uploaded didn't include "
                "the needed Vcs headers for the git commits from this "
                "merge proposal to be imported in the official packaging "
                "history (https://ubuntu.com/project/docs/contributors/"
                "advanced/handle-git-ubuntu-uploads/"
                "#build-a-git-ubuntu-source-package-branch-for-uploading)",
            )
            notify.notify(
                f":warning: rich history dropped: {package} {version} was "
                f"uploaded without Vcs-Git-* headers -- {url} did not "
                "autoclose and the MP's git history was not imported."
            )
            return "done"
        if vcs_keys is not None and vcs_keys.get("Vcs-Git-Commit"):
            # Case B (#49): the upload DOES carry rich-history metadata.
            # Hash equality against the MP's tip proves nothing (a sponsor
            # legitimately stacks a fixup commit and uploads from their own
            # ~sponsor repo); the discriminating question is ancestry --
            # does the uploaded history CONTAIN the proposed commit?
            proposed_sha = getattr(
                getattr(lp_obj, "preview_diff", None), "source_revision_id", None
            )
            contained = None
            if proposed_sha:
                contained = git_history.commit_contains(
                    vcs_keys.get("Vcs-Git"),
                    vcs_keys["Vcs-Git-Commit"],
                    proposed_sha,
                    ref=vcs_keys.get("Vcs-Git-Ref"),
                )
            if contained is True:
                # B1: the contributor's history is preserved inside the
                # upload and the MP STILL didn't autoclose -- nobody did
                # anything wrong; this isolates an importer/autoclose bug.
                # Tell the contributor why their merged work shows an open
                # MP (only claiming the admins were notified when a webhook
                # actually exists to notify them through), and give the
                # git-ubuntu maintainers the diagnosis on the channel.
                # Wording agreed with seb128 (design #49).
                logger.info(
                    "[%s] upload's rich history contains the proposed "
                    "commit %r but the MP didn't autoclose; likely importer "
                    "bug. Commenting and notifying (#49 B1).",
                    url,
                    proposed_sha,
                )
                note = (
                    "Note: the upload correctly included the commits "
                    "proposed here, but git-ubuntu didn't autoclose this "
                    "merge proposal -- likely an import problem"
                )
                if notify.is_configured():
                    note += "; the git-ubuntu admins have been notified of the issue."
                else:
                    note += "."
                lp_client.comment(
                    lp_obj,
                    "Thanks for your contribution! This change was already "
                    f"uploaded to the archive as `{package} {version}` "
                    f"({pub_url}), so this merge proposal can be closed."
                    f"\n\n{note}",
                )
                notify.notify(
                    f":warning: importer issue: {package} {version} was "
                    "uploaded with rich history containing the commit "
                    f"proposed on {url} (Vcs-Git-Commit "
                    f"`{vcs_keys['Vcs-Git-Commit']}`), but the MP did not "
                    "autoclose -- likely a git-ubuntu import problem."
                )
                return "done"
            if contained is False:
                # B2: the upload carries valid rich history that does NOT
                # build on the contributor's commits -- their git history
                # was dropped even though the sponsor used the tooling.
                # Attribution deliberately neutral ("carried its own git
                # history"): we can see THAT the histories diverged, not
                # why. Wording agreed with seb128 (design #49).
                logger.info(
                    "[%s] upload's rich history (%r) does not contain the "
                    "proposed commit %r; the MP's git history was dropped. "
                    "Commenting and notifying (#49 B2).",
                    url,
                    vcs_keys["Vcs-Git-Commit"],
                    proposed_sha,
                )
                lp_client.comment(
                    lp_obj,
                    "Thanks for your contribution! This change was already "
                    f"uploaded to the archive as `{package} {version}` "
                    f"({pub_url}), so this merge proposal can be closed.\n\n"
                    "Note: the upload carried its own git history "
                    f"(Vcs-Git-Commit `{vcs_keys['Vcs-Git-Commit']}`), "
                    "which doesn't include the commit proposed here "
                    f"(`{proposed_sha}`). The git commits from this merge "
                    "proposal were therefore not imported into the official "
                    "packaging history. For sponsors: basing the upload "
                    "branch on the contributor's proposed commits (rather "
                    "than recreating the changes) preserves their git "
                    "history and lets the merge proposal autoclose.",
                )
                notify.notify(
                    f":warning: rich history diverged: {package} {version}'s "
                    "uploaded history (Vcs-Git-Commit "
                    f"`{vcs_keys['Vcs-Git-Commit']}`) does not contain the "
                    f"commit proposed on {url} (`{proposed_sha}`) -- the "
                    "MP's git history was not imported."
                )
                return "done"
            # contained is None (B3: unfetchable repo / undeterminable
            # ancestry): fall through to the undiagnosed #48 behavior.
        # vcs_keys is None (.changes unfetchable -- can't diagnose):
        # fall through to the undiagnosed #48 behavior below.
        # TODO: closing out stays comment/notification-only until the
        # underlying permission gap is resolved. Confirmed live 2026-07-05
        # (ipu6-drivers #503576): seb128's own account (and the bot's)
        # cannot set queue_status on a git-ubuntu MP, but a role account
        # with dedicated git-ubuntu access CAN, via the web UI -- so this
        # isn't a hard git-ubuntu API rejection
        # ([[git-ubuntu-mp-status-writes]] / design_journal.md #25), it's a
        # permission this bot's (and seb128's normal) account simply doesn't
        # hold, and it's being worked on at the Launchpad level. Once the
        # bot authenticates as an account with that access (see STATUS.md
        # item 2, the ~ubuntu-sponsoring-bot switch), revisit setting
        # queue_status="Merged" here directly.
        if notify.is_configured():
            # Design #43's agreed switch, built as #48: reaching this point
            # means git-ubuntu's importer failed to auto-close an MP whose
            # change is already in the archive -- an admin problem, not
            # contributor feedback. Stay fully silent on the MP and tell the
            # operators instead.
            logger.info(
                "[%s] version %r already published with matching content. "
                "Notifying operators (importer failed to auto-close; no MP "
                "comment -- design #48).",
                url,
                version,
            )
            notify.notify(
                f":warning: git-ubuntu's importer did not auto-close {url} "
                f"even though `{package} {version}` is already published "
                f"with matching content ({pub_url}). The MP needs to be "
                "closed manually."
            )
        else:
            logger.info(
                "[%s] version %r already published with matching content. "
                "Commenting (no status write -- see the code note above).",
                url,
                version,
            )
            lp_client.comment(lp_obj, comment)
        return "done"

    logger.info(
        "[%s] version %r already published with different content. Adding an incomplete finding.",
        url,
        version,
    )
    return Finding(
        "incomplete",
        f"An upload with the same version (`{version}`) but different "
        "content already exists in the archive. Your change needs to be "
        "rebased (with a new version number) and resubmitted.",
    )


# Pocket suffixes a changelog suite may carry: 'noble-proposed' etc.
_POCKET_SUFFIX_RE = re.compile(r"-(proposed|updates|security|backports)$")


def _stale_version_bug(url, bug, lp_client):
    """
    check_stale_version's bug-side path (#65): the proposed version /
    entry / package come from the newest usable attachment's new
    changelog stanza (attachments.review_target -- memoized, free after
    checks 8/10), and the target series from the stanza's own suite
    field ('pkg (1.2-3ubuntu1) noble; urgency=...') -- that's where an
    upload would actually go, so it's the authoritative signal; pocket
    suffixes are stripped. A suite that isn't a currently-known series
    (UNRELEASED, a typo, an EOL series) -> skip, don't guess.

    The verdict core is shared with the MP path (_stale_version_verdict);
    only the already-landed handling differs
    (_classify_against_publication_bug: no grace defer, no rich-history
    diagnosis).
    """
    target = attachments.review_target(bug)
    if target is None:
        return None
    if target is False:
        return False
    _attachment, text = target

    stanza = llm_reviewer._new_changelog_stanza(text)
    if not stanza:
        logger.debug("_stale_version_bug: no new changelog entry; skipping.")
        return False
    header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
    if not header:
        logger.debug("_stale_version_bug: unparseable entry header; skipping.")
        return False
    package = header.group("pkg")
    proposed_version = header.group("version")
    suite = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())

    series_pairs = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_pairs is None:
        logger.debug("_stale_version_bug: series lookup failed; can't determine.")
        return None
    if suite not in (name for name, _version in series_pairs):
        logger.debug(
            "_stale_version_bug: suite %r isn't a currently-known series; skipping.",
            suite,
        )
        return False

    def classify(version, pub):
        return _classify_against_publication_bug(
            url, bug, lp_client, package, version, stanza, pub
        )

    result = _stale_version_verdict(
        url, lp_client, package, proposed_version, stanza, suite, classify
    )
    if result == "queued" and not _defer_bug_close:
        # #187: already uploaded, waiting for archive review -- nothing left
        # to sponsor; a rejection is the uploader's to follow up.
        logger.info(
            "[%s] already in the %s upload queue. Commenting and unsubscribing ~ubuntu-sponsors.",
            url,
            suite,
        )
        lp_client.comment(
            bug,
            already_queued_comment(
                [(package, proposed_version, suite)],
                devel=archive_lookup.devel_codename(lp_client.lp),
            ),
        )
        lp_client.unsubscribe_sponsors(bug)
    return result


def _debdiff_uploader(bug):
    """#191: who attached the debdiff under review, or None."""
    try:
        target = attachments.review_target(bug)
        return getattr(target[0].message, "owner_link", None) if target else None
    except Exception:
        return None


def _classify_against_publication_bug(url, bug, lp_client, package, version, proposed_entry, pub):
    """
    The bug-side sibling of _classify_against_publication: an existing
    publication of exactly `version` compared by changelog content.

    Matching content -> the attached debdiff's change already landed:
    comment + unsubscribe ~ubuntu-sponsors immediately and return "done".
    No grace defer, unlike the MP side (seb128, #65): the automation
    that would resolve the bug on its own -- Launchpad closing the task
    over the changelog's `LP: #nnn` -- only runs when the upload reaches
    the release pocket, which for an SRU can take weeks; nothing is
    racing us here, so unsubscribe directly. No rich-history diagnosis
    either (#49 is about git-ubuntu MP imports; a debdiff carries no git
    history to preserve).

    Different content -> the same-version-collision Finding. None -> the
    publication's changelog couldn't be fetched (retriable).
    """
    archive_text = archive_lookup.changelog_text(pub)
    if archive_text is None:
        logger.debug("check_stale_version: couldn't fetch the archive changelog; can't determine.")
        return None

    archive_entry = _first_changelog_stanza_text(archive_text)
    same_content = _same_upload(
        proposed_entry,
        archive_entry,
        creator=getattr(pub, "package_creator_link", None),
        author=_debdiff_uploader(bug),
    )
    logger.debug(
        "check_stale_version: version %r already published (status=%s); content matches=%s",
        version,
        getattr(pub, "status", "?"),
        same_content,
    )

    if not same_content:
        logger.info(
            "[%s] version %r already published with different content. "
            "Adding an incomplete finding.",
            url,
            version,
        )
        return Finding(
            "incomplete",
            f"An upload with the same version (`{version}`) but different "
            "content already exists in the archive. Your change needs to be "
            "rebased (with a new version number) and resubmitted.",
        )

    if _defer_bug_close:
        # #154: one series of several -- main decides what to do once every
        # series has been looked at; no write from here.
        logger.info("[%s] version %r already published with matching content.", url, version)
        return "done"
    logger.info(
        "[%s] version %r already published with matching content. "
        "Commenting and unsubscribing ~ubuntu-sponsors.",
        url,
        version,
    )
    lp_client.comment(bug, already_uploaded_comment([(package, version)]))
    lp_client.unsubscribe_sponsors(bug)
    return "done"


# #154: set while one series of a multi-series bug is being reviewed, so an
# already-uploaded series doesn't close the whole bug on its own.
_defer_bug_close = False


@contextlib.contextmanager
def defer_bug_close():
    global _defer_bug_close
    previous = _defer_bug_close
    _defer_bug_close = True
    try:
        yield
    finally:
        _defer_bug_close = previous


def already_uploaded_comment(uploads):
    """The bug-side "already uploaded" close comment for (package, version)
    pairs: one (Check 6, #65) or, when every series' debdiff of a
    multi-series bug already landed, several (#154)."""
    names = [f"`{package} {version}`" for package, version in uploads]
    urls = "\n".join(archive_lookup.published_source_url(p, v) for p, v in uploads)
    if len(names) == 1:
        return (
            "Thanks for your contribution! It seems that this change was "
            f"already uploaded to the archive as {names[0]}, so "
            "there is nothing left to sponsor here. Cleaning up the queue by "
            f"unsubscribing ~ubuntu-sponsors.\n\n{urls}"
        )
    listed = ", ".join(names[:-1]) + " and " + names[-1]
    return (
        "Thanks for your contribution! It seems that these changes were "
        f"already uploaded to the archive as {listed}, so there is nothing "
        "left to sponsor here. Cleaning up the queue by unsubscribing "
        f"~ubuntu-sponsors.\n\n{urls}"
    )


def _bullet_text(message):
    """One `* ` bullet; continuation lines are indented, blank lines stay
    empty (#197's spaced-out SRU template points)."""
    first, *rest = message.split("\n")
    return "\n".join(["* " + first] + [("  " + ln) if ln else ln for ln in rest])


def already_queued_comment(uploads, devel=None):
    """#187 (live, xwayland bug #2150325): every proposed upload, as
    (package, version, series), is already waiting in its series' upload
    queue for archive review. Wording agreed with seb128; a development
    release upload isn't the SRU team's, so with one among them it says
    "archive review" instead."""
    names = [f"`{package} {version}`" for package, version, _series in uploads]
    series = sorted({s for _p, _v, s in uploads})
    where = " and ".join([", ".join(series[:-1]), series[-1]] if len(series) > 1 else series)
    queue = "upload queue" if len(series) == 1 else "upload queues"
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    reviewer = "archive review" if devel in series else "SRU team review"
    verb = "This upload is" if len(names) == 1 else "These uploads are"
    return (
        f"{verb} already waiting in the {where} {queue} for {reviewer} "
        f"({listed}), so there's nothing left to sponsor; unsubscribing "
        "~ubuntu-sponsors."
    )


def already_uploaded_series_note(target, outcome):
    """#154: what a multi-series comment says for a series whose debdiff
    Check 6 found already uploaded ("done") or waiting in the upload queue
    ("queued"/"pending") -- instead of reviewing it."""
    upload = f"`{target.package} {target.version}`"
    if outcome == "done":
        return f"Already uploaded as {upload}, nothing left to do for this series."
    return (
        f"Already uploaded as {upload} and waiting in the upload queue, "
        "nothing left to do for this series."
    )


def _closed_or_eol_series(bug, series, supported):
    """#157: {series: reason} for the debdiffs that no longer need review --
    the series' bug task is closed (Fix Released, Won't Fix, ...; the plain
    "(Ubuntu)" task stands for the devel series when it has no task of its
    own), or the series is no longer supported. Trigger: gnutls28 bug
    #2150202, bounced over its stonking debdiff's outdated version while
    the stonking task was Fix Released -- another upload had fixed it.
    `supported` empty (lookup failed) means no EOL judgement."""
    devel = supported[-1] if supported else None
    statuses = {}
    plain = None
    for task in bug.bug_tasks:
        match = _UBUNTU_TASK_SERIES_RE.search(task.bug_target_name or "")
        if not match:
            continue
        if match.group("series"):
            statuses[match.group("series").lower()] = task.status
        else:
            plain = task.status
    if devel and devel not in statuses and plain is not None:
        statuses[devel] = plain
    dropped = {}
    for name in series:
        if statuses.get(name) in _CLOSED_TASK_STATUSES:
            dropped[name] = f"its task is {statuses[name]}"
        elif supported and name not in supported:
            dropped[name] = "no longer a supported series"
    return dropped


class ReviewTarget(NamedTuple):
    """One series' debdiff on a multi-series bug (#154)."""

    label: str  # "resolute (fix.debdiff)", or just the filename
    series: str | None
    attachment: object
    text: str
    package: str | None
    version: str | None


def bug_review_targets(bug, lp=None):
    """
    #154: the debdiffs a sponsor would review on `bug`, one per target
    series -- the newest one whose new changelog stanza names that series
    (older ones for the same series are superseded iterations, as in
    attachments.review_target). Before this, every bug-side check read only
    the newest debdiff, so on an SRU with one debdiff per series every
    series but the last-uploaded one went unreviewed (openblas bug
    #2169719: the resolute debdiff was never checked).

    Debdiffs for a series that needs no review are dropped first (#157):
    its bug task is closed, or the series is no longer supported.

    Returns a list of ReviewTarget, oldest series first, when the debdiffs
    target two or more series or any was dropped (then possibly just one);
    False when every debdiff was dropped (nothing to review); [] otherwise
    (the caller keeps the single-target path, unchanged). With several series, a debdiff whose
    suite can't be read (or is UNRELEASED) is its own target under its
    filename, and a plain patch (no debian/ file) is left out -- the
    debdiffs supersede it. None when an attachment couldn't be fetched
    (retriable).
    """
    try:
        candidates = attachments.patch_attachments(bug)
    except Exception as e:
        logger.debug("bug_review_targets: couldn't list attachments (%s).", e)
        return None
    by_key = {}
    for index, attachment in enumerate(candidates):
        text = attachments.attachment_text(attachment)
        if text is None:
            return None
        if text is False:
            continue
        stanza = llm_reviewer._new_changelog_stanza(text)
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0]) if stanza else None
        series = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower()) if header else None
        if series == "unreleased":
            series = None
        title = getattr(attachment, "title", "") or "attachment"
        if series:
            key = ("series", series)
        elif attachments.classify_diff(text)["debian_paths"]:
            key = ("file", title)
        else:
            continue
        # Launchpad lists attachments oldest first: a later one replaces
        # an earlier iteration for the same series.
        by_key[key] = (
            index,
            ReviewTarget(
                f"{series} ({title})" if series else title,
                series,
                attachment,
                text,
                header.group("pkg") if header else None,
                header.group("version") if header else None,
            ),
        )
    supported = archive_lookup.supported_series_ordered(lp)
    order = [name for name, _version in supported or []]
    dropped = _closed_or_eol_series(
        bug, {name for kind, name in by_key if kind == "series"}, order
    )
    for name in dropped:
        logger.info("bug_review_targets: skipping the %s debdiff (%s).", name, dropped[name])
        del by_key[("series", name)]
    if not dropped and sum(1 for kind, _name in by_key if kind == "series") < 2:
        return []
    if not by_key:
        return False

    def sort_key(item):
        (kind, name), (index, _target) = item
        if kind == "series" and name in order:
            return (0, order.index(name))
        return (1, index)

    return [target for _key, (_index, target) in sorted(by_key.items(), key=sort_key)]


# Task shape of a series-specific Ubuntu bug task: 'pkg (Ubuntu Noble)'.
_SERIES_TASK_RE = re.compile(r"^(?P<pkg>\S+) \(Ubuntu (?P<series>[A-Za-z]+)\)$")


def bounce_task_targets(lp_obj, lp_client):
    """The `bug_target_name`s a bounce should mark Incomplete: the task for
    the series the reviewed debdiff actually targets (#127). All bug-side
    checks read one attachment (the newest usable one,
    attachments.review_target), so their findings speak for that series
    only -- a multi-series SRU's other tasks must not be bounced with it.

    The plain 'pkg (Ubuntu)' task counts as the devel series. Returns None
    (= every open Ubuntu task, the pre-#127 behaviour) when there is no
    usable attachment to scope by, when its suite can't be read, or when
    no task matches it -- scoping must never silently skip the bounce."""
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return None
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj

    target = attachments.review_target(bug)
    if not isinstance(target, tuple):
        return None
    stanza = llm_reviewer._new_changelog_stanza(target[1])
    header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0]) if stanza else None
    if not header:
        return None
    suite = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())
    devel_name = archive_lookup.devel_codename(lp_client.lp)

    names = set()
    for task in bug.bug_tasks:
        name = task.bug_target_name or ""
        match = _UBUNTU_TASK_SERIES_RE.search(name)
        if not match:
            continue
        series = match.group("series")
        if series is None:
            if devel_name and suite == devel_name:
                names.add(name)
        elif series.lower() == suite:
            names.add(name)
    return names or None


def _bug_attachment_target_series(bug):
    """
    All series named by this bug's patch/debdiff attachments, read from
    each one's new changelog stanza 'suite' field (pocket suffix stripped) --
    the actual upload target, not the filename. Debdiff filenames are
    usually named after the bug number and version ('lp2150285_28.0.0-
    0ubuntu2.debdiff'), which rarely spells out the series, so the SRU
    'one debdiff per series' shape needs the changelog content itself
    (design_journal.md #97, found live on neutron bug #2150285: a Stonking
    debdiff attached, but its filename didn't say so, so Check 7 missed it).

    Attachments that aren't diff-shaped or carry no new changelog entry are
    silently skipped (the title-substring fallback in _series_evidence
    still covers those). Raises on a fetch failure -- the caller maps that
    to inconclusive.
    """
    targets = set()
    for attachment in attachments.patch_attachments(bug):
        text = attachments.attachment_text(attachment)
        if text is None:
            raise RuntimeError(f"could not fetch attachment {attachment.title!r}")
        if text is False:
            continue
        stanza = llm_reviewer._new_changelog_stanza(text)
        if not stanza:
            continue
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
        if not header:
            continue
        targets.add(_POCKET_SUFFIX_RE.sub("", header.group("suite").lower()))
    return targets


def _series_evidence(bug, package, series_name, is_devel, devel_name, attachment_targets):
    """
    Whether `bug` shows the fix for `package` is handled in `series_name`:
    its bug task is Fix Released/Committed, a linked (active) MP targets
    that series, or a patch attachment's own changelog stanza (or, as a
    weaker fallback, its filename) names it. Purely mechanical -- the 'bug
    text says it's fixed there' case is the LLM's question, not ours.
    Raises on Launchpad read failures (callers map that to inconclusive).
    """
    task_name = f"{package} (Ubuntu)" if is_devel else f"{package} (Ubuntu {series_name.title()})"
    for task in bug.bug_tasks:
        if (task.bug_target_name or "").lower() == task_name.lower():
            if task.status in DONE_STATUSES:
                return True
    for mp in bug.linked_merge_proposals:
        if mp.queue_status in _INACTIVE_MP_STATUSES:
            continue
        target = getattr(mp, "target_git_path", "") or ""
        match = _TARGET_SERIES_RE.search(target)
        if not match:
            continue
        mp_series = match.group("series")
        if mp_series == series_name or (is_devel and mp_series in ("devel", devel_name)):
            return True
    if series_name in attachment_targets or (is_devel and devel_name in attachment_targets):
        return True
    for attachment in bug.attachments:
        title = (attachment.title or "").lower()
        if series_name.lower() in title:
            return True
    return False


def _series_covered_by_archive_version(bug, package, series_name, devel_name, lp_client):
    """#163 (tigervnc bug #2161717): a newer series with no task, no linked
    MP and no attachment evidence can still already carry the fix -- it may
    simply publish the same version (or newer) as another series whose
    task IS Fix Released/Committed. Live case: stonking had no task at all,
    but published the exact version tenacious's Fix Released task names.

    Checked only once `_series_evidence` finds nothing, since unlike it
    this costs an archive lookup per candidate. Never raises: a lookup
    failure just means this shortcut doesn't apply and the series falls
    through to the LLM question as before -- this is an optimization that
    silences a known-safe case, not a new source of truth, so a failure
    here must not make the whole pass inconclusive.
    """
    try:
        fixed_versions = []
        for task in bug.bug_tasks:
            if task.status not in DONE_STATUSES:
                continue
            match = _UBUNTU_TASK_SERIES_RE.search(task.bug_target_name or "")
            if not match:
                continue
            name = (match.group("series") or devel_name or "").lower()
            if not name or name == series_name:
                continue
            versions = archive_lookup.ubuntu_versions(lp_client.lp, package, series_names=[name])
            version = _max_published_version(versions) if versions else None
            if version:
                fixed_versions.append(version)
        if not fixed_versions:
            return False
        own_versions = archive_lookup.ubuntu_versions(
            lp_client.lp, package, series_names=[series_name]
        )
        own_version = _max_published_version(own_versions) if own_versions else None
        if not own_version:
            return False
        return any(archive_lookup.is_at_least(own_version, v) for v in fixed_versions)
    except Exception as e:
        logger.debug(
            "_series_covered_by_archive_version: couldn't check %r via archive "
            "versions (%s); falling through to the usual evidence.",
            series_name,
            e,
        )
        return False


def check_sru_newer_series(url, lp_obj, lp_client, llm):
    """
    Check 7: SRU 'fix newer series first' (design_journal.md #58).

    SRU policy (https://ubuntu.com/project/docs/SRU/reference/requirements)
    requires the development release to be fixed before a stable series
    gets the SRU -- and by extension every supported series newer than the
    target. We can't verify the fix actually landed in those series (it may
    have arrived via a refactoring or a newer upstream release), but the
    bug's own metadata is checkable: for each newer supported series the
    fix counts as handled when its bug task is Fix Released/Committed, a
    linked MP targets it, or a patch attachment names it (the common
    'one bug, three MPs' shape).

    Bug-side SRU-shape detection (#115): normally a series-specific task
    (_SERIES_TASK_RE). When there is none at all, falls back to the
    newest usable attachment's own changelog stanza suite field, via the
    same _sru_proposal_inputs_bug Checks 13/14 use -- a bug can carry an
    SRU-shaped debdiff without ever having been properly nominated for
    that series, and this check must still ask "did the fix land in
    devel first?" rather than silently treating the item as "not an
    SRU" and letting Checks 13/14 evaluate the proposed version with no
    context on whether the underlying fix is even in devel yet.

    A series with none of that evidence can still already carry the fix: if
    it publishes the same version (or newer) as another series whose task
    IS Fix Released/Committed, that's handled too (#163:
    _series_covered_by_archive_version), tried only once the mechanical
    evidence above finds nothing, since it costs an archive lookup.

    When some newer series looks unhandled after both of those, the LLM
    gets one focused question -- does the bug text state the issue is
    already fixed there? (Task tables are often stale: updating them needs privileges
    most submitters don't have, while the description frequently documents
    'newer series ship version X which has the fix'.) Yes -> silent, there
    is nothing actionable left to ask (updating the task table needs
    nomination rights most submitters lack); no -> the finding. Still
    question-tier/no-vote (#85: seb128 confirmed this stays non-blocking,
    the evidence here is inherently soft -- but the wording is assertive
    that checking and reflecting the status is a must, not a suggestion).
    kind="verify", not "advisory" (also #85: the generic "nice to have,
    non-blocking" advisory-bucket framing contradicted that assertive
    wording -- "if true this would need fixing, but we're not confident
    enough to block on it" is the accurate epistemic state here).

    Returns a Finding ("question"/verify), False (not an SRU, or all
    newer series handled), or None (a Launchpad/LLM lookup failed --
    inconclusive, retry next run; main.py persists no facts).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]

    # Decide "not an SRU" from the item itself before any Launchpad lookup:
    # the vast majority of items exit here for free.
    if resource_type == "branch_merge_proposal":
        package = _source_package_from_mp(lp_obj)
        if not package:
            logger.debug("check_sru_newer_series: could not determine source package; skipping.")
            return False
        target = getattr(lp_obj, "target_git_path", "") or ""
        match = _TARGET_SERIES_RE.search(target)
        target_series = match.group("series") if match else None
        if not target_series or target_series == "devel":
            # Lands via the devel series (see _target_ubuntu_series).
            logger.debug("check_sru_newer_series: targets devel; not an SRU.")
            return False
        devel_name = archive_lookup.devel_codename(lp_client.lp)
        if devel_name is None:
            return None
        if target_series == devel_name:
            logger.debug("check_sru_newer_series: targets devel; not an SRU.")
            return False
        try:
            bugs = [bug for bug in lp_obj.bugs if _bug_targets_package(bug, package)]
        except Exception as e:
            logger.warning(
                "check_sru_newer_series: couldn't read the MP's linked bugs "
                "(%s); can't determine.",
                e,
            )
            return None
        if not bugs:
            # An SRU MP without a linked bug has bigger problems (the LLM
            # review flags that); nothing to evaluate here.
            logger.debug(
                "check_sru_newer_series: no linked bug targeting %r; skipping.",
                package,
            )
            return False
    elif resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        bugs = [bug]
        # SRU shape on the bug side: an open series-specific task. The
        # OLDEST open stable series is the deepest SRU target -- everything
        # newer than it must be covered. (A devel-series task nominated by
        # name rather than the plain 'pkg (Ubuntu)' would land in this list
        # too, harmlessly: nothing is newer than it, so `newer` comes out
        # empty below.)
        open_series = []
        package = None
        # #183 (live, hwloc bug #2171267): what's attached says which series
        # this round of sponsoring is for -- the tasks can also carry a
        # planned SRU (a Noble task, while only the tenacious debdiff is
        # attached). Only debdiffs naming a supported series count; with
        # none, the task table decides as before.
        attached = _attached_debdiff_series(bug)
        if attached is None:
            return None
        if attached:
            series_order = archive_lookup.supported_series_ordered(lp_client.lp)
            devel_name = archive_lookup.devel_codename(lp_client.lp)
            if series_order is None or devel_name is None:
                return None
            known = {s: pkg for s, pkg in attached.items() if s in dict(series_order)}
            if known:
                stable = [s for s in known if s != devel_name]
                if not stable:
                    logger.debug(
                        "check_sru_newer_series: the attached debdiffs only target "
                        "%s, the development release; not an SRU in this round.",
                        devel_name,
                    )
                    return False
                open_series = stable
                package = known[stable[0]]
        try:
            for task in [] if open_series else bug.bug_tasks:
                match = _SERIES_TASK_RE.match(task.bug_target_name or "")
                if not match:
                    continue
                if task.status in CLOSED_STATUSES:
                    continue
                open_series.append(match.group("series").lower())
                package = package or match.group("pkg")
        except Exception as e:
            logger.warning(
                "check_sru_newer_series: couldn't read the bug's tasks (%s); can't determine.",
                e,
            )
            return None
        if not open_series and not attached:
            # No series-specific task -- but the bug can still carry an
            # SRU-shaped debdiff whose changelog stanza names a stable
            # series directly, even though the bug itself was never
            # properly nominated for that series (found live,
            # design_journal.md #115: v4l2-relayd bug #2166611 -- the
            # only task was the plain 'v4l2-relayd (Ubuntu): Confirmed',
            # but the attached 0ubuntu2 debdiff targeted a stable series
            # explicitly; Checks 13/14 evaluated the proposed version
            # against the archive fine, but this check never got a
            # chance to ask "did the fix land in devel first?" at all).
            # Reuse _sru_proposal_inputs_bug's own suite extraction
            # (Checks 13/14) rather than re-deriving it here.
            fallback = _sru_proposal_inputs_bug(bug, lp_client)
            if fallback is None:
                logger.debug(
                    "check_sru_newer_series: no open series-specific task, "
                    "and the attachment-derived fallback couldn't determine "
                    "a target series; can't determine."
                )
                return None
            if fallback is False:
                logger.debug(
                    "check_sru_newer_series: no open series-specific task "
                    "and no SRU-shaped attachment; not an SRU (or nothing "
                    "left to do)."
                )
                return False
            package, suite, _version, _entry = fallback
            open_series = [suite]
        devel_name = archive_lookup.devel_codename(lp_client.lp)
        if devel_name is None:
            return None
        target_series = None  # resolved against the ordered list below
    else:
        return False

    series_order = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_order is None:
        return None
    series_names = [name for name, _version in series_order]
    series_versions = dict(series_order)
    if resource_type in ("bug", "bug_task"):
        candidates = [name for name in series_names if name in open_series]
        if not candidates:
            # The open series task(s) are for EOL series; a human call.
            logger.debug(
                "check_sru_newer_series: open series tasks (%s) aren't in "
                "the supported set; skipping.",
                open_series,
            )
            return False
        target_series = candidates[0]
    if target_series not in series_names:
        # SRU to an EOL/unknown series -- out of scope for this check.
        logger.debug(
            "check_sru_newer_series: target series %r not in the supported set; skipping.",
            target_series,
        )
        return False

    newer = series_names[series_names.index(target_series) + 1 :]
    unhandled = []
    try:
        # Computed once per bug (not once per newer series) -- attachment
        # content is the same regardless of which series we're checking.
        attachment_targets_by_bug = {id(bug): _bug_attachment_target_series(bug) for bug in bugs}
        for series_name in newer:
            is_devel = series_name == devel_name
            if any(
                _series_evidence(
                    bug,
                    package,
                    series_name,
                    is_devel,
                    devel_name,
                    attachment_targets_by_bug[id(bug)],
                )
                for bug in bugs
            ):
                continue
            # #163 (live, tigervnc bug #2161717): stonking had no task, no
            # linked MP and no attachment naming it, yet already carried the
            # fix -- it published the exact version tenacious's Fix Released
            # task names. Only tried once the mechanical evidence above
            # finds nothing, since it costs an archive lookup per series.
            if any(
                _series_covered_by_archive_version(
                    bug, package, series_name, devel_name, lp_client
                )
                for bug in bugs
            ):
                continue
            unhandled.append(series_name)
    except Exception as e:
        logger.warning(
            "check_sru_newer_series: couldn't read the bug's tasks/MPs/"
            "attachments (%s); can't determine.",
            e,
        )
        return None

    logger.debug(
        "check_sru_newer_series: target=%r newer=%s unhandled=%s",
        target_series,
        newer,
        unhandled,
    )
    if not unhandled:
        return False

    # Removed-package exemption (design #69): a series where the package
    # has no current publication needs no fix -- it was removed there
    # (u-boot-nezha: gone since oracular, so no SRU to resolute/stonking
    # is ever needed). Only trust absence as removal when the package IS
    # published in the SRU's target series: a package being introduced to
    # Ubuntu (rare in an SRU) would be absent from the target too. A
    # failed lookup just falls through to the existing LLM path.
    versions = archive_lookup.ubuntu_versions(lp_client.lp, package, [target_series] + unhandled)

    def _present(series_name):
        return any(
            suite == series_name or suite.startswith(f"{series_name}-") for suite in versions
        )

    if versions is not None and _present(target_series):
        removed = [s for s in unhandled if not _present(s)]
        if removed:
            logger.debug(
                "check_sru_newer_series: %s have no publication of %r (removed after %s); exempt.",
                removed,
                package,
                target_series,
            )
            unhandled = [s for s in unhandled if s not in removed]
    if not unhandled:
        logger.info(
            "[%s] SRU to %s: the package is not published in any newer "
            "series; nothing to land first. Skipping.",
            url,
            target_series,
        )
        return False

    # Escape hatch: the bug text often documents that newer series already
    # ship the fix even when nobody with the privileges updated the tasks.
    bug_text = "\n\n".join(
        f"{getattr(bug, 'title', '') or ''}\n{getattr(bug, 'description', '') or ''}"
        for bug in bugs
    )
    # Label each series with its release version: recent codenames postdate
    # any LLM's training data, so 'fixed in plucky 25.04+' is only readable
    # as covering resolute if the prompt says resolute is Ubuntu 26.04
    # (found on design #58's live probe).
    labeled = [f"{name} (Ubuntu {series_versions[name]})" for name in unhandled]
    stated = llm.review_fixed_in_newer_series(bug_text, labeled)
    if stated is None:
        logger.debug("check_sru_newer_series: LLM invocation failed; can't determine.")
        return None

    fixed = [s for s in unhandled if s in stated["fixed"]]
    declined = [s for s in unhandled if s in stated["declined"]]
    not_stated = [s for s in unhandled if s not in fixed and s not in declined]
    if fixed:
        # The bug text already documents these series as fixed/not
        # affected -- that's all a reviewer needs. Updating the task table
        # would require nominating series tasks, a restricted action most
        # contributors can't perform, so there is nothing useful to ask of
        # the submitter (seb128, live on bug #2148507).
        logger.info(
            "[%s] SRU to %s: bug text says %s already fixed; tasks don't "
            "reflect it but fixing that needs nomination rights.",
            url,
            target_series,
            ", ".join(fixed),
        )
    if not not_stated and not declined:
        return False

    def words(names):
        return f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else names[0]

    parts = []
    if not_stated:
        logger.info(
            "[%s] SRU to %s with no sign the fix landed in %s first.",
            url,
            target_series,
            ", ".join(not_stated),
        )
        plural = len(not_stated) > 1
        # #118 (live, python3-defaults MP #511350): state what we actually
        # know -- no evidence -- rather than asserting the series isn't
        # fixed. #134 (live, ubuntu-insights MP #512179): say why it
        # matters: an SRU can't land before the newer series are fixed.
        # #180: only the series the text doesn't account for.
        parts.append(
            f"SRU policy requires the fix to land in newer supported series "
            f"first, and there is no evidence of it being resolved in "
            f"{words(not_stated)}. Please check: if it isn't fixed there yet, "
            f"{'those series need' if plural else 'that series needs'} to be "
            "updated "
            "before this SRU can be sponsored; if it is, please reflect that "
            "explicitly in the bug description or the bug status. See "
            "https://ubuntu.com/project/docs/SRU/reference/requirements"
        )
    if declined:
        # #180 (live, appstream bug #2172814): the contributor explicitly
        # skips a newer series and says why. Asking them to "check" is
        # nagging about what they already addressed; the real point is that
        # the exception needs the SRU team's agreement (seb128's wording).
        logger.info(
            "[%s] SRU to %s: the bug text explains why %s won't get the fix.",
            url,
            target_series,
            ", ".join(declined),
        )
        plural = len(declined) > 1
        parts.append(
            f"The description explains why {words(declined)} won't get this fix. "
            "SRU policy normally requires newer supported releases to be fixed "
            f"first, so the SRU team will need to agree to skipping "
            f"{'them' if plural else 'it'}. See "
            "https://ubuntu.com/project/docs/SRU/reference/requirements"
        )
    return Finding("question", "\n\n".join(parts), kind="verify")


def _attached_debdiff_series(bug):
    """#183: {series: package} for the bug's patch attachments whose new
    changelog entry names a series (pocket stripped). {} when none does;
    None when an attachment couldn't be read (retriable)."""
    try:
        candidates = attachments.patch_attachments(bug)
    except Exception as e:
        logger.debug("_attached_debdiff_series: couldn't list attachments (%s).", e)
        return None
    found = {}
    for attachment in candidates:
        text = attachments.attachment_text(attachment)
        if text is None:
            return None
        if not isinstance(text, str):
            continue
        stanza = llm_reviewer._new_changelog_stanza(text)
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0]) if stanza else None
        if header:
            found[_POCKET_SUFFIX_RE.sub("", header.group("suite").lower())] = header.group("pkg")
    return found


def _upstream_component(version):
    """The upstream part of a Debian version ('1:1.2-3ubuntu1' -> '1.2').
    None for a native version (no Debian revision separator) -- which is
    exactly the 'native package' exception to the patches-only rule
    (design #60; proper classification via debian/source/format is
    backlog)."""
    v = version.split(":", 1)[-1]
    if "-" not in v:
        return None
    return v.rsplit("-", 1)[0]


def _old_changelog_version_from_lines(lines):
    """The first changelog header visible in a changelog hunk's context/
    removed lines -- the entry the new stanza sits on top of. None when
    it isn't visible (short context)."""
    for line in lines:
        if not line or line[0] not in " -":
            continue
        match = _CHANGELOG_HEADER_RE.match(line[1:])
        if match:
            return match.group("version")
    return None


def _old_changelog_version(lp_obj):
    """The version of the changelog entry the MP's new stanza sits on top
    of, read from the debian/changelog hunk's context/removed lines. None
    when it isn't visible in the diff (short context) or there is no
    changelog hunk at all."""
    lines = _changelog_diff_lines(lp_obj)
    if not isinstance(lines, list):
        return None
    return _old_changelog_version_from_lines(lines)


def check_direct_source_edit(url, lp_obj, lp_client):
    """
    Check 8: upstream source files edited directly (design_journal.md #60).

    Ubuntu packaging policy requires changes to upstream files to be
    provided as patches under debian/patches, not as direct edits of the
    source tree (https://ubuntu.com/project/docs/contributors/bug-fix/
    apply-the-fix/) -- a common feedback case (trigger: nux MP #508190,
    which edited a .cpp directly and carried no changelog stanza at all).

    Detection: the preview diff touches files outside debian/. Silent
    skips, each erring toward not bouncing:
    - merge MPs (_is_merge_proposal): merges import upstream changes
      wholesale, that's their job;
    - a new upstream version (the stanza's upstream component differs
      from the entry below it in the diff): the diff naturally carries
      upstream changes;
    - native packages: upstream and packaging aren't separate there.
      Classified authoritatively (#77) via the published .dsc's Format:
      field (archive_lookup.is_native_source), consulted lazily -- only
      once the diff would otherwise bounce. The version-heuristic ("no
      Debian revision") predecessor misjudged e.g. unity, which is
      native WITH a revision.

    Bug-side parity (#62): the same rule applies to a debdiff attached to
    a bug -- see _direct_source_edit_bug. A plain patch (touching no
    debian/ file) is a normal contribution shape there and never bounced.

    Returns an incomplete Finding, False (clean/skipped), or None (diff,
    merge-detection, or archive lookup failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        return _direct_source_edit_bug(url, bug, lp_client)
    if resource_type != "branch_merge_proposal":
        return False

    text = diff_text(lp_obj)
    if text is None:
        logger.debug("check_direct_source_edit: diff unreadable; can't determine.")
        return None
    if text is False or not text.strip():
        # Missing/empty diff is check 4's (and #48's) problem, not ours.
        return False

    _debian_part, other_files = llm_reviewer._split_debian_diff(text)
    if not other_files:
        logger.debug("check_direct_source_edit: all changes under debian/; clean.")
        return False

    merge = _is_merge_proposal(lp_obj)
    if merge is None:
        return None
    if merge:
        logger.debug("check_direct_source_edit: merge MP; upstream changes expected. Skipping.")
        return False

    stanza = llm_reviewer._new_changelog_stanza(text)
    proposed_version = None
    if stanza:
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
        proposed_version = header.group("version") if header else None
    if proposed_version is not None:
        old_version = _old_changelog_version(lp_obj)
        if old_version is not None and _upstream_component(old_version) != _upstream_component(
            proposed_version
        ):
            logger.debug(
                "check_direct_source_edit: upstream version changed (%r -> %r); "
                "the diff naturally carries upstream changes. Skipping.",
                old_version,
                proposed_version,
            )
            return False

    # Would bounce -- now (and only now) pay the archive lookup that tells
    # native from non-native (#77): native packages carry their packaging in
    # the source tree, direct edits are the normal shape there.
    package = _source_package_from_mp(lp_obj)
    if not package:
        logger.debug(
            "check_direct_source_edit: no source package; can't classify "
            "native vs non-native. Skipping."
        )
        return False
    target_series = _target_ubuntu_series(lp_obj, lp_client.lp)
    if target_series is None:
        return None
    native = archive_lookup.is_native_source(lp_client.lp, package, target_series)
    if native is None:
        return None
    if native:
        logger.debug(
            "check_direct_source_edit: %s is a native package; direct "
            "source edits are legitimate there. Skipping.",
            package,
        )
        return False

    return _direct_edit_finding(url, "The changes edit", other_files)


def _direct_edit_finding(url, intro, other_files):
    """The Check 8 bounce, shared by the MP and bug paths (#60/#62).
    `intro` opens the sentence ('The changes edit' / 'The attached
    debdiff edits')."""
    shown = ", ".join(f"`{p}`" for p in other_files[:5])
    more = f" (and {len(other_files) - 5} more)" if len(other_files) > 5 else ""
    logger.info(
        "[%s] upstream files edited directly (%s%s). Adding an incomplete finding.",
        url,
        shown,
        more,
    )
    return Finding(
        "incomplete",
        f"{intro} upstream source files directly ({shown}{more}). "
        "Changes to upstream code must be provided as patches under "
        "`debian/patches` instead, so they stay visible and survive new "
        "upstream versions -- see "
        "https://ubuntu.com/project/docs/contributors/bug-fix/apply-the-fix/",
    )


def _direct_source_edit_bug(url, bug, lp_client):
    """
    Check 8's bug-side path (#62): the direct-source-edit rule applied to
    the newest usable patch/debdiff attachment (attachments.review_target).

    Only *debdiffs* are judged -- a diff that touches debian/ files is a
    package-level change and must carry upstream edits as debian/patches
    patches. A plain patch (no debian/ file at all) is a normal
    contribution shape -- it's expected to BECOME a debian/patches patch
    at upload time -- and is never bounced.

    Exemptions mirror the MP path where they apply: merge bugs (title,
    same signal as _is_merge_proposal's fallback), new upstream versions,
    native packages (#77: archive_lookup.is_native_source on the stanza's
    own package/suite, only consulted once the debdiff would bounce). A
    debdiff without a parseable new changelog stanza is a shape we
    haven't seen (debdiffs diff two source packages, the stanza is
    inherently there) -- skip rather than guess.

    Returns an incomplete Finding, False, or None (attachment listing/
    fetch or the nativeness lookup failed -- retriable).
    """
    if _MERGE_BUG_TITLE_RE.match(getattr(bug, "title", "") or ""):
        logger.debug("_direct_source_edit_bug: merge bug; skipping.")
        return False

    target = attachments.review_target(bug)
    if target is None:
        return None
    if target is False:
        return False
    attachment, text = target

    info = attachments.classify_diff(text)
    if not info["debian_paths"]:
        logger.debug(
            "_direct_source_edit_bug: %r touches no debian/ file; a plain "
            "patch is a normal contribution shape. Skipping.",
            getattr(attachment, "title", "?"),
        )
        return False
    if not info["other_paths"]:
        logger.debug("_direct_source_edit_bug: all changes under debian/; clean.")
        return False

    stanza = llm_reviewer._new_changelog_stanza(text)
    header = None
    if stanza:
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
    if header is None:
        logger.debug(
            "_direct_source_edit_bug: debdiff has no parseable new "
            "changelog stanza; unexpected shape, skipping."
        )
        return False
    package = header.group("pkg")
    proposed_version = header.group("version")

    old_version = None
    if info["changelog_lines"]:
        old_version = _old_changelog_version_from_lines(info["changelog_lines"])
    if old_version is not None and _upstream_component(old_version) != _upstream_component(
        proposed_version
    ):
        logger.debug(
            "_direct_source_edit_bug: upstream version changed (%r -> %r); skipping.",
            old_version,
            proposed_version,
        )
        return False

    # Would bounce -- consult the archive for nativeness (#77). The stanza's
    # suite is where the upload would go (same signal as _stale_version_bug);
    # an unknown suite (UNRELEASED, typo, EOL) -> skip, don't guess.
    suite = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())
    series_pairs = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_pairs is None:
        return None
    if suite not in (name for name, _version in series_pairs):
        logger.debug(
            "_direct_source_edit_bug: suite %r isn't a currently-known "
            "series; can't classify native vs non-native. Skipping.",
            suite,
        )
        return False
    native = archive_lookup.is_native_source(lp_client.lp, package, suite)
    if native is None:
        return None
    if native:
        logger.debug(
            "_direct_source_edit_bug: %s is a native package; direct "
            "source edits are legitimate there. Skipping.",
            package,
        )
        return False

    return _direct_edit_finding(url, "The attached debdiff edits", info["other_paths"])


_LP_BUG_REF_RE = re.compile(r"LP:\s*#(\d+)", re.IGNORECASE)


def _mp_bug_numbers(lp_obj):
    """
    Bug numbers to suggest in a changelog `LP: #nnn` closer: the MP's
    linked bugs first, else `LP: #nnn` references found in the MP's
    commit message / description. Empty list when neither has any --
    changes don't always come with a bug and that's fine (seb128,
    design_journal.md #61). None when the linked-bugs API call itself
    failed (retriable, per the checks.py None/False convention).
    """
    try:
        numbers = [str(bug.id) for bug in lp_obj.bugs if getattr(bug, "id", None)]
    except Exception as e:
        logger.debug("_mp_bug_numbers: couldn't read linked bugs (%s).", e)
        return None
    if numbers:
        return numbers
    text = "\n".join(
        getattr(lp_obj, field, "") or "" for field in ("commit_message", "description")
    )
    return list(dict.fromkeys(_LP_BUG_REF_RE.findall(text)))


def check_missing_changelog_stanza(url, lp_obj, lp_client):
    """
    Check 9: the MP doesn't add a debian/changelog entry (design_journal.md
    #61). Every upload needs a new changelog entry with an incremented
    version; the trigger shape (nux MP #508190) touched only source files
    and would otherwise get feedback about everything except the missing
    changelog.

    Only fires when debian/changelog is completely absent from the diff.
    A touched changelog with no *added* header line (e.g. appending bullet
    points to an existing UNRELEASED entry) is deliberately treated as
    clean -- erring toward not bouncing.

    Silent skips: missing/empty diff (check 4's problem), merge MPs
    (reviewed on their own terms and always end with a reconstruct-
    changelog step). Returns an incomplete Finding, False, or None (diff
    fetch, merge detection, or linked-bugs lookup failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type != "branch_merge_proposal":
        return False

    text = diff_text(lp_obj)
    if text is None:
        logger.debug("check_missing_changelog_stanza: diff unreadable.")
        return None
    if text is False or not text.strip():
        return False

    lines = _changelog_diff_lines(lp_obj)
    if lines is not False:
        logger.debug("check_missing_changelog_stanza: changelog touched; clean.")
        return False

    merge = _is_merge_proposal(lp_obj)
    if merge is None:
        return None
    if merge:
        logger.debug("check_missing_changelog_stanza: merge MP; skipping.")
        return False

    bug_numbers = _mp_bug_numbers(lp_obj)
    if bug_numbers is None:
        return None
    if bug_numbers:
        refs = ", ".join(f"`LP: #{n}`" for n in bug_numbers)
        plural = len(bug_numbers) > 1
        lp_clause = (
            f", including {'' if plural else 'an '}{refs} "
            f"reference{'s' if plural else ''} so the "
            f"bug{'s are' if plural else ' is'} closed when the package "
            "is published"
        )
    else:
        lp_clause = ""
    logger.info(
        "[%s] no debian/changelog entry in the diff. Adding an incomplete finding.",
        url,
    )
    return Finding(
        "incomplete",
        "The merge proposal doesn't add a `debian/changelog` entry "
        "describing the changes. Please add a new changelog entry with an "
        f"incremented version number{lp_clause} -- see "
        "https://ubuntu.com/project/docs/contributors/updating/"
        "commit-changes/#write-the-changelog-entry",
    )


def _bug_has_debdiff(bug):
    """#199: True when any contribution attachment on the bug touches
    debian/; False when none does; None when one couldn't be fetched."""
    try:
        candidates = attachments.patch_attachments(bug)
    except Exception as e:
        logger.debug("_bug_has_debdiff: couldn't list attachments (%s).", e)
        return None
    for attachment in candidates:
        text = attachments.attachment_text(attachment)
        if text is None:
            return None
        if isinstance(text, str) and attachments.classify_diff(text)["debian_paths"]:
            return True
    return False


def check_patch_not_debdiff(url, lp_obj, lp_client):
    """
    Check 10: a plain code patch attached to a bug isn't sponsorable as-is
    (design_journal.md #64). A patch against the upstream source (including
    git format-patch output) is a nice step, but sponsors won't turn it
    into a package update themselves -- that means writing the changelog,
    doing the packaging change, and verifying the patch applies (seb128).
    Ask for a debdiff instead.

    Detection: the newest usable diff attachment (attachments.review_target,
    memoized -- free after Check 8) touches no debian/ file at all. A diff
    that does touch debian/ is already debdiff-shaped and is judged by
    Check 8 / the changelog bug-reference check on its merits.

    Silent skips, each erring toward not bouncing: merge bugs, sync
    requests (no package update expected from the submitter), needs-
    packaging bugs (no existing package to debdiff against, #50
    territory), and bugs with an active linked MP (the review lives
    there; the attachment is supplementary). Returns an incomplete
    Finding, False, or None (attachment fetch or MP listing failed --
    retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return False
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj

    if _MERGE_BUG_TITLE_RE.match(getattr(bug, "title", "") or ""):
        logger.debug("check_patch_not_debdiff: merge bug; skipping.")
        return False
    if llm_reviewer._is_sync(getattr(bug, "title", ""), getattr(bug, "description", "")):
        logger.debug("check_patch_not_debdiff: sync request; skipping.")
        return False
    if _is_needs_packaging(bug):
        logger.debug("check_patch_not_debdiff: needs-packaging bug; skipping.")
        return False
    try:
        has_active_mp = any(
            mp.queue_status not in _INACTIVE_MP_STATUSES for mp in bug.linked_merge_proposals
        )
    except Exception as e:
        logger.debug(
            "check_patch_not_debdiff: couldn't read linked MPs (%s); can't determine.",
            e,
        )
        return None
    if has_active_mp:
        logger.debug(
            "check_patch_not_debdiff: active linked MP; the review lives there. Skipping."
        )
        return False

    target = attachments.review_target(bug)
    if target is None:
        return None
    if target is False:
        return False
    attachment, text = target

    info = attachments.classify_diff(text)
    if info["debian_paths"]:
        logger.debug(
            "check_patch_not_debdiff: %r touches debian/; debdiff-shaped, judged elsewhere.",
            getattr(attachment, "title", "?"),
        )
        return False
    if not info["other_paths"]:
        logger.debug(
            "check_patch_not_debdiff: no file paths recognized in %r; skipping.",
            getattr(attachment, "title", "?"),
        )
        return False
    # #199 (seb128): a plain patch next to debdiffs is supplementary (a
    # DEP-3 patch shown separately, say) -- only ask for a debdiff when
    # the bug has none at all.
    has_debdiff = _bug_has_debdiff(bug)
    if has_debdiff is None:
        return None
    if has_debdiff:
        logger.debug(
            "check_patch_not_debdiff: %r is a plain patch, but the bug also "
            "carries a debdiff; not asking for one.",
            getattr(attachment, "title", "?"),
        )
        return False

    logger.info(
        "[%s] attachment %r is a plain code patch, not a debdiff. Adding an incomplete finding.",
        url,
        getattr(attachment, "title", "?"),
    )
    return Finding(
        "incomplete",
        "The attachment is a plain code patch. Thank you for working on a "
        "fix! To be ready for sponsoring it needs to be turned into a "
        "source package update (debdiff): include the patch under "
        "`debian/patches` and add a new `debian/changelog` entry with an "
        "incremented version number describing the change -- see "
        "https://ubuntu.com/project/docs/contributors/updating/"
        "work-with-debian-patches/",
    )


# Case-insensitive: seen both '~ppa1' and '~PPA1' in the wild.
_PPA_VERSION_RE = re.compile(r"~ppa", re.IGNORECASE)


def _ppa_version_finding(url, proposed_version):
    """Shared Finding for both call sites of check_ppa_version_suffix."""
    logger.info(
        "[%s] proposed version %r carries a ~ppaN suffix. Adding an incomplete finding.",
        url,
        proposed_version,
    )
    return Finding(
        "incomplete",
        f"The proposed version (`{proposed_version}`) has a `~ppaN` "
        "suffix, which belongs to a PPA build, not an archive upload. "
        "Please drop it and use a normal archive version string -- see "
        "https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/"
        "version-strings/",
    )


def check_ppa_version_suffix(url, lp_obj, lp_client):
    """
    Check 11: the proposed version carries a `~ppaN` suffix
    (design_journal.md #90). That suffix identifies a PPA build and has no
    business in an archive upload (found live, ipmiutil MP #508280:
    `3.2.2-1ubuntu1~ppa2`) -- an unambiguous, deterministic mistake, so
    this is an incomplete-tier bounce rather than advisory.

    A first, narrow step toward the fuller backlog item (STATUS.md 5f):
    validating the proposed version against Ubuntu's whole version-string
    convention -- source doc (easier for an LLM/reimplementation to
    parse): https://github.com/ubuntu/ubuntu-project-docs/blob/main/docs/
    how-ubuntu-is-made/concepts/version-strings.md; published page (what
    the posted comment links, seb128: "we want the [human-readable
    version] for users"): https://ubuntu.com/project/docs/how-ubuntu-is-
    made/concepts/version-strings/. Maybe by building on a colleague's
    ubuntu-lint dput hook (check_sru_version_string_convention() in
    https://github.com/ubuntu/ubuntu-lint/blob/main/ubuntu_lint/
    linters.py) rather than reimplementing it. `~ppa` alone is common
    and unambiguous enough to be worth catching on its own first.

    Same input-gathering as check_stale_version: the MP's new (top)
    changelog stanza, or a bug's newest usable diff attachment's new
    stanza. Returns an incomplete Finding, False (no ~ppa, or nothing
    to check), or None (diff/attachment fetch failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        target = attachments.review_target(bug)
        if target is None:
            return None
        if target is False:
            return False
        _attachment, text = target
        stanza = llm_reviewer._new_changelog_stanza(text)
        if not stanza:
            logger.debug("check_ppa_version_suffix: no new changelog entry; skipping.")
            return False
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
        if not header:
            logger.debug("check_ppa_version_suffix: unparseable entry header; skipping.")
            return False
        proposed_version = header.group("version")
    elif resource_type == "branch_merge_proposal":
        proposed_version, _entry = _proposed_changelog_entry(lp_obj)
        if proposed_version is None:
            return None
        if proposed_version is False:
            return False
    else:
        return False

    if not _PPA_VERSION_RE.search(proposed_version):
        return False
    return _ppa_version_finding(url, proposed_version)


# #195: ubuntu-lint 0.2.x has no launchpad_handle argument; warned about
# once per run, then Check 13 stays silent as if ubuntu-lint were absent.
_LINT_TOO_OLD_WARNED = False


def _sru_version_convention_finding(url, reason, quiet=False):
    if not quiet:
        logger.info(
            "[%s] proposed version doesn't follow the SRU version-string "
            "convention (%s). Adding an advisory finding.",
            url,
            reason,
        )
    # ubuntu-lint's own reason already ends in "..., see <its own doc link>";
    # drop that trailer so the finding carries only our doc link (the
    # human-readable published page, not the raw source doc -- same
    # convention check_ppa_version_suffix already uses).
    reason = reason.split(", see ")[0]
    return Finding(
        "question",
        f"The proposed version doesn't follow Ubuntu's recommended SRU "
        f"version-string convention: {reason}. This isn't necessarily "
        "wrong (what actually matters is that the version sorts ahead of "
        "the archive and doesn't collide with anything), but following "
        "the convention avoids surprises -- see "
        "https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/"
        "version-strings/ for the recommended format.",
        kind="advisory",
    )


# #173: what _sru_version_convention_result returns when ubuntu-lint ran
# and the proposed version matches its expected one -- distinct from the
# False of "not applicable / skipped".
_LINT_ACCEPTED = "accepted"


def _sru_version_convention_verdict(
    url, lp_client, package, target_series, proposed_entry, quiet=False
):
    """_sru_version_convention_result with "ubuntu-lint accepted it" folded
    into False, the contract every check-facing caller wants."""
    result = _sru_version_convention_result(
        url, lp_client, package, target_series, proposed_entry, quiet=quiet
    )
    return False if result == _LINT_ACCEPTED else result


def _sru_version_convention_result(
    url, lp_client, package, target_series, proposed_entry, quiet=False
):
    """Shared core of check_sru_version_suffix_convention (#109): given the
    new (top) changelog stanza a proposal adds, fetch the currently
    published changelog for `target_series` and hand both to ubuntu-lint's
    own check_sru_version_string_convention (the same team that owns the
    convention, https://github.com/ubuntu/ubuntu-lint) rather than
    reimplementing its version-suffix logic here.

    Returns a Finding (incomplete -- convention violation), _LINT_ACCEPTED
    (ubuntu-lint ran and the string matches what it expects, #173), False
    (not applicable: nothing published yet for this series, ubuntu-lint
    judged this not an SRU/native package or skipped it, or ubuntu_lint
    isn't installed on this host), or None (any lookup/parse failure --
    retriable, not a guess).

    ubuntu_lint (python3-ubuntu-lint) is absent on this host False rather
    than None -- this is a stable fact about the host, not a transient
    lookup failure, and returning None here would mark every single item
    on this host inconclusive forever (main.py's whole-item gate), not
    just SRU MPs. Logged at warning level (not debug) since it's an
    ongoing capability gap worth an operator's attention, not routine."""
    if ubuntu_lint is None:
        logger.warning(
            "_sru_version_convention_verdict: ubuntu_lint isn't installed "
            "on this host; skipping the SRU version-suffix check."
        )
        return False

    versions = archive_lookup.ubuntu_versions(lp_client.lp, package, series_names=[target_series])
    if versions is None:
        logger.debug("_sru_version_convention_verdict: archive lookup failed; can't determine.")
        return None
    archive_version = _max_published_version(versions)
    if not archive_version:
        # Nothing published yet for this series -- e.g. a brand new
        # package; the convention this check validates only makes sense
        # relative to a prior upload.
        return False

    pub = archive_lookup.published_source(lp_client.lp, package, target_series, archive_version)
    if pub is None:
        logger.debug(
            "_sru_version_convention_verdict: couldn't resolve the publication "
            "for %r %r in %r; can't determine.",
            package,
            archive_version,
            target_series,
        )
        return None
    archive_text = archive_lookup.changelog_text(pub)
    if archive_text is None:
        logger.debug(
            "_sru_version_convention_verdict: couldn't fetch the archive "
            "changelog; can't determine."
        )
        return None

    try:
        parsed = debian_changelog.Changelog(proposed_entry + "\n" + archive_text)
        # #195: ubuntu-lint >= 0.3 looks the versions up on Launchpad; hand
        # it our connection rather than have each call log in anonymously.
        # (#129's dotted-revision workaround is gone: 0.3 has the fix.)
        try:
            context = ubuntu_lint.Context(
                debian_changelog=parsed, launchpad_handle=getattr(lp_client, "lp", None)
            )
        except TypeError as e:
            global _LINT_TOO_OLD_WARNED
            if not _LINT_TOO_OLD_WARNED:
                _LINT_TOO_OLD_WARNED = True
                logger.warning(
                    "The installed ubuntu-lint is older than 0.3 (%s); the SRU "
                    "version checks (13 and 19's example) stay silent until it's "
                    "upgraded.",
                    e,
                )
            return False
        ubuntu_lint.check_sru_version_string_convention(context)
    except ubuntu_lint.LintException as e:
        if e.result == ubuntu_lint.LintResult.SKIP:
            logger.debug("_sru_version_convention_verdict: ubuntu-lint skipped (%s).", e.reason)
            return False
        if e.result == ubuntu_lint.LintResult.FAIL:
            return _sru_version_convention_finding(url, e.reason, quiet=quiet)
        logger.warning(
            "_sru_version_convention_verdict: ubuntu-lint couldn't determine "
            "(%s: %s); can't determine.",
            e.result,
            e.reason,
        )
        return None
    except Exception as e:
        if type(e).__name__ == "DistroDataOutdated":
            # #161: ubuntu-lint asks distro-info for the devel series, and a
            # new one opens before distro-info-data is updated. Not a lookup
            # that succeeds on retry -- treating it as "can't determine"
            # made every SRU item inconclusive, nothing posted, until the
            # data package was updated. Same as ubuntu-lint being absent:
            # this check stays silent.
            logger.warning(
                "_sru_version_convention_verdict: distro-info-data is outdated "
                "on this host (%s); skipping the SRU version-suffix check.",
                e,
            )
            return False
        # Malformed changelog text doesn't necessarily raise inside
        # python-debian's parser (it logs and produces a best-effort,
        # possibly-garbage entry instead) -- fail safe against any other
        # exception from the parse/lookup too, not just LintException.
        logger.warning(
            "_sru_version_convention_verdict: couldn't evaluate the SRU "
            "version convention (%s); can't determine.",
            e,
        )
        return None
    return _LINT_ACCEPTED


# A buildN revision at the end of a version: '1.2.16-1.1build1'.
_BUILD_REVISION_RE = re.compile(r"build(?P<n>\d+)$")

# The only debian/control edit a no-change rebuild legitimately carries:
# update-maintainer's boilerplate (#132). Anything else there is a real
# delta, which is exactly when an `ubuntuN` revision IS correct.
_MAINTAINER_FIELD_RE = re.compile(r"^[+-](XSBC-Original-)?Maintainer:", re.IGNORECASE)


def _changed_lines_by_path(text):
    """{path: [changed lines]} for a unified diff, keyed on the normalized
    '+++' path so it works for both git diffs and debdiffs (whose paths
    carry a version-dir prefix). Only added/removed lines are collected;
    headers and context are skipped."""
    per_path = {}
    current = None
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
        ):
            current = attachments._norm_path(lines[index + 1][4:]) or attachments._norm_path(
                line[4:]
            )
            per_path.setdefault(current, [])
            continue
        if line.startswith("+++ ") or line.startswith("@@") or line.startswith("diff "):
            continue
        if current and line[:1] in "+-":
            per_path[current].append(line)
    return per_path


def _is_no_change_rebuild(text):
    """True when the diff carries no functional change: `debian/changelog`
    only, optionally with update-maintainer's Maintainer/
    XSBC-Original-Maintainer lines in `debian/control` (#132, live: the
    gfarm2fs fuse-transition branch did exactly that). Any other file, or
    any other control field, means a real Ubuntu delta -- and then an
    `ubuntuN` revision is the right answer, not `buildN`. Deliberately
    not keyed on the changelog wording: "rebuild for the <x> transition"
    is just as common as "no-change rebuild", and the phrase says nothing
    about whether a delta is actually present (seb128)."""
    per_path = _changed_lines_by_path(text)
    if not per_path or "debian/changelog" not in per_path:
        return False
    for path, changed in per_path.items():
        if path == "debian/changelog":
            continue
        if path != "debian/control":
            return False
        if any(not _MAINTAINER_FIELD_RE.match(line) for line in changed):
            return False
    return True


def _expected_rebuild_version(old_version):
    """The version a no-change rebuild on top of `old_version` should use:
    buildN incremented when there already is one, else buildN appended
    (https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/
    version-strings/#no-change-rebuilds-build). Live example: on top of
    `1.2.16-1.1build1` the next rebuild is `1.2.16-1.1build2`, not
    `1.2.16-1.1ubuntu1`."""
    match = _BUILD_REVISION_RE.search(old_version)
    if match:
        return f"{old_version[: match.start()]}build{int(match.group('n')) + 1}"
    return f"{old_version}build1"


def _no_change_rebuild_finding(url, proposed_version, expected):
    logger.info(
        "[%s] no-change rebuild proposes %r; expected %r. Adding an incomplete finding.",
        url,
        proposed_version,
        expected,
    )
    return Finding(
        "incomplete",
        f"This is a no-change rebuild, so the version should be "
        f"`{expected}`, not `{proposed_version}`: an `ubuntuN` revision "
        "declares an Ubuntu delta that later merges would try to "
        "preserve. See https://ubuntu.com/project/docs/how-ubuntu-is-made/"
        "concepts/version-strings/#no-change-rebuilds-build",
    )


def check_no_change_rebuild_version(url, lp_obj, lp_client):
    """
    Check 15: a no-change rebuild must use a `buildN` revision
    (design_journal.md #132).

    Triggered by the diff carrying no functional change (see
    _is_no_change_rebuild), not by the changelog wording: "rebuild for
    the <x> transition" is as common as "no-change rebuild", and either
    phrase can sit on an upload that does have a delta (seb128).
    Deliberately not tied to the SRU
    checks -- a no-change rebuild is part of a devel transition, never an
    SRU, and Checks 13/14 skip devel anyway.

    Needs the previous version to be visible in the diff/attachment
    context, since `buildN` increments; returns False when it isn't
    rather than guessing which N is right.

    Returns a Finding (incomplete), False (not a rebuild, already a
    buildN, or nothing to compare against), or None (the diff/attachment
    couldn't be fetched -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        target = attachments.review_target(bug)
        if target is None:
            return None
        if target is False:
            return False
        text = target[1]
        stanza = llm_reviewer._new_changelog_stanza(text)
        if not stanza:
            return False
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
        if not header:
            return False
        proposed_version = header.group("version")
        old_version = _old_changelog_version_from_lines(
            attachments.classify_diff(text).get("changelog_lines") or []
        )
    elif resource_type == "branch_merge_proposal":
        proposed_version, _stanza = _proposed_changelog_entry(lp_obj)
        if proposed_version is None:
            return None
        if not proposed_version:
            return False
        text = diff_text(lp_obj)
        if text is None:
            return None
        if not text:
            return False
        old_version = _old_changelog_version(lp_obj)
    else:
        return False

    if not _is_no_change_rebuild(text):
        return False
    if _BUILD_REVISION_RE.search(proposed_version):
        logger.debug(
            "check_no_change_rebuild_version: %r already carries a buildN revision.",
            proposed_version,
        )
        return False
    if not old_version:
        logger.debug(
            "check_no_change_rebuild_version: the previous version isn't "
            "visible; not guessing which buildN is expected."
        )
        return False

    return _no_change_rebuild_finding(
        url, proposed_version, _expected_rebuild_version(old_version)
    )


def check_sru_version_suffix_convention(url, lp_obj, lp_client):
    """
    Check 13: SRU version-suffix convention (design_journal.md #109).

    A separate MP-side companion to check_stale_version's "proposed >
    archive, nothing to do" common case -- that case is exactly where this
    check matters: does the new version actually follow the `ubuntu0.N`
    (first SRU on top of a release) / incrementing-suffix convention SRUs
    are supposed to use, rather than colliding with the `ubuntuN` numbering
    space regular/devel uploads use? Delegates the actual suffix logic to
    ubuntu-lint's check_sru_version_string_convention (see
    _sru_version_convention_verdict), which also self-skips for anything
    that isn't a stable-series upload -- no separate "is this an SRU" gate
    needed here.

    Input gathering (package/target_series/proposed_version/proposed_entry,
    MP or bug) is shared with check_sru_version_newer_series_precedence via
    _sru_proposal_inputs (design_journal.md #110) -- both checks need the
    exact same four values, only the verdict logic differs.

    Returns a Finding (question/advisory -- ubuntu-lint validates the
    *recommended* convention, not correctness; a version can be fine
    (unused, sorts ahead of the archive, doesn't collide with a newer
    series) without matching the letter of the suffix pattern, so this
    doesn't block sponsoring, see design_journal.md #109's addendum),
    False (not applicable, including when ubuntu_lint isn't installed on
    this host -- see _sru_version_convention_verdict), or None (a
    lookup/parse failure -- retriable, main.py persists no facts).
    """
    result = _sru_proposal_inputs(lp_obj, lp_client)
    if result is None:
        return None
    if result is False:
        return False
    package, target_series, proposed_version, proposed_entry = result

    # #119 (live, python3-defaults MP #511350): `~YY.MM.N` is the documented
    # convention for backports from the development release
    # (version-strings/#backporting-from-the-development-release), which
    # ubuntu-lint doesn't know. Recognise the obvious shape only; whether
    # it really is a backport is the sponsor's call.
    series_order = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_order is None:
        return None
    release = dict(series_order).get(target_series)
    if release and re.search(rf"~{re.escape(release)}\.\d+$", proposed_version):
        logger.debug(
            "check_sru_version_suffix_convention: %r uses the ~%s.N backport "
            "convention; skipping.",
            proposed_version,
            release,
        )
        return False

    verdict = _sru_version_convention_verdict(
        url, lp_client, package, target_series, proposed_entry
    )
    if not isinstance(verdict, Finding) or not release:
        return verdict
    if not re.search(rf"ubuntu0\.{re.escape(release)}\.\d+$", proposed_version):
        return verdict
    consistent = _per_release_versions_needed_elsewhere(
        url, lp_obj, lp_client, target_series, dict(series_order)
    )
    if consistent is None:
        return None
    if consistent:
        logger.info(
            "[%s] %r uses the per-release ubuntu0.%s.N form like this bug's "
            "other series, where it's required; not flagging (#173).",
            url,
            proposed_version,
            release,
        )
        return False
    return verdict


def _per_release_versions_needed_elsewhere(url, lp_obj, lp_client, target_series, releases):
    """#173: True when every other series' debdiff on this bug uses the
    per-release `ubuntu0.YY.MM.N` form, and for at least one of them
    ubuntu-lint itself expects that form -- its base version is shared
    with another release, the documented case for it
    (version-strings, "same version in several releases").

    Trigger: lua-bitop bug #2173901, a security update for jammy
    (`1.0.2-5`, also in bionic and focal) and noble (`1.0.2-7`, only in
    noble), both with the per-release form. The doc requires it for jammy
    and expects `ubuntu0.1` for noble, so Check 13 flagged noble. But one
    scheme across a multi-release update is a consistent, harmless choice
    -- the version still sorts ahead and can't collide, which the
    advisory itself says is what matters -- and nagging about it is noise
    (seb128).

    Bugs only: an MP is one series. False when the bug has no other series
    or any of them doesn't use the per-release form; None when a lookup
    for another series failed (retriable -- not "accepted")."""
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return False
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    targets = bug_review_targets(bug, getattr(lp_client, "lp", None))
    if targets is None:
        return None
    others = [t for t in targets or [] if t.series and t.series != target_series]
    if not others:
        return False
    for other in others:
        release = releases.get(other.series)
        if not release or not re.search(
            rf"ubuntu0\.{re.escape(release)}\.\d+$", other.version or ""
        ):
            return False
    needed = False
    for other in others:
        stanza = llm_reviewer._new_changelog_stanza(other.text)
        result = _sru_version_convention_result(
            url, lp_client, other.package, other.series, stanza
        )
        if result is None:
            return None
        if result == _LINT_ACCEPTED:
            needed = True
    return needed


def _sru_proposal_inputs(lp_obj, lp_client):
    """(package, target_series, proposed_version, proposed_entry) for an
    SRU-shaped proposal -- an MP's new changelog stanza + git target
    branch, or a bug's newest usable debdiff attachment's new stanza +
    the stanza's own suite field (a bug has no git branch to read a
    target from). Shared by every SRU-version check that needs these
    same four inputs (design_journal.md #110's consolidation -- a third
    check needing this exact extraction was one too many independent
    copies to keep in sync by hand).

    Returns the tuple on success, False (not an MP/bug, no package, no
    new changelog stanza, or a suite that isn't a currently-known
    series -- UNRELEASED, a typo, EOL), or None (a lookup/fetch failure
    -- retriable, not a guess)."""
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        return _sru_proposal_inputs_bug(bug, lp_client)
    if resource_type != "branch_merge_proposal":
        return False

    package = _source_package_from_mp(lp_obj)
    if not package:
        return False
    proposed_version, proposed_entry = _proposed_changelog_entry(lp_obj)
    if proposed_version is None:
        logger.debug("_sru_proposal_inputs: diff unreadable; can't determine.")
        return None
    if not proposed_version:
        return False

    target_series = _target_ubuntu_series(lp_obj, lp_client.lp)
    if not target_series:
        logger.debug(
            "_sru_proposal_inputs: couldn't determine the target series; can't determine."
        )
        return None

    return package, target_series, proposed_version, proposed_entry


def _sru_proposal_inputs_bug(bug, lp_client):
    """_sru_proposal_inputs's bug-side path: the proposed package/
    version/entry come from the newest usable debdiff attachment's new
    changelog stanza (attachments.review_target -- memoized, free after
    checks 8/10), and the target series from the stanza's own suite
    field ('pkg (1.2-3ubuntu1) noble; urgency=...') -- the authoritative
    signal here, same approach as _stale_version_bug. A suite that isn't
    a currently-known series (UNRELEASED, a typo, an EOL series) ->
    skip, don't guess."""
    target = attachments.review_target(bug)
    if target is None:
        return None
    if target is False:
        return False
    _attachment, text = target

    stanza = llm_reviewer._new_changelog_stanza(text)
    if not stanza:
        logger.debug("_sru_proposal_inputs_bug: no new changelog entry; skipping.")
        return False
    header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
    if not header:
        logger.debug("_sru_proposal_inputs_bug: unparseable entry header; skipping.")
        return False
    package = header.group("pkg")
    proposed_version = header.group("version")
    suite = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())

    series_pairs = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_pairs is None:
        logger.debug("_sru_proposal_inputs_bug: series lookup failed; can't determine.")
        return None
    if suite not in (name for name, _version in series_pairs):
        logger.debug(
            "_sru_proposal_inputs_bug: suite %r isn't a currently-known series; skipping.",
            suite,
        )
        return False

    return package, suite, proposed_version, stanza


def _sru_version_precedence_finding(url, not_landed, reused_elsewhere):
    """Builds the Finding for _sru_version_precedence_verdict's two
    problem categories, each with its own framing (design_journal.md
    #117, live-found): a version-number wrapper ("doesn't look safe to
    use") was wrong for not_landed -- that's a process/policy gap (the
    fix isn't in devel yet), not a version-safety one, and no version
    number would fix it. Only reused_elsewhere is actually about the
    version choice itself."""
    logger.info(
        "[%s] proposed SRU version has %d version-precedence problem(s) "
        "(%d not-landed, %d reused-elsewhere). Adding an incomplete finding.",
        url,
        len(not_landed) + len(reused_elsewhere),
        len(not_landed),
        len(reused_elsewhere),
    )
    parts = []
    if not_landed:
        bullets = "\n".join(f"- {p}" for p in not_landed)
        parts.append(
            "The fix doesn't appear to have landed in a newer series yet, "
            "which SRU policy requires before it can land here:\n"
            f"{bullets}"
        )
    if reused_elsewhere:
        bullets = "\n".join(f"- {p}" for p in reused_elsewhere)
        parts.append(
            f"The proposed version can't be used:\n{bullets}\nPlease pick a different version."
        )
    return Finding("incomplete", "\n".join(parts))


def _extends_version(proposed, base):
    """True when `proposed` is `base` plus a series-specific suffix
    (`0.2.2-0ubuntu3` -> `0.2.2-0ubuntu3.22.04.1`). #124: a newer series
    sitting on that very base holds the same upload this SRU derives
    from, so it isn't "behind" -- each series adds its own suffix to the
    shared base and they sort by series version (noble's eventual
    `...3.24.04.1` sorts above jammy's `...3.22.04.1`)."""
    return any(proposed.startswith(f"{base}{sep}") for sep in (".", "~", "+"))


def _mp_covered_series(lp_obj, series_names):
    """Series covered by a linked merge proposal (any status but
    Rejected/Superseded), across the item's own bugs -- #124: a series
    with a review in flight must not be called "not landed". 'devel'
    venues map to the last (devel) series name. Best-effort: an empty
    set on any lookup failure."""
    covered = set()
    try:
        resource_type = lp_obj.resource_type_link.split("#")[-1]
        if resource_type in ("bug", "bug_task"):
            bugs = [lp_obj.bug if resource_type == "bug_task" else lp_obj]
        else:
            bugs = list(lp_obj.bugs)
        for bug in bugs:
            for mp in bug.linked_merge_proposals:
                if mp.queue_status in _INACTIVE_MP_STATUSES:
                    continue
                venue = _bug_sponsoring_venue_series(mp)
                if venue == "devel":
                    covered.add(series_names[-1])
                elif venue:
                    covered.add(venue)
    except Exception as e:
        logger.debug("_mp_covered_series: couldn't read linked MPs (%s); assuming none.", e)
        return set()
    return covered


def _same_bug_debdiffs(lp_obj, lp):
    """#175: the other series' debdiffs on the bug under review, as
    bug_review_targets picks them (newest per series) -- [] for an MP or a
    single-series bug, None when an attachment couldn't be read."""
    if lp_obj is None:
        return []
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type not in ("bug", "bug_task"):
        return []
    bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
    targets = bug_review_targets(bug, lp)
    if targets is None:
        return None
    return [t for t in targets or [] if t.series and t.version]


def _sru_version_precedence_verdict(
    url, lp_client, package, target_series, proposed_version, lp_obj=None
):
    """
    Two independently provable correctness problems with a proposed SRU
    version (design_journal.md #110), checked against real archive state
    rather than a recommended string pattern (contrast
    check_sru_version_suffix_convention, which is advisory precisely
    because it can't tell correct-but-unconventional from actually
    wrong):

    1. Every series newer than target_series must currently publish a
       HIGHER version than the one proposed -- otherwise a future
       upgrade past that series would see this SRU's version as the
       newer one and keep it, silently skipping whatever that series
       actually ships. Strict `<` only (design_journal.md #116, live-
       found): a newer series whose CURRENT version is strictly lower
       than proposed is airtight proof the fix hasn't landed there yet
       -- landing a fix necessarily means an upload happened, which
       necessarily raises that series' version, so there's no scenario
       where the fix landed but the version stayed lower. Equality is
       deliberately NOT included here -- that means this exact version
       is already published in that series, which is (2)'s "reused
       elsewhere" case with more precise wording, not "not landed yet".
       A newer series with no publication at all is skipped (removed/
       never-synced package there, not a version problem -- mirrors
       check_sru_newer_series's #69 exemption).
    2. The proposed version must never have been published anywhere in
       the archive's history for THIS package, in any OTHER series --
       Ubuntu's pool is shared across every series (one set of files
       per (source, version), regardless of which series publishes it),
       so a version already claimed by an unrelated series' upload --
       even one long superseded there -- can't be reused. This is
       genuinely not covered by (1): once that other series has moved
       on to something newer still, its CURRENT version no longer shows
       the collision at all (found live, seb128: a resolute SRU
       proposing a version stonking used once, before syncing a newer
       upstream from Debian, would pass (1) cleanly). Deliberately
       excludes a match in target_series itself -- that's
       check_stale_version's own territory (its "already uploaded"/
       "version collision" cases), reporting it again here would only
       duplicate that finding.

    Returns a Finding (incomplete -- both are provable archive facts,
    not soft judgment calls), False (clean, or target_series isn't in
    the currently-supported series set -- out of scope, not a guess),
    or None (any lookup failure -- retriable).
    """
    series_order = archive_lookup.supported_series_ordered(lp_client.lp)
    if series_order is None:
        logger.debug("_sru_version_precedence_verdict: series lookup failed; can't determine.")
        return None
    series_names = [name for name, _version in series_order]
    if target_series not in series_names:
        logger.debug(
            "_sru_version_precedence_verdict: target series %r not in the "
            "supported set; skipping.",
            target_series,
        )
        return False

    not_landed = []
    mp_covered = _mp_covered_series(lp_obj, series_names) if lp_obj is not None else set()
    same_bug = _same_bug_debdiffs(lp_obj, getattr(lp_client, "lp", None))
    if same_bug is None:
        logger.debug("_sru_version_precedence_verdict: a debdiff was unreadable; can't determine.")
        return None
    # #175 (live, tp-smapi bug #2173763): a newer series whose own debdiff
    # is on this same bug, with a version sorting above the proposed one,
    # is being fixed alongside -- like a linked MP in flight (#124). Which
    # to upload first is the sponsor's call. A lower version there would
    # still break the upgrade path, so that doesn't count. An equal one is
    # the duplicate reported below, not also "not landed".
    debdiff_covered = {
        t.series
        for t in same_bug
        if t.series != target_series
        and archive_lookup.version_compare(t.version, proposed_version) >= 0
    }

    newer = series_names[series_names.index(target_series) + 1 :]
    for series_name in newer:
        versions = archive_lookup.ubuntu_versions(
            lp_client.lp, package, series_names=[series_name]
        )
        if versions is None:
            logger.debug(
                "_sru_version_precedence_verdict: archive lookup failed for %r; can't determine.",
                series_name,
            )
            return None
        newer_version = _max_published_version(versions)
        if not newer_version:
            continue
        if _extends_version(proposed_version, newer_version):
            # Same base upload, series-specific suffix on top (#124).
            logger.debug(
                "_sru_version_precedence_verdict: %r extends %r's %r; same base, skipping.",
                proposed_version,
                series_name,
                newer_version,
            )
            continue
        if series_name in mp_covered:
            logger.debug(
                "_sru_version_precedence_verdict: %r has a linked MP in "
                "flight; not claiming the fix hasn't landed (#124).",
                series_name,
            )
            continue
        if series_name in debdiff_covered:
            logger.debug(
                "_sru_version_precedence_verdict: %r has its own debdiff on "
                "this bug, sorting above %r; not claiming the fix hasn't "
                "landed (#175).",
                series_name,
                proposed_version,
            )
            continue
        if archive_lookup.version_compare(newer_version, proposed_version) < 0:
            label = "(the development release) " if series_name == series_names[-1] else ""
            not_landed.append(
                f"`{series_name}` {label}is still at `{newer_version}` "
                f"(proposed: `{proposed_version}`)"
            )

    publications = archive_lookup.any_series_publication(lp_client.lp, package, proposed_version)
    if publications is None:
        logger.debug(
            "_sru_version_precedence_verdict: any-series publication lookup "
            "failed; can't determine."
        )
        return None
    elsewhere = []
    for pub in publications:
        series_name = archive_lookup.publication_series_name(pub)
        if series_name is None:
            logger.debug(
                "_sru_version_precedence_verdict: couldn't resolve a "
                "matching publication's series; can't determine."
            )
            return None
        if series_name != target_series:
            elsewhere.append(series_name)
    reused_elsewhere = []
    if elsewhere:
        reused_elsewhere.append(
            f"`{proposed_version}` was already published in "
            f"{', '.join(sorted(set(elsewhere)))} -- Ubuntu's archive pool "
            "is shared across series, so this exact version can't be "
            "reused for a different upload"
        )
    # #175: the same bug proposing this exact version for another series
    # too (tp-smapi bug #2173763: resolute and stonking both
    # `0.45-1ubuntu2`) -- only one of them could ever be uploaded.
    for other in sorted(
        {t.series for t in same_bug if t.series != target_series and t.version == proposed_version}
    ):
        reused_elsewhere.append(
            f"`{proposed_version}` is also proposed for `{other}` on this bug -- "
            "a version can only be uploaded once across all series, so each "
            "series' upload needs its own"
        )

    if not not_landed and not reused_elsewhere:
        return False
    return _sru_version_precedence_finding(url, not_landed, reused_elsewhere)


def check_sru_version_newer_series_precedence(url, lp_obj, lp_client):
    """
    Check 14: SRU version-precedence correctness (design_journal.md #110).

    Companion to check_sru_version_suffix_convention (#109), same input
    gathering (_sru_proposal_inputs) but a stricter, blocking verdict:
    where #109 checks whether the version follows the *recommended*
    convention, this checks whether it's actually *safe* -- provable
    from real archive state rather than a string pattern (see
    _sru_version_precedence_verdict for the two problems it looks for).

    Deliberately has no separate "is this an SRU" gate, unlike #109
    (which relies on ubuntu-lint's own is_stable_release()). For a
    devel-targeted MP, leg 1 (newer-series ordering) is naturally a
    no-op -- nothing is newer than devel -- but leg 2 (cross-series
    version reuse) still runs, and that's kept on purpose: reusing a
    version that already exists elsewhere in the archive is a real
    problem regardless of whether the target is an SRU or devel, so
    there's no reason to gate it away.

    Returns a Finding (incomplete), False (not applicable), or None (a
    lookup/parse failure -- retriable, main.py persists no facts).
    """
    result = _sru_proposal_inputs(lp_obj, lp_client)
    if result is None:
        return None
    if result is False:
        return False
    package, target_series, proposed_version, _proposed_entry = result

    return _sru_version_precedence_verdict(
        url, lp_client, package, target_series, proposed_version, lp_obj=lp_obj
    )


_XSBC_ORIGINAL_MAINTAINER_RE = re.compile(
    r"^\+XSBC-Original-Maintainer:", re.MULTILINE | re.IGNORECASE
)


def _is_first_ubuntu_delta(old_version, proposed_version):
    """True when `old_version` (what the package looked like before this
    change) carries no 'ubuntu' revision but `proposed_version` does --
    the package's first-ever Ubuntu delta, the case
    https://ubuntu.com/project/docs/contributors/updating/
    make-changes-to-a-package/#updating-the-maintainer asks for an
    XSBC-Original-Maintainer field."""
    return "ubuntu" not in old_version.lower() and "ubuntu" in proposed_version.lower()


def _xsbc_original_maintainer_finding(url):
    logger.info(
        "[%s] first Ubuntu delta with no XSBC-Original-Maintainer field. "
        "Adding an advisory finding.",
        url,
    )
    return Finding(
        "question",
        "This looks like the package's first Ubuntu delta, but "
        "`debian/control` doesn't add an `XSBC-Original-Maintainer` field "
        "preserving the Debian maintainer -- see "
        "https://ubuntu.com/project/docs/contributors/updating/"
        "make-changes-to-a-package/#updating-the-maintainer. Please add "
        "it if you can; otherwise a sponsor can do it before upload.",
        kind="advisory",
    )


def check_xsbc_original_maintainer(url, lp_obj, lp_client):
    """
    Check 12: a package's first Ubuntu delta should add an
    `XSBC-Original-Maintainer` field to `debian/control`, preserving the
    Debian maintainer once `Maintainer:` is reassigned to Ubuntu (or a
    team/flavor's own address -- deliberately not verified here, seb128:
    matching that content would be flaky, teams tweak it). Detected by
    comparing the proposed version against the version before this
    change: no 'ubuntu' revision before, one now.

    "Before this change" comes from the changelog diff's own context
    (`_old_changelog_version`/`_old_changelog_version_from_lines`, free --
    already used by Check 8), falling back to the archive's currently
    published version for the target series when the diff doesn't show
    enough context (same lazy-lookup shape as Check 8's nativeness
    check). Exempt: merge MPs and sync requests (their proposed version
    is not a delta at all).

    Advisory, not blocking (seb128): "do it if you can, but otherwise can
    be done by the maintainer before upload" -- a sponsor can trivially
    add this at upload time, so it doesn't need to bounce the
    contribution back.

    The version test can't see a `buildN` upload that ran update-maintainer
    anyway (#198), so before firing, the previous version's .dsc is
    checked for `Original-Maintainer:`.

    Returns a Finding (question/advisory), False (not a first delta, or
    the field is already present -- in the diff or the previous .dsc), or
    None (diff/archive lookup failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        if llm_reviewer._is_sync(getattr(bug, "title", ""), getattr(bug, "description", "")):
            return False
        target = attachments.review_target(bug)
        if target is None:
            return None
        if target is False:
            return False
        _attachment, text = target
        stanza = llm_reviewer._new_changelog_stanza(text)
        if not stanza:
            return False
        header = _CHANGELOG_HEADER_RE.match(stanza.splitlines()[0])
        if not header:
            return False
        package = header.group("pkg")
        proposed_version = header.group("version")
        suite = _POCKET_SUFFIX_RE.sub("", header.group("suite").lower())
        info = attachments.classify_diff(text)
        old_version = (
            _old_changelog_version_from_lines(info["changelog_lines"])
            if info["changelog_lines"]
            else None
        )
        target_series = suite
    elif resource_type == "branch_merge_proposal":
        merge = _is_merge_proposal(lp_obj)
        if merge is None:
            return None
        if merge:
            return False
        package = _source_package_from_mp(lp_obj)
        proposed_version, _entry = _proposed_changelog_entry(lp_obj)
        if proposed_version is None:
            return None
        if proposed_version is False:
            return False
        old_version = _old_changelog_version(lp_obj)
        target_series = _target_ubuntu_series(lp_obj, lp_client.lp)
    else:
        return False

    if not package:
        return False

    if old_version is None:
        # Diff context too short to see the prior entry -- fall back to
        # what's currently published for the target series.
        if not target_series:
            return None
        versions = archive_lookup.ubuntu_versions(lp_client.lp, package, [target_series])
        if versions is None:
            return None
        old_version = _max_published_version(versions)
        if old_version is None:
            # Nothing published there at all (a new package) -- no
            # baseline to compare against.
            return False

    if not _is_first_ubuntu_delta(old_version, proposed_version):
        return False

    if resource_type == "branch_merge_proposal":
        full_text = diff_text(lp_obj)
    else:
        full_text = text
    if not isinstance(full_text, str):
        return None
    if _XSBC_ORIGINAL_MAINTAINER_RE.search(full_text):
        return False
    # #198 (live, hwloc bug #2171267): a version without `ubuntu` can still
    # have had update-maintainer run -- some no-change rebuilds (`buildN`)
    # do. The previous version's .dsc says for sure; only fetched here,
    # where the cheap version test would otherwise fire.
    if target_series:
        recorded = archive_lookup.original_maintainer_recorded(
            lp_client.lp, package, target_series, old_version
        )
        if recorded is None:
            return None
        if recorded:
            logger.debug(
                "check_xsbc_original_maintainer: %s %s already records the "
                "original maintainer; not a first delta.",
                package,
                old_version,
            )
            return False
    return _xsbc_original_maintainer_finding(url)


# --- Check 16: new patches need a DEP-3 header (#151) ------------------------

_DEP3_POLICY_URL = "https://ubuntu.com/project/docs/how-ubuntu-is-made/concepts/patches/"
# A new file's only hunk: "@@ -0,0 +1,N @@" (N omitted when 1).
_NEW_FILE_HUNK_RE = re.compile(r"^@@ -0,0 \+1(?:,(\d+))? @@")
# Where a patch's header ends and its own diff begins.
_PATCH_BODY_START_RE = re.compile(r"^(Index: |--- |\+\+\+ |diff |=== )")
# DEP-3's one mandatory field; Subject: is its alias (git format-patch).
_DEP3_DESCRIPTION_RE = re.compile(r"^(Description|Subject):\s*\S", re.IGNORECASE | re.MULTILINE)


def _added_files(text):
    """{path: content} for the files a unified diff creates -- those whose
    only hunk is "@@ -0,0 +1,N @@" -- with paths normalized like
    attachments.classify_diff (first component stripped). Works for MP
    (git) diffs and debdiffs alike: a new file is "--- /dev/null" in one
    and an epoch-dated old path in the other, but the hunk is the same.
    Lines are consumed by the hunk's count, so a patch's own "--- a/..."
    lines (prefixed "+" here) can't be mistaken for file boundaries."""
    files = {}
    path = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("+++ "):
            path = attachments._norm_path(line[4:])
        else:
            match = _NEW_FILE_HUNK_RE.match(line)
            if match and path:
                count = int(match.group(1) or 1)
                body = [ln[1:] for ln in lines[i + 1 : i + 1 + count] if ln.startswith("+")]
                files[path] = "\n".join(body)
                i += count
        i += 1
    return files


def _patches_without_dep3_header(text):
    """New debian/patches/ files whose header (everything before the
    patch's own diff starts) has no Description:/Subject: field."""
    missing = []
    for path, content in sorted(_added_files(text).items()):
        name = path.rsplit("/", 1)[-1]
        if not path.startswith("debian/patches/") or "series" in name or name == "README":
            continue
        header = []
        for line in content.splitlines():
            if _PATCH_BODY_START_RE.match(line):
                break
            header.append(line)
        if not _DEP3_DESCRIPTION_RE.search("\n".join(header)):
            missing.append(path)
    return missing


def _dep3_finding(url, paths):
    names = ", ".join(f"`{p}`" for p in paths)
    noun = "patch" if len(paths) == 1 else "patches"
    verb = "has" if len(paths) == 1 else "have"
    logger.info("[%s] new %s without a DEP-3 header: %s.", url, noun, names)
    return Finding(
        "incomplete",
        f"The new {noun} {names} {verb} no DEP-3 header. Please add one "
        "describing the change: at least `Description:`, plus `Origin:` (or "
        "`Author:`), `Bug-Ubuntu:` and `Forwarded:` where they apply. See "
        f"{_DEP3_POLICY_URL}",
    )


def check_dep3_patch_header(url, lp_obj, lp_client):
    """
    Check 16: a newly added debian/patches patch must carry a DEP-3 header
    (design_journal.md #151; trigger: golang-github-a-h-templ MP #512397,
    whose new patch started straight at "Index:"). Ubuntu's patches policy
    (_DEP3_POLICY_URL, "When (not) to rewrite a patch header") requires one
    when introducing a new patch.

    Deliberately narrow (seb128): fires only when a NEW patch file has no
    Description:/Subject: at all -- DEP-3's one mandatory field, Subject:
    covering git format-patch headers. Header quality, Origin:/Forwarded:,
    and modified existing patches (the policy's "substantive change"
    and SRU exceptions are a judgement) are left to humans. Merge MPs and
    merge bugs are skipped: their patches are carried, not written for
    this upload.

    MPs read the preview diff; bugs the newest usable debdiff
    (attachments.review_target). Returns an incomplete Finding, False, or
    None (diff/attachment unreadable, or merge detection failed --
    retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        if _MERGE_BUG_TITLE_RE.match(getattr(bug, "title", "") or ""):
            return False
        target = attachments.review_target(bug)
        if target is None:
            return None
        if target is False:
            return False
        missing = _patches_without_dep3_header(target[1])
        return _dep3_finding(url, missing) if missing else False
    if resource_type != "branch_merge_proposal":
        return False

    text = diff_text(lp_obj)
    if text is None:
        return None
    if text is False or not text.strip():
        return False
    missing = _patches_without_dep3_header(text)
    if not missing:
        logger.debug("check_dep3_patch_header: no new patch without a header.")
        return False
    # Only now pay the merge classification (it may need a lookup).
    merge = _is_merge_proposal(lp_obj)
    if merge is None:
        return None
    if merge:
        logger.debug("check_dep3_patch_header: merge MP; carried patches. Skipping.")
        return False
    return _dep3_finding(url, missing)


# --- Check 17: released changelog entries must not be edited (#155) ----------

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def _edited_released_entries(changelog_lines):
    """
    The changelog entries below the new one that the diff edits, as
    (count, names): how many distinct entries were touched and the
    "pkg version" of those whose header is visible in the diff.

    Works on the diff, not a parsed changelog (python-debian needs the whole
    file; a diff has fragments). Walking each hunk in old-file order, the
    entry a line belongs to is the last header seen as context or as a
    removed line; added lines before the first such header in a hunk that
    starts at the top of the file are the new entry. Any other added or
    removed line -- whitespace and line endings included (seb128: those get
    bounced by hand today) -- edits history.

    Returns None when no new entry was added at the top (Check 9's case, or
    an in-place edit of an UNRELEASED top entry). Edits to an UNRELEASED
    entry are fine (never uploaded); an edit whose entry header isn't in its
    hunk counts unless the old top entry itself is UNRELEASED, the only
    entry it could then be part of without being released.
    """
    new_entry = False
    top_suite = None
    edited = []  # one key per edited entry: "pkg version", or the hunk's index
    current = None
    at_top = False
    hunk_index = 0
    for line in changelog_lines or []:
        hunk = _HUNK_HEADER_RE.match(line)
        if hunk:
            at_top = hunk.group(1) in ("0", "1")
            current = None
            hunk_index += 1
            continue
        if not line or line[0] not in " +-" or line.startswith(("--- ", "+++ ")):
            continue  # file headers, "\ No newline at end of file"
        sign, header = line[0], _CHANGELOG_HEADER_RE.match(line[1:])
        if sign in " -" and header:
            current = header
            if top_suite is None and at_top:
                top_suite = header.group("suite").lower()
        if sign == " ":
            continue
        if current is None and at_top:
            new_entry = new_entry or (sign == "+" and header is not None)
            continue  # the new entry's own lines
        suite = current.group("suite").lower() if current else top_suite
        if suite == "unreleased":
            continue
        key = f"{current.group('pkg')} {current.group('version')}" if current else hunk_index
        if key not in edited:
            edited.append(key)
    if not new_entry:
        return None
    return len(edited), [key for key in edited if isinstance(key, str)]


def _released_entry_edit_finding(url, count, names):
    listed = f" ({', '.join(f'`{n}`' for n in names)})" if names else ""
    what = (
        f"an existing `debian/changelog` entry{listed}"
        if count == 1
        else f"existing `debian/changelog` entries{listed}"
    )
    verb = "was" if count == 1 else "were"
    logger.info("[%s] the diff edits released changelog entries: %s.", url, names or count)
    return Finding(
        "incomplete",
        f"The diff also changes {what} that {verb} already uploaded. Released entries are "
        "a record of past uploads and shouldn't be edited: please limit your changelog "
        "changes to the new entry at the top.",
    )


def check_released_changelog_edit(url, lp_obj, lp_client):
    """
    Check 17: the diff edits a changelog entry that was already uploaded
    (design_journal.md #155; trigger: python-awscurl MP #511734, which
    reworded the 0.44-0ubuntu1 entry and added a bullet to it while adding
    0.44-0ubuntu2 on top). Released entries record past uploads; a sponsor
    has to undo such edits before uploading.

    Blocking, no whitespace exception (seb128: editor-normalized spacing or
    line endings in old entries is a common bounce). Skipped: merges (their
    diffs legitimately rewrite changelog history, #26), diffs that add no
    new entry (Check 9's business), edits to an UNRELEASED entry.

    MPs read the preview diff; bugs the debdiff under review
    (attachments.review_target, per series since #154). Returns an
    incomplete Finding, False, or None (diff/attachment unreadable, or merge
    detection failed -- retriable).
    """
    resource_type = lp_obj.resource_type_link.split("#")[-1]
    if resource_type in ("bug", "bug_task"):
        bug = lp_obj.bug if resource_type == "bug_task" else lp_obj
        if _MERGE_BUG_TITLE_RE.match(getattr(bug, "title", "") or ""):
            return False
        target = attachments.review_target(bug)
        if target is None:
            return None
        if target is False:
            return False
        edited = _edited_released_entries(attachments.classify_diff(target[1])["changelog_lines"])
        if not edited or not edited[0]:
            return False
        return _released_entry_edit_finding(url, *edited)
    if resource_type != "branch_merge_proposal":
        return False

    text = diff_text(lp_obj)
    if text is None:
        return None
    if text is False or not text.strip():
        return False
    edited = _edited_released_entries(attachments.classify_diff(text)["changelog_lines"])
    if not edited or not edited[0]:
        logger.debug("check_released_changelog_edit: no released entry edited.")
        return False
    merge = _is_merge_proposal(lp_obj)
    if merge is None:
        return None
    if merge:
        logger.debug("check_released_changelog_edit: merge MP; history rewrites expected.")
        return False
    return _released_entry_edit_finding(url, *edited)
