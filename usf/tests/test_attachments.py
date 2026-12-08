"""The bug-attachment content foundation (#62): fetching, gunzipping,
classifying and selecting patch/debdiff attachments, plus Check 8's
bug-side path built on top of it."""

import datetime
import gzip
import types

from fakes import FakeAttachment, FakeBug, FakeTask, FakeTriageClient

import archive_lookup
import attachments
import checks
import llm_reviewer

URL = "url"

# A real-world-shaped debdiff (diff -Nru style: version-dir prefixes, no
# git headers): new changelog entry + a direct upstream source edit.
DEBDIFF = """\
diff -Nru testpkg-1.2/debian/changelog testpkg-1.2/debian/changelog
--- testpkg-1.2/debian/changelog\t2026-06-01 10:00:00.000000000 +0200
+++ testpkg-1.2/debian/changelog\t2026-07-11 10:00:00.000000000 +0200
@@ -1,3 +1,10 @@
+testpkg (1.2-3ubuntu2) stonking; urgency=medium
+
+  * Fix the resize crash (LP: #2000001).
+
+ -- Riku <riku@example.com>  Fri, 10 Jul 2026 10:00:00 +0200
+
 testpkg (1.2-3ubuntu1) stonking; urgency=medium

   * Old entry.
diff -Nru testpkg-1.2/src/framebuffer.cpp testpkg-1.2/src/framebuffer.cpp
--- testpkg-1.2/src/framebuffer.cpp\t2026-06-01 10:00:00.000000000 +0200
+++ testpkg-1.2/src/framebuffer.cpp\t2026-07-11 10:00:00.000000000 +0200
@@ -1 +1 @@
-int old;
+int fixed;
"""

DEBDIFF_PATCHES_ONLY = """\
diff -Nru testpkg-1.2/debian/changelog testpkg-1.2/debian/changelog
--- testpkg-1.2/debian/changelog\t2026-06-01 10:00:00.000000000 +0200
+++ testpkg-1.2/debian/changelog\t2026-07-11 10:00:00.000000000 +0200
@@ -1,3 +1,10 @@
+testpkg (1.2-3ubuntu2) stonking; urgency=medium
+
+  * Fix the resize crash (LP: #2000001).
+
+ -- Riku <riku@example.com>  Fri, 10 Jul 2026 10:00:00 +0200
+
 testpkg (1.2-3ubuntu1) stonking; urgency=medium
diff -Nru testpkg-1.2/debian/patches/fix.patch testpkg-1.2/debian/patches/fix.patch
--- testpkg-1.2/debian/patches/fix.patch\t1970-01-01 01:00:00.000000000 +0100
+++ testpkg-1.2/debian/patches/fix.patch\t2026-07-11 10:00:00.000000000 +0200
@@ -0,0 +1 @@
+the patch content
"""

# A plain upstream patch: no debian/ file at all -- a normal shape.
PLAIN_PATCH = """\
--- a/src/framebuffer.cpp
+++ b/src/framebuffer.cpp
@@ -1 +1 @@
-int old;
+int fixed;
"""


def _bug(atts, title="crash on resize"):
    return FakeBug(title=title, attachments=atts)


def test_classify_debdiff_paths_strip_the_version_dir():
    info = attachments.classify_diff(DEBDIFF)
    assert info["debian_paths"] == ["debian/changelog"]
    assert info["other_paths"] == ["src/framebuffer.cpp"]
    assert any("testpkg (1.2-3ubuntu2)" in line for line in info["changelog_lines"])


def test_classify_git_style_diff_too():
    info = attachments.classify_diff(
        "diff --git a/debian/rules b/debian/rules\n"
        "--- a/debian/rules\n+++ b/debian/rules\n@@ -1 +1 @@\n-a\n+b\n"
    )
    assert info["debian_paths"] == ["debian/rules"]
    assert info["other_paths"] == []


# #176 (live, nvidia-graphics-drivers-595 bug #2173513): `git diff
# --no-prefix` run inside the package tree -- no a/ b/, no version dir.
NO_PREFIX_DEBDIFF = """\
diff --git debian/changelog debian/changelog
index dd9a630..c6fd2f6 100644
--- debian/changelog
+++ debian/changelog
@@ -1,3 +1,10 @@
+testpkg (1.2-3ubuntu2) stonking; urgency=medium
+
+  * Fix the shutdown hang (LP: #2000001).
+
+ -- Dev <dev@example.com>  Fri, 10 Jul 2026 10:00:00 +0200
+
 testpkg (1.2-3ubuntu1) stonking; urgency=medium
diff --git debian/dkms/patches/fix.patch debian/dkms/patches/fix.patch
new file mode 100644
--- /dev/null
+++ debian/dkms/patches/fix.patch
@@ -0,0 +1 @@
+the patch content
"""


def test_classify_a_diff_without_any_path_prefix():
    info = attachments.classify_diff(NO_PREFIX_DEBDIFF)
    assert info["debian_paths"] == ["debian/changelog", "debian/dkms/patches/fix.patch"]
    assert info["other_paths"] == []
    assert any("testpkg (1.2-3ubuntu2)" in line for line in info["changelog_lines"])


def test_a_no_prefix_debdiff_is_not_called_a_plain_patch():
    bug = _bug([FakeAttachment("fix.debdiff", type="Patch", content=NO_PREFIX_DEBDIFF)])
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_path_normalisation():
    for raw, expected in (
        ("a/debian/changelog", "debian/changelog"),
        ("testpkg-1.2/debian/changelog\t2026-07-11", "debian/changelog"),
        ("debian/changelog", "debian/changelog"),  # #176: nothing to strip
        ("debian/debian/changelog", "debian/changelog"),  # a top dir named debian
        ("b/src/foo.c", "src/foo.c"),
        ("/dev/null", None),
    ):
        assert attachments._norm_path(raw) == expected, raw


def test_attachment_text_gunzips():
    att = FakeAttachment("fix.debdiff.gz", type="Patch", content=gzip.compress(DEBDIFF.encode()))
    assert attachments.attachment_text(att) == DEBDIFF


def test_attachment_text_over_the_cap_is_unusable():
    big = "--- a/x\n+++ b/x\n" + "+x\n" * (attachments.MAX_ATTACHMENT_BYTES // 3 + 1)
    att = FakeAttachment("big.debdiff", content=big)
    assert attachments.attachment_text(att) is False


def test_oversized_attachment_is_not_fetched_in_full():
    # #145: the cap used to be applied after reading everything, so a 400MB
    # upload with a patch-shaped name was downloaded in full just to be
    # rejected -- slow enough to time out, which fails the item rather than
    # skipping the attachment.
    big = "--- a/x\n+++ b/x\n" + "+x\n" * (attachments.MAX_ATTACHMENT_BYTES // 3 + 1)
    att = FakeAttachment("big.debdiff", content=big)
    assert attachments.attachment_text(att) is False
    assert att.data.last_read_size == attachments.MAX_ATTACHMENT_BYTES + 1


def test_gzip_bomb_is_capped_not_inflated():
    bomb = gzip.compress(b"--- a/x\n+++ b/x\n" + b"0" * (64 * 1024 * 1024))
    att = FakeAttachment("bomb.diff.gz", content=bomb)
    assert attachments.attachment_text(att) is False


def test_non_diff_content_is_unusable():
    att = FakeAttachment("screenshot.patch", content="not a diff at all")
    assert attachments.attachment_text(att) is False


def test_fetch_failure_is_none():
    att = FakeAttachment("fix.debdiff", fail_fetch=True)
    assert attachments.attachment_text(att) is None


def test_review_target_picks_the_newest_usable():
    old = FakeAttachment("v1.debdiff", content=PLAIN_PATCH)
    new = FakeAttachment("v2.debdiff", content=DEBDIFF)
    picked, text = attachments.review_target(_bug([old, new]))
    assert picked is new
    assert text == DEBDIFF


def test_review_target_skips_unusable_and_falls_back():
    tarball = FakeAttachment("src.patch", content="binary junk")
    real = FakeAttachment("fix.debdiff", content=DEBDIFF)
    picked, _text = attachments.review_target(_bug([real, tarball]))
    assert picked is real


def test_review_target_no_candidates_is_false():
    assert attachments.review_target(_bug([FakeAttachment("log.txt")])) is False


def test_review_target_fetch_failure_is_none():
    atts = [FakeAttachment("fix.debdiff", fail_fetch=True)]
    assert attachments.review_target(_bug(atts)) is None


def _classify_bug_side(monkeypatch, native, series_known=True):
    """Stub the #77 nativeness lookup and the stanza-suite validation."""
    monkeypatch.setattr(
        archive_lookup,
        "supported_series_ordered",
        lambda lp: [("stonking", "26.10")] if series_known else [],
    )
    monkeypatch.setattr(archive_lookup, "is_native_source", lambda lp, package, series: native)


def _plain_lp():
    return types.SimpleNamespace(lp=types.SimpleNamespace())


def test_check8_bug_side_fires_on_a_direct_edit_debdiff(monkeypatch):
    _classify_bug_side(monkeypatch, native=False)
    bug = _bug([FakeAttachment("fix.debdiff", type="Patch", content=DEBDIFF)])
    finding = checks.check_direct_source_edit(URL, bug, _plain_lp())
    assert finding.tier == "incomplete"
    assert "The attached debdiff edits" in finding.message
    assert "`src/framebuffer.cpp`" in finding.message
    assert "debian/patches" in finding.message


def test_check8_bug_side_debdiff_with_proper_patches_is_clean():
    bug = _bug([FakeAttachment("fix.debdiff", content=DEBDIFF_PATCHES_ONLY)])
    assert checks.check_direct_source_edit(URL, bug, None) is False


def test_check8_bug_side_plain_patch_is_a_normal_shape():
    bug = _bug([FakeAttachment("fix.patch", type="Patch", content=PLAIN_PATCH)])
    assert checks.check_direct_source_edit(URL, bug, None) is False


def test_check8_bug_side_native_package_is_exempt(monkeypatch):
    # #77: the .dsc Format verdict decides, revision or not (the unity case).
    _classify_bug_side(monkeypatch, native=True)
    bug = _bug([FakeAttachment("fix.debdiff", content=DEBDIFF)])
    assert checks.check_direct_source_edit(URL, bug, _plain_lp()) is False


def test_check8_bug_side_unknown_suite_skips(monkeypatch):
    # An UNRELEASED/typo/EOL suite says nothing about where the upload goes,
    # so nativeness can't be classified -- skip, don't guess.
    _classify_bug_side(monkeypatch, native=False, series_known=False)
    bug = _bug([FakeAttachment("fix.debdiff", content=DEBDIFF)])
    assert checks.check_direct_source_edit(URL, bug, _plain_lp()) is False


def test_check8_bug_side_nativeness_lookup_failure_is_inconclusive(monkeypatch):
    _classify_bug_side(monkeypatch, native=None)
    bug = _bug([FakeAttachment("fix.debdiff", content=DEBDIFF)])
    assert checks.check_direct_source_edit(URL, bug, _plain_lp()) is None


def test_check8_bug_side_new_upstream_version_is_exempt():
    bump = DEBDIFF.replace("1.2-3ubuntu2", "1.3-0ubuntu1")
    bug = _bug([FakeAttachment("fix.debdiff", content=bump)])
    assert checks.check_direct_source_edit(URL, bug, None) is False


def test_check8_bug_side_merge_bug_is_exempt():
    bug = _bug(
        [FakeAttachment("fix.debdiff", content=DEBDIFF)],
        title="Please merge testpkg 1.3-1 from Debian unstable",
    )
    assert checks.check_direct_source_edit(URL, bug, None) is False


def test_check8_bug_side_fetch_failure_is_inconclusive():
    bug = _bug([FakeAttachment("fix.debdiff", fail_fetch=True)])
    assert checks.check_direct_source_edit(URL, bug, None) is None


def test_check8_bug_side_no_attachments_is_clean():
    assert checks.check_direct_source_edit(URL, _bug([]), None) is False


# --- changelog bug-reference parity (#63) -----------------------------------
# DEBDIFF's new entry cites LP: #2000001 against package "testpkg".


class _LP:
    def __init__(self, bugs=None):
        self.lp = types.SimpleNamespace(bugs=bugs or {})


def test_bugref_self_reference_is_clean_without_a_lookup():
    # The host bug is #2000001 itself and targets testpkg: verified against
    # the object we already hold -- the empty lp.bugs map proves no load.
    bug = FakeBug(
        id=2000001,
        tasks=[FakeTask("testpkg (Ubuntu)", "New")],
        attachments=[FakeAttachment("fix.debdiff", type="Patch", content=DEBDIFF)],
    )
    assert checks.check_changelog_bug_reference(URL, bug, _LP()) is False


def test_bugref_mismatched_citation_fires():
    cited = FakeBug(tasks=[FakeTask("otherpkg (Ubuntu)", "New")])
    bug = FakeBug(
        id=999,
        attachments=[FakeAttachment("fix.debdiff", content=DEBDIFF)],
    )
    finding = checks.check_changelog_bug_reference(URL, bug, _LP({2000001: cited}))
    assert finding.tier == "incomplete"
    assert "attached debdiff's changelog" in finding.message
    assert "#2000001" in finding.message
    assert "`testpkg`" in finding.message


def test_bugref_citation_targeting_the_package_is_clean():
    cited = FakeBug(tasks=[FakeTask("testpkg (Ubuntu Noble)", "New")])
    bug = FakeBug(
        id=999,
        attachments=[FakeAttachment("fix.debdiff", content=DEBDIFF)],
    )
    assert checks.check_changelog_bug_reference(URL, bug, _LP({2000001: cited})) is False


def test_bugref_own_bug_on_another_package_name_asks_rather_than_blocks():
    """#149, bug #2009138: the debdiff cites the bug it's attached to, whose
    Ubuntu task is filed under another source name. The number is right,
    so no "double-check the bug number" bounce -- a verify note naming both
    packages instead."""
    bug = FakeBug(
        id=2000001,
        tasks=[
            FakeTask("oslo.messaging", "Fix Released"),
            FakeTask("cloud-archive/yoga", "New"),
            FakeTask("othername (Ubuntu)", "Fix Released"),
            FakeTask("othername (Ubuntu Jammy)", "New"),
        ],
        attachments=[FakeAttachment("fix.debdiff", type="Patch", content=DEBDIFF)],
    )

    finding = checks.check_changelog_bug_reference(URL, bug, _LP())

    assert (finding.tier, finding.kind) == ("question", "verify")
    assert finding.message == (
        "This bug's Ubuntu task is filed against `othername`, but the attached "
        "debdiff is for `testpkg`, so uploading it won't close the bug "
        "automatically. If the debdiff is for the right package, the task needs "
        "moving to `testpkg` (a sponsor can do this when uploading)."
    )
    assert "double-check" not in finding.message


def test_bugref_own_bug_without_an_ubuntu_task_says_so():
    bug = FakeBug(
        id=2000001,
        tasks=[FakeTask("some-upstream-project", "New")],
        attachments=[FakeAttachment("fix.debdiff", type="Patch", content=DEBDIFF)],
    )

    finding = checks.check_changelog_bug_reference(URL, bug, _LP())

    assert finding.message.startswith("This bug has no Ubuntu task, but the attached debdiff")


def test_bugref_another_mismatched_bug_still_blocks_alongside_the_own_bug():
    debdiff = DEBDIFF.replace("LP: #2000001", "LP: #2000001, LP: #2000002")
    assert debdiff != DEBDIFF
    other = FakeBug(tasks=[FakeTask("unrelated (Ubuntu)", "New")])
    bug = FakeBug(
        id=2000001,
        tasks=[FakeTask("othername (Ubuntu)", "New")],
        attachments=[FakeAttachment("fix.debdiff", type="Patch", content=debdiff)],
    )

    finding = checks.check_changelog_bug_reference(URL, bug, _LP({2000002: other}))

    # A different number can still be a typo: today's bounce, naming only it.
    assert finding.tier == "incomplete"
    assert "LP: #2000002" in finding.message
    assert "#2000001" not in finding.message


def test_bugref_plain_patch_has_no_entry_and_skips():
    bug = FakeBug(attachments=[FakeAttachment("fix.patch", content=PLAIN_PATCH)])
    assert checks.check_changelog_bug_reference(URL, bug, _LP()) is False


def test_bugref_no_attachments_is_clean():
    assert checks.check_changelog_bug_reference(URL, FakeBug(), _LP()) is False


def test_bugref_fetch_failure_is_inconclusive():
    bug = FakeBug(attachments=[FakeAttachment("fix.debdiff", fail_fetch=True)])
    assert checks.check_changelog_bug_reference(URL, bug, _LP()) is None


def test_bugref_lookup_failure_with_nothing_confirmed_is_inconclusive():
    # Cited bug #2000001 can't be loaded (not in the map) and the host bug
    # is a different number: nothing confirmed -> retry, not a clean False.
    bug = FakeBug(
        id=999,
        attachments=[FakeAttachment("fix.debdiff", content=DEBDIFF)],
    )
    assert checks.check_changelog_bug_reference(URL, bug, _LP()) is None


# --- plain code patch needs to become a debdiff (#64) ------------------------

FORMAT_PATCH = """\
From 1234abcd Mon Sep 17 00:00:00 2001
From: Riku <riku@example.com>
Date: Fri, 10 Jul 2026 10:00:00 +0200
Subject: [PATCH] Fix the resize crash

---
 src/framebuffer.cpp | 2 +-
 1 file changed, 1 insertion(+), 1 deletion(-)

diff --git a/src/framebuffer.cpp b/src/framebuffer.cpp
--- a/src/framebuffer.cpp
+++ b/src/framebuffer.cpp
@@ -1 +1 @@
-int old;
+int fixed;
"""


def test_plain_patch_bounces_asking_for_a_debdiff():
    bug = _bug([FakeAttachment("fix.patch", type="Patch", content=PLAIN_PATCH)])
    finding = checks.check_patch_not_debdiff(URL, bug, None)
    assert finding.tier == "incomplete"
    assert "plain code patch" in finding.message
    assert "source package update (debdiff)" in finding.message
    assert "`debian/patches`" in finding.message
    assert "`debian/changelog` entry with an incremented version" in finding.message
    assert "work-with-debian-patches" in finding.message


def test_git_format_patch_bounces_the_same_way():
    bug = _bug([FakeAttachment("0001-fix.patch", content=FORMAT_PATCH)])
    finding = checks.check_patch_not_debdiff(URL, bug, None)
    assert finding.tier == "incomplete"


def test_debdiff_shaped_attachment_is_not_this_checks_business():
    bug = _bug([FakeAttachment("fix.debdiff", content=DEBDIFF)])
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_merge_bug_is_exempt():
    bug = _bug(
        [FakeAttachment("fix.patch", content=PLAIN_PATCH)],
        title="Please merge testpkg 1.3-1 from Debian unstable",
    )
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_sync_request_is_exempt():
    bug = _bug(
        [FakeAttachment("fix.patch", content=PLAIN_PATCH)],
        title="Sync testpkg 1.3-1 (universe) from Debian unstable (main)",
    )
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_needs_packaging_bug_is_exempt():
    bug = FakeBug(
        tasks=[FakeTask("ubuntu", "New")],
        attachments=[FakeAttachment("fix.patch", content=PLAIN_PATCH)],
    )
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_active_linked_mp_means_the_review_lives_there():
    from fakes import FakeMP

    bug = _bug([FakeAttachment("fix.patch", content=PLAIN_PATCH)])
    bug.linked_merge_proposals = [FakeMP(queue_status="Needs review")]
    assert checks.check_patch_not_debdiff(URL, bug, None) is False


def test_inactive_linked_mp_does_not_shield_the_patch():
    from fakes import FakeMP

    bug = _bug([FakeAttachment("fix.patch", content=PLAIN_PATCH)])
    bug.linked_merge_proposals = [FakeMP(queue_status="Rejected")]
    assert checks.check_patch_not_debdiff(URL, bug, None).tier == "incomplete"


def test_patch_fetch_failure_is_inconclusive():
    bug = _bug([FakeAttachment("fix.patch", fail_fetch=True)])
    assert checks.check_patch_not_debdiff(URL, bug, None) is None


def test_no_usable_attachment_is_clean():
    assert checks.check_patch_not_debdiff(URL, _bug([]), None) is False


def test_mp_resource_is_skipped():
    mp = types.SimpleNamespace(
        resource_type_link="https://api.launchpad.net/devel/#branch_merge_proposal"
    )
    assert checks.check_patch_not_debdiff(URL, mp, None) is False


# --- stale-version for attached debdiffs (#65) -------------------------------
# DEBDIFF's stanza: testpkg (1.2-3ubuntu2) stonking. Series/archive state is
# monkeypatched; the verdict core is shared with the MP path (its edge cases
# live in test_mp_checks.py).

_SERIES = [("noble", "24.04"), ("stonking", "26.10")]


def _patch_stale(
    monkeypatch,
    versions=None,
    pub=object(),
    changelog=None,
    historical_pub=None,
    queued=False,
    series=None,
):
    monkeypatch.setattr(
        archive_lookup,
        "supported_series_ordered",
        lambda lp: _SERIES if series is None else series,
    )
    monkeypatch.setattr(
        archive_lookup,
        "ubuntu_versions",
        lambda lp, pkg, series_names=None: versions,
    )
    monkeypatch.setattr(
        archive_lookup,
        "published_source",
        lambda lp, pkg, series_name, version, status="Published": (
            pub if status == "Published" else historical_pub
        ),
    )
    monkeypatch.setattr(archive_lookup, "changelog_text", lambda p: changelog)
    monkeypatch.setattr(
        archive_lookup,
        "upload_in_queue",
        lambda lp, pkg, series_name, version: queued,
    )


def _debdiff_bug(content=DEBDIFF):
    return FakeBug(attachments=[FakeAttachment("fix.debdiff", content=content)])


def _own_stanza():
    return llm_reviewer._new_changelog_stanza(DEBDIFF)


def test_stale_debdiff_older_than_archive_bounces(monkeypatch):
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu5"})
    lp = FakeTriageClient(objects={})
    finding = checks.check_stale_version(URL, _debdiff_bug(), lp)
    assert finding.tier == "incomplete"
    assert "`1.2-3ubuntu2`" in finding.message
    assert "`1.2-3ubuntu5`" in finding.message
    assert "stonking" in finding.message


def test_debdiff_already_uploaded_closes_and_unsubscribes_immediately(monkeypatch):
    # Same version, same content, published seconds ago: unlike the MP path
    # there is NO grace defer (seb128, #65) -- comment + unsubscribe now.
    pub = types.SimpleNamespace(
        status="Published",
        date_published=datetime.datetime.now(datetime.timezone.utc),
    )
    _patch_stale(
        monkeypatch,
        versions={"stonking": "1.2-3ubuntu2"},
        pub=pub,
        changelog=_own_stanza(),
    )
    lp = FakeTriageClient(objects={})
    assert checks.check_stale_version(URL, _debdiff_bug(), lp) == "done"
    assert len(lp.comments) == 1
    assert "already uploaded to the archive as `testpkg 1.2-3ubuntu2`" in lp.comments[0]
    assert "nothing left to sponsor" in lp.comments[0]
    assert lp.unsubscribed == 1


def test_debdiff_same_version_different_content_bounces(monkeypatch):
    other = "testpkg (1.2-3ubuntu2) stonking; urgency=medium\n\n  * Unrelated.\n"
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu2"}, changelog=other)
    lp = FakeTriageClient(objects={})
    finding = checks.check_stale_version(URL, _debdiff_bug(), lp)
    assert finding.tier == "incomplete"
    assert "same version" in finding.message
    assert lp.comments == []


def test_debdiff_newer_than_archive_is_fine(monkeypatch):
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu1"})
    lp = FakeTriageClient(objects={})
    assert checks.check_stale_version(URL, _debdiff_bug(), lp) is False


def test_debdiff_unknown_suite_is_skipped(monkeypatch):
    unreleased = DEBDIFF.replace("(1.2-3ubuntu2) stonking;", "(1.2-3ubuntu2) UNRELEASED;")
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu5"})
    lp = FakeTriageClient(objects={})
    assert checks.check_stale_version(URL, _debdiff_bug(unreleased), lp) is False


def test_debdiff_pocket_suffix_is_stripped(monkeypatch):
    proposed = DEBDIFF.replace("(1.2-3ubuntu2) stonking;", "(1.2-3ubuntu2) stonking-proposed;")
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu5"})
    lp = FakeTriageClient(objects={})
    finding = checks.check_stale_version(URL, _debdiff_bug(proposed), lp)
    assert finding.tier == "incomplete"


def test_debdiff_series_lookup_failure_is_inconclusive(monkeypatch):
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu5"}, series=False)
    monkeypatch.setattr(archive_lookup, "supported_series_ordered", lambda lp: None)
    lp = FakeTriageClient(objects={})
    assert checks.check_stale_version(URL, _debdiff_bug(), lp) is None


def test_plain_patch_has_no_version_to_compare(monkeypatch):
    _patch_stale(monkeypatch, versions={"stonking": "1.2-3ubuntu5"})
    lp = FakeTriageClient(objects={})
    bug = FakeBug(attachments=[FakeAttachment("fix.patch", content=PLAIN_PATCH)])
    assert checks.check_stale_version(URL, bug, lp) is False


# --- external-link attachments (#150) ----------------------------------------
# Bug #2156932: a Gerrit review URL attached as a link and flagged as a
# patch. Launchpad sets `url` only for such links; its data 404s.

_GERRIT = "https://review.opendev.org/c/openstack/nova/+/987815"


def _link():
    # fail_fetch: opening it would fail, as the real one does -- so a
    # passing test also proves it was never fetched.
    return FakeAttachment(_GERRIT, type="Patch", url=_GERRIT, fail_fetch=True)


def test_link_attachment_is_unusable_not_a_failed_fetch():
    assert attachments.attachment_text(_link()) is False


def test_vulnerability_patches_attachment_is_unusable():
    """Not on production Launchpad yet (#150): shape from the qastaging API
    docs -- a list of {name, value (patch URL), comment} mappings."""
    uct = FakeAttachment(
        "CVE-2026-0001 patches",
        type="Patch",
        vulnerability_patches=[{"name": "upstream", "value": _GERRIT}],
        fail_fetch=True,
    )
    assert attachments.attachment_text(uct) is False


def test_uploaded_file_with_the_new_attributes_unset_is_read():
    debdiff = FakeAttachment("fix.debdiff", content=DEBDIFF, url=None, vulnerability_patches=None)
    assert attachments.attachment_text(debdiff) == DEBDIFF


def test_link_attachment_alone_leaves_no_review_target():
    assert attachments.review_target(_bug([_link()])) is False


def test_review_target_skips_a_newer_link_for_the_real_debdiff():
    debdiff = FakeAttachment("fix.debdiff", type="Patch", content=DEBDIFF)

    attachment, _text = attachments.review_target(_bug([debdiff, _link()]))

    assert attachment is debdiff


def test_link_attachment_still_counts_as_something_to_sponsor():
    """Deliberately unchanged: a link flagged as a patch is still a
    contribution for a human to look at, so no 'nothing to sponsor' close."""
    bug = FakeBug(
        tasks=[FakeTask("nova (Ubuntu)", "New")],
        attachments=[_link()],
    )
    assert checks.check_nothing_to_sponsor(URL, bug, _LP()) is False


# --- #199 (live, orca bug #2190891) ---------------------------------------------

_ORCA_DEBDIFF = """\
diff -Nru orca-51.0/debian/changelog orca-51.0/debian/changelog
--- orca-51.0/debian/changelog\t2026-11-01 10:00:00.000000000 +0000
+++ orca-51.0/debian/changelog\t2026-11-20 10:00:00.000000000 +0000
@@ -1,3 +1,9 @@
+orca (51.0-1ubuntu1.1) stonking; urgency=medium
+
+  * Ignore a closed AT-SPI connection (LP: #2190891)
+
+ -- A B <a@b.com>  Fri, 20 Nov 2026 10:00:00 +0000
+
 orca (51.0-1ubuntu1) stonking; urgency=medium
"""
_ORCA_PATCH = """\
Description: Ignore a closed AT-SPI connection when deregistering
--- a/src/orca/clipboard.py
+++ b/src/orca/clipboard.py
@@ -1 +1 @@
-a
+b
"""


def _orca(patch_last=False):
    debdiffs = [
        FakeAttachment("resolute 50.3-0ubuntu0.2 debdiff", content=_ORCA_DEBDIFF),
        FakeAttachment("stonking 51.0-1ubuntu1.1 debdiff (corrected)", content=_ORCA_DEBDIFF),
    ]
    patch = FakeAttachment("DEP-3 patch (50.3)", type="Patch", content=_ORCA_PATCH)
    logs = FakeAttachment("verification logs and repro scripts", content="not a diff")
    atts = debdiffs + [logs, patch] if patch_last else [debdiffs[0], patch, logs, debdiffs[1]]
    return _bug(atts)


def test_a_title_saying_debdiff_is_a_contribution():
    titles = [a.title for a in attachments.patch_attachments(_orca())]
    assert "resolute 50.3-0ubuntu0.2 debdiff" in titles
    assert "verification logs and repro scripts" not in titles


def test_the_debdiff_is_reviewed_rather_than_the_plain_patch():
    attachment, _text = attachments.review_target(_orca())
    assert attachment.title == "stonking 51.0-1ubuntu1.1 debdiff (corrected)"


def test_a_plain_patch_next_to_a_debdiff_is_not_flagged():
    # Even when it's the newest contribution (#199, seb128's rule).
    bug = _orca(patch_last=True)
    client = FakeTriageClient(objects={})
    assert checks.check_patch_not_debdiff("u", bug, client) is False


def test_a_plain_patch_alone_is_still_flagged():
    bug = _bug([FakeAttachment("DEP-3 patch (50.3)", type="Patch", content=_ORCA_PATCH)])
    finding = checks.check_patch_not_debdiff("u", bug, FakeTriageClient(objects={}))
    assert finding.tier == "incomplete"
