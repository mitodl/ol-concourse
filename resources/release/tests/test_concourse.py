"""Tests for resources/release/concourse.py."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import concourse
import pytest

from concourse import (
    ABANDON_REQUEST_TAG_PREFIX,
    ABANDONED_TAG_PREFIX,
    ReleaseResource,
    ReleaseVersion,
    _PRODUCTION_SCAN_LIMIT,
    SEMVER_PATTERN,
    _authed_uri,
    _build_changelog_entry,
    _build_checklist,
    _clone,
    _commit_info_range,
    _compute_next_version,
    _first_parent_commits,
    _get_in_flight_release_version,
    _is_release_machinery,
    _lists_ref,
    _get_semver_tags,
    _order_by_ancestry,
    _parse_commit_log,
    _parse_semver_tuple,
    _parse_version_tuple,
    _PUSH_ATTEMPTS,
    _run,
    _run_push,
    _update_cumulative_changelog,
    CHANGELOG_HEADER,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def make_resource(**kwargs: Any) -> ReleaseResource:
    defaults: dict[str, Any] = {
        "uri": "https://github.com/mitodl/my-app.git",
        "branch": "main",
        "access_token": None,
        "repository": None,
    }
    defaults.update(kwargs)
    return ReleaseResource(**defaults)


def make_version(**kwargs) -> ReleaseVersion:
    defaults = {
        "version": "2026.4.14.1",
        "head_sha": "abc1234" * 5,
        "since": "2026.4.10.1",
        "commit_count": "3",
        "authors": "alice@example.com,bob@example.com",
    }
    defaults.update(kwargs)
    return ReleaseVersion(**defaults)


def make_commits(n: int = 2) -> list[dict[str, Any]]:
    return [
        {
            "sha": f"{'a' * 7}{i}" * 5,
            "author": f"dev{i}@example.com",
            "message": f"Fix thing {i}",
            "pr_number": 100 + i,
            "pr_title": f"PR: Fix thing {i}",
        }
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# _parse_version_tuple
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, expected",
    [
        ("2026.4.14.1", (2026, 4, 14, 1)),
        ("2026.4.14.10", (2026, 4, 14, 10)),
        ("2026.1.5.1", (2026, 1, 5, 1)),
        ("not-a-version", (0, 0, 0, 0)),
        ("", (0, 0, 0, 0)),
    ],
)
def test_parse_version_tuple(tag, expected):
    assert _parse_version_tuple(tag) == expected


# ---------------------------------------------------------------------------
# _compute_next_version
# ---------------------------------------------------------------------------


def test_compute_next_version_no_tags():
    d = datetime.now(tz=UTC).date()
    today = f"{d.year}.{d.month}.{d.day}"
    assert _compute_next_version([]) == f"{today}.1"


def _fake_datetime(fixed: datetime):
    """Return a minimal datetime stand-in whose .now() returns *fixed*."""
    return type("DT", (), {"now": staticmethod(lambda tz=None: fixed)})()


def test_compute_next_version_increments_n(monkeypatch):
    monkeypatch.setattr(
        "concourse.datetime", _fake_datetime(datetime(2026, 4, 14, tzinfo=UTC))
    )
    tags = ["2026.4.14.1", "2026.4.14.2"]
    assert _compute_next_version(tags) == "2026.4.14.3"


def test_compute_next_version_new_day_resets_to_one(monkeypatch):
    monkeypatch.setattr(
        "concourse.datetime", _fake_datetime(datetime(2026, 4, 15, tzinfo=UTC))
    )
    tags = ["2026.4.14.1", "2026.4.14.2"]
    assert _compute_next_version(tags) == "2026.4.15.1"


def test_compute_next_version_ignores_other_date_tags(monkeypatch):
    monkeypatch.setattr(
        "concourse.datetime", _fake_datetime(datetime(2026, 4, 14, tzinfo=UTC))
    )
    tags = ["2026.4.13.5", "2026.4.14.3"]
    assert _compute_next_version(tags) == "2026.4.14.4"


def test_compute_next_version_handles_mixed_zero_padded_tags(monkeypatch):
    monkeypatch.setattr(
        "concourse.datetime", _fake_datetime(datetime(2026, 4, 14, tzinfo=UTC))
    )
    tags = ["2026.04.14.1", "2026.4.14.2", "2026.04.14.3", "2026.4.13.9"]
    assert _compute_next_version(tags) == "2026.4.14.4"


# ---------------------------------------------------------------------------
# _parse_semver_tuple / SEMVER_PATTERN
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, expected",
    [
        ("1.2.3", (1, 2, 3)),
        ("v1.2.3", (1, 2, 3)),
        ("v10.20.300", (10, 20, 300)),
        ("0.0.1", (0, 0, 1)),
        ("not-semver", (0, 0, 0)),
        ("2026.4.14.1", (0, 0, 0)),  # date-format tag must not match
        ("", (0, 0, 0)),
    ],
)
def test_parse_semver_tuple(tag, expected):
    assert _parse_semver_tuple(tag) == expected


@pytest.mark.parametrize(
    "tag, should_match",
    [
        ("1.2.3", True),
        ("v1.2.3", True),
        ("v0.0.1", True),
        ("v10.20.300", True),
        ("2026.4.14.1", False),  # date-format must not collide
        ("v1.2.3.4", False),  # four components — not semver
        ("v1.2", False),  # only two components
        ("1.2.3-rc1", False),  # pre-release suffix
    ],
)
def test_semver_pattern(tag, should_match):
    assert bool(SEMVER_PATTERN.match(tag)) == should_match


@patch("concourse._run")
def test_get_semver_tags_sorted(mock_run, tmp_path):
    mock_run.return_value = "v2.0.0\nv1.9.0\nv1.10.0\n1.0.0\n2026.4.14.1\nbad-tag"
    result = _get_semver_tags(tmp_path, env={})
    # date-format and bad-tag excluded;
    # remainder sorted by (major, minor, patch)
    assert result == ["1.0.0", "v1.9.0", "v1.10.0", "v2.0.0"]
    assert "2026.4.14.1" not in result


# ---------------------------------------------------------------------------
# _parse_commit_log
# ---------------------------------------------------------------------------


def test_parse_commit_log_extracts_all_fields():
    output = "abc1234def5|dev@example.com|Dev Person|Fix bug"
    commits = _parse_commit_log(output)

    assert commits == [
        {
            "sha": "abc1234def5",
            "author": "dev@example.com",
            "author_name": "Dev Person",
            "message": "Fix bug",
            "pr_number": None,
            "pr_title": None,
        }
    ]


def test_parse_commit_log_message_with_pipe_stays_intact():
    """maxsplit=3 keeps a literal '|' in the commit subject from splitting it."""
    output = "abc1234def5|dev@example.com|Dev Person|fix: a | b thing"
    commits = _parse_commit_log(output)

    assert commits[0]["message"] == "fix: a | b thing"


def test_parse_commit_log_falls_back_to_email_when_name_empty():
    """An empty %an (e.g. a bot with no configured name) falls back to email."""
    output = "abc1234def5|bot@example.com||Automated bump"
    commits = _parse_commit_log(output)

    assert commits[0]["author_name"] == "bot@example.com"


def test_parse_commit_log_skips_malformed_lines():
    output = "\n".join(["not-enough-pipes", "abc1234def5|a@x.com|A|msg"])
    commits = _parse_commit_log(output)

    assert len(commits) == 1
    assert commits[0]["sha"] == "abc1234def5"


# ---------------------------------------------------------------------------
# _build_checklist
# ---------------------------------------------------------------------------


def test_build_checklist_with_prs():
    commits = [
        {
            "sha": "abc1234def5",
            "author": "dev@example.com",
            "author_name": "Dev Person",
            "message": "Fix bug",
            "pr_number": 42,
            "pr_title": "Fix the bug",
        }
    ]
    result = _build_checklist("2026.4.14.1", commits)
    assert "## Release 2026.4.14.1" in result
    assert "### Dev Person" in result
    assert "- [ ] **Fix the bug** (#42) by dev@example.com" in result
    assert "Closing this issue will trigger the production deployment" in result


def test_build_checklist_without_prs():
    commits = [
        {
            "sha": "abc1234def5",
            "author": "dev@example.com",
            "author_name": "Dev Person",
            "message": "Fix bug",
            "pr_number": None,
            "pr_title": None,
        }
    ]
    result = _build_checklist("2026.4.14.1", commits)
    assert "- [ ] `abc1234` Fix bug by dev@example.com" in result


def test_build_checklist_empty_commits():
    result = _build_checklist("2026.4.14.1", [])
    assert "## Release 2026.4.14.1" in result
    assert "Closing this issue will trigger the production deployment" in result


def test_build_checklist_groups_by_author_name():
    """Commits are grouped under a heading per author, in first-appearance order."""
    commits = [
        {
            "sha": "aaa1111aaaa",
            "author": "alice@example.com",
            "author_name": "Alice Author",
            "message": "First alice commit",
            "pr_number": None,
            "pr_title": None,
        },
        {
            "sha": "bbb2222bbbb",
            "author": "bob@example.com",
            "author_name": "Bob Builder",
            "message": "Bob's commit",
            "pr_number": None,
            "pr_title": None,
        },
        {
            "sha": "ccc3333cccc",
            "author": "alice@example.com",
            "author_name": "Alice Author",
            "message": "Second alice commit",
            "pr_number": None,
            "pr_title": None,
        },
    ]
    result = _build_checklist("2026.4.14.1", commits)
    lines = result.splitlines()

    alice_idx = lines.index("### Alice Author")
    bob_idx = lines.index("### Bob Builder")
    assert alice_idx < bob_idx, "First-appearance author (Alice) heads the list"

    # Both of Alice's commits are grouped together under her single heading,
    # not split across two "### Alice Author" sections.
    assert lines.count("### Alice Author") == 1
    assert "- [ ] `aaa1111` First alice commit by alice@example.com" in result
    assert "- [ ] `ccc3333` Second alice commit by alice@example.com" in result
    assert "- [ ] `bbb2222` Bob's commit by bob@example.com" in result


def test_build_checklist_lists_a_renovate_fix_under_its_owners():
    """A fix with owners goes under its primary, naming both (hq#14415)."""
    commits = [
        {
            "sha": "abc1234def5",
            "author": "29139614+renovate[bot]@users.noreply.github.com",
            "author_name": "renovate[bot]",
            "message": "Update dependency django [SECURITY]",
            "pr_number": 4301,
            "pr_title": "Update dependency django to v5.2.9 [SECURITY]",
            "owners": [
                {"email": "alice@example.com", "name": "Alice Author"},
                {"email": "bob@example.com", "name": "Bob Builder"},
            ],
        }
    ]
    result = _build_checklist("2026.4.14.1", commits)
    assert "### Alice Author" in result
    assert "renovate[bot]" not in result
    assert (
        "- [ ] **Update dependency django to v5.2.9 [SECURITY]** (#4301)"
        " by alice@example.com,bob@example.com"
    ) in result


def _user(login: str) -> MagicMock:
    user = MagicMock()
    user.login = login
    return user


def _assigned(login: str) -> MagicMock:
    event = MagicMock()
    event.event = "assigned"
    event.assignee = _user(login)
    return event


def _fix_pr(title: str, author: str, assignees: list[str], events: list) -> MagicMock:
    pr = MagicMock()
    pr.title = title
    pr.user = _user(author)
    pr.assignees = [_user(a) for a in assignees]
    nodes = [{"assignee": {"login": e.assignee.login}} for e in events]
    pr.requester.graphql_query.return_value = (
        {},
        {"data": {"node": {"timelineItems": {"nodes": nodes}}}},
    )
    return pr


def _repo_with_commit_emails(emails: dict[str, tuple[str, str]]) -> MagicMock:
    def get_commits(author):
        page = []
        if author in emails:
            commit = MagicMock()
            commit.commit.author.email, commit.commit.author.name = emails[author]
            page.append(commit)
        commits = MagicMock()
        commits.get_page.return_value = page
        return commits

    repo = MagicMock()
    repo.get_commits.side_effect = get_commits
    return repo


def test_fix_owners_orders_by_assignment_and_names_by_commit_email():
    # GitHub lists bob first; bob was assigned second, so alice is primary.
    pr = _fix_pr(
        "chore(deps): update dependency django [security]",
        "renovate[bot]",
        ["bob", "alice"],
        [_assigned("alice"), _assigned("bob")],
    )
    repo = _repo_with_commit_emails(
        {"alice": ("alice@example.com", "Alice"), "bob": ("bob@example.com", "Bob")}
    )
    assert concourse._fix_owners(repo, pr, {}) == [
        {"email": "alice@example.com", "name": "Alice"},
        {"email": "bob@example.com", "name": "Bob"},
    ]


def test_fix_owners_falls_back_to_login_without_commits():
    pr = _fix_pr("Lock file maintenance", "renovate[bot]", ["carol"], [])
    repo = _repo_with_commit_emails({})
    assert concourse._fix_owners(repo, pr, {}) == [{"email": "carol", "name": "carol"}]


@pytest.mark.parametrize(
    ("title", "author", "assignees"),
    [
        ("Update dependency react to v19.1.0", "renovate[bot]", ["alice"]),
        ("Update dependency django [SECURITY]", "alice", ["alice"]),
        ("Update dependency django [SECURITY]", "renovate[bot]", []),
    ],
)
def test_fix_owners_skips_other_prs(title, author, assignees):
    """Routine updates, people's PRs and unassigned fixes keep their author."""
    pr = _fix_pr(title, author, assignees, [_assigned(a) for a in assignees])
    assert concourse._fix_owners(_repo_with_commit_emails({}), pr, {}) == []


def test_build_checklist_falls_back_to_email_without_author_name():
    """A commit dict with no author_name groups under its raw email instead."""
    commits = [
        {
            "sha": "abc1234def5",
            "author": "bot@example.com",
            "message": "Automated bump",
            "pr_number": None,
            "pr_title": None,
        }
    ]
    result = _build_checklist("2026.4.14.1", commits)
    assert "### bot@example.com" in result


# ---------------------------------------------------------------------------
# _build_changelog_entry
# ---------------------------------------------------------------------------


def test_build_changelog_entry_format():
    commits: list[dict[str, Any]] = [
        {
            "sha": "abc1234def5",
            "author": "dev@example.com",
            "message": "Fix bug",
            "pr_number": 42,
            "pr_title": "Fix the bug",
        },
        {
            "sha": "def5678abc9",
            "author": "other@example.com",
            "message": "No PR commit",
            "pr_number": None,
            "pr_title": None,
        },
    ]
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    result = _build_changelog_entry("2026.4.14.1", commits)
    assert f"## [2026.4.14.1] - {today}" in result
    assert "### Changes" in result
    assert "- **Fix the bug** (#42) by dev@example.com" in result
    assert "- `def5678` No PR commit by other@example.com" in result


# ---------------------------------------------------------------------------
# _update_cumulative_changelog
# ---------------------------------------------------------------------------


def test_update_cumulative_changelog_creates_new_file(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    entry = "## [2026.4.14.1] - 2026-04-14\n\n### Changes\n\n- Fix thing\n"
    _update_cumulative_changelog(changelog, entry)
    content = changelog.read_text()
    assert CHANGELOG_HEADER in content
    assert entry in content


def test_update_cumulative_changelog_prepends_to_existing(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    old_entry = "## [2026.4.10.1] - 2026-04-10\n\n### Changes\n\n- Old fix\n"
    changelog.write_text(CHANGELOG_HEADER + "\n" + old_entry)

    new_entry = "## [2026.4.14.1] - 2026-04-14\n\n### Changes\n\n- New fix\n"
    _update_cumulative_changelog(changelog, new_entry)

    content = changelog.read_text()
    new_pos = content.index("2026.4.14.1")
    old_pos = content.index("2026.4.10.1")
    assert new_pos < old_pos, "New entry should appear before old entry"


OLD_ENTRY = "## [2026.4.10.1] - 2026-04-10\n\n### Changes\n\n- Old fix\n"
NEW_ENTRY = "## [2026.4.14.1] - 2026-04-14\n\n### Changes\n\n- New fix\n"


def test_update_cumulative_changelog_keeps_one_blank_line_between_blocks(tmp_path):
    """One blank line after the preamble and between entries, not two.

    Every learn-ai release left two blank lines before its new heading, which
    the next pull request then had to remove (mitodl/learn-ai#151).
    """
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG_HEADER + "\n" + OLD_ENTRY)

    _update_cumulative_changelog(changelog, NEW_ENTRY)

    assert changelog.read_text() == (
        CHANGELOG_HEADER + "\n" + NEW_ENTRY + "\n" + OLD_ENTRY
    )


def test_update_cumulative_changelog_stays_clean_over_releases(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    entries = [
        f"## [2026.4.{day}.1] - 2026-04-{day}\n\n### Changes\n\n- Fix {day}\n"
        for day in (10, 11, 12)
    ]
    for entry in entries:
        _update_cumulative_changelog(changelog, entry)

    assert changelog.read_text() == CHANGELOG_HEADER + "\n" + "\n".join(
        reversed(entries)
    )
    assert "\n\n\n" not in changelog.read_text()


def test_update_cumulative_changelog_headerless_file(tmp_path):
    """A file that starts with a version entry gets the new one above it."""
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(OLD_ENTRY)

    _update_cumulative_changelog(changelog, NEW_ENTRY)

    assert changelog.read_text() == NEW_ENTRY + "\n" + OLD_ENTRY


@pytest.mark.parametrize(
    "gap",
    ["\n", "\n\n\n", "\n \n", "\n\t\n\n"],
    ids=["one", "several", "space-only", "tab-only"],
)
def test_update_cumulative_changelog_normalizes_the_gap_after_the_preamble(
    tmp_path, gap
):
    """Blank or whitespace-only lines before the first entry become one."""
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG_HEADER + gap + OLD_ENTRY)

    _update_cumulative_changelog(changelog, NEW_ENTRY)

    assert changelog.read_text() == (
        CHANGELOG_HEADER + "\n" + NEW_ENTRY + "\n" + OLD_ENTRY
    )


def test_update_cumulative_changelog_headerless_file_with_leading_blanks(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("\n\n" + OLD_ENTRY)

    _update_cumulative_changelog(changelog, NEW_ENTRY)

    assert changelog.read_text() == NEW_ENTRY + "\n" + OLD_ENTRY


def test_update_cumulative_changelog_header_only_file(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG_HEADER)
    entry = "## [2026.4.14.1] - 2026-04-14\n\n### Changes\n\n- Fix\n"
    _update_cumulative_changelog(changelog, entry)
    content = changelog.read_text()
    assert CHANGELOG_HEADER in content
    assert entry in content


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_download_version_writes_empty_since_when_no_prior_tag(
    mock_tmpdir, mock_run, tmp_path
):
    """Since file is written even when version.since is empty."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "abc" * 13 + "a"
    outputs = ["", "", f"{head_sha}|dev@example.com|Dev Person|Initial commit"]
    idx = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal idx
        out = outputs[idx % len(outputs)]
        idx += 1
        return out

    mock_run.side_effect = run_side_effect
    dest = tmp_path / "output"
    resource = make_resource()
    version = make_version(since="", head_sha=head_sha)
    resource.download_version(version, dest, MagicMock())
    assert (dest / "since").exists()
    assert (dest / "since").read_text() == ""


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_semver_fallback_used_when_no_date_tags(
    mock_tmpdir, mock_run, tmp_path, monkeypatch
):
    """With semver_tag_fallback=True and only semver tags, since = latest semver tag."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "newwork1" * 5

    outputs = [
        "",  # git clone
        "",  # git fetch --tags
        "v1.2.3\nv1.3.0\nbad-tag",  # git tag --list (no date-format tags)
        head_sha,  # git rev-parse origin/main
        "",  # git branch -r (no in-flight)
        "",  # git tag --list abandoned/* (none abandoned)
        "",  # for-each-ref refs/tags/hotfix/ (no pending hotfix)
        # semver fallback branch: git tag --list again for _get_semver_tags
        "v1.2.3\nv1.3.0\nbad-tag",
        # _commit_info_range for v1.3.0..head_sha: the first-parent line
        # _already_picked bounds its search with (empty, so no search), then
        # the log itself
        "",
        "a1|dev@example.com|work\na2|alice@example.com|work",
    ]
    idx = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal idx
        out = outputs[idx]
        idx += 1
        return out

    mock_run.side_effect = run_side_effect
    resource = make_resource(semver_tag_fallback=True)

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    assert versions[0].since == "v1.3.0"
    assert versions[0].commit_count == "2"


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_semver_fallback_ignored_when_date_tags_exist(
    mock_tmpdir, mock_run, tmp_path, monkeypatch
):
    """Date-format tags take priority over semver tags even when fallback is on."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "newwork1" * 5
    tag_sha = "oldtag11" * 5

    outputs = [
        "",
        "",
        "v1.3.0\n2026.4.14.1",  # both semver and date-format present
        head_sha,
        "",  # git branch -r (no in-flight)
        "",  # git tag --list abandoned/* (none abandoned)
        "",  # for-each-ref refs/tags/hotfix/ (no pending hotfix)
        "",  # _already_picked: rev-list --first-parent (empty, no search)
        "a1|dev@example.com|new work",  # git log 2026.4.14.1..HEAD
        tag_sha,  # _cut: rev-list -n1 2026.4.14.1
        "v1.3.0\n2026.4.14.1",  # _cut: semver baseline of the first cut
    ]
    idx = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal idx
        out = outputs[idx]
        idx += 1
        return out

    mock_run.side_effect = run_side_effect
    resource = make_resource(semver_tag_fallback=True)

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert versions[-1].since == "2026.4.14.1"
    # The re-emitted cut of 2026.4.14.1 was itself the first date-format
    # release, so its baseline is the semver tag.
    assert versions[0].version == "2026.4.14.1"
    assert versions[0].since == "v1.3.0"


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_semver_fallback_disabled(mock_tmpdir, mock_run, tmp_path):
    """With semver_tag_fallback=False, semver tags are ignored and since is empty."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "newwork1" * 5

    outputs = [
        "",
        "",
        "v1.2.3\nv1.3.0",  # only semver tags
        head_sha,
        "",  # git branch -r (no in-flight)
        "",  # git tag --list abandoned/* (none abandoned)
        "",  # for-each-ref refs/tags/hotfix/ (no pending hotfix)
        "dev@example.com\nalice@example.com",  # _commit_info_all
    ]
    idx = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal idx
        out = outputs[idx]
        idx += 1
        return out

    mock_run.side_effect = run_side_effect
    resource = make_resource(semver_tag_fallback=False)

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert versions[0].since == ""


# ---------------------------------------------------------------------------
# semver_tag_fallback — _create_release (out / action=create)
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_create_release_semver_fallback_uses_latest_semver_as_since(mock_run, tmp_path):
    """_create_release uses latest semver tag as since_ref when no date-format tags."""
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "prebump1" * 5
    log_calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        if "log" in cmd:
            log_calls.append(list(cmd))
            return ""
        if "tag" in cmd and "--list" in cmd:
            return "v2.0.0\nv2.1.0"  # only semver tags
        if "rev-parse" in cmd:
            return pre_bump_sha
        if "status" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource(semver_tag_fallback=True)
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    # The git log call for changelog generation should use v2.1.0 as since_ref
    assert log_calls, "Expected at least one git log call"
    log_cmd_str = " ".join(log_calls[0])
    assert "v2.1.0" in log_cmd_str, (
        f"Expected v2.1.0 as since_ref in log call, got: {log_cmd_str}"
    )


@patch("concourse._run")
def test_create_release_semver_fallback_disabled_no_since(mock_run, tmp_path):
    """With semver_tag_fallback=False, since_ref is empty regardless of semver tags."""
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "prebump1" * 5
    log_calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        if "log" in cmd:
            log_calls.append(list(cmd))
            return ""
        if "tag" in cmd and "--list" in cmd:
            return "v2.0.0\nv2.1.0"
        if "rev-parse" in cmd:
            return pre_bump_sha
        if "status" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource(semver_tag_fallback=False)
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert log_calls, "Expected at least one git log call"
    log_cmd_str = " ".join(log_calls[0])
    # No since..until range — just the SHA
    assert "v2.1.0" not in log_cmd_str, (
        "semver tag must not appear in log call when fallback is disabled"
    )


def _check_git_stub(
    *,
    tags: list[str],
    head_sha: str,
    in_flight: list[str] | None = None,
    logs: dict[str, str] | None = None,
):
    """Return a ``_run`` replacement that dispatches on the git command.

    Dispatching on the command rather than on call position keeps these tests
    from breaking every time ``check`` gains or drops a git invocation, which
    is what made the previous positional-output fixtures unmaintainable.

    *logs* maps a ``git log`` rev-range (``"a..b"`` or a bare ref) to that
    call's output in ``%H|%ae|%s`` format; ranges not listed produce no commits.
    """
    logs = logs or {}

    def run(cmd, **_kwargs):
        if cmd[1] == "tag" and cmd[2] == "--list":
            return "\n".join(tags)
        if cmd[1] == "rev-parse":
            return head_sha
        if cmd[1] == "ls-remote":
            return "\n".join(
                f"{'ab' * 20}\trefs/heads/releases/{v}" for v in (in_flight or [])
            )
        if cmd[1] == "log":
            return logs.get(cmd[-1], "")
        return ""

    return run


def _log(*commits: tuple[str, str]) -> str:
    """Render ``(email, subject)`` pairs as ``git log --format=%H|%ae|%s`` output."""
    return "\n".join(
        f"{index:040x}|{email}|{subject}"
        for index, (email, subject) in enumerate(commits, 1)
    )


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_no_tags(mock_tmpdir, mock_run, tmp_path):
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "deadbeef" * 5

    call_index = 0
    # 0: clone, 1: fetch --tags, 2: tag --list (empty), 3: rev-parse,
    # 4: branch -r (no in-flight), 5: tag --list abandoned/* (none),
    # 6: for-each-ref (no pending hotfix), 7: commit_info_all
    outputs = ["", "", "", head_sha, "", "", "", "dev@example.com"]

    def run_side_effect(cmd, **kwargs):
        nonlocal call_index
        out = outputs[call_index]
        call_index += 1
        return out

    mock_run.side_effect = run_side_effect
    resource = make_resource()

    with patch("concourse.datetime") as mock_dt:
        fixed_date = datetime(2026, 4, 14, tzinfo=UTC).date()
        mock_dt.now.return_value.date.return_value = fixed_date
        versions = resource.fetch_new_versions(None)
    assert versions[0].head_sha == head_sha
    assert versions[0].since == ""


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_head_equals_tag(mock_tmpdir, mock_run, tmp_path):
    """When HEAD is already tagged, return the existing version unchanged."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "tagged1234" * 4

    mock_run.side_effect = _check_git_stub(
        tags=["2026.4.10.1", "2026.4.14.1"],
        head_sha=head_sha,
        logs={
            # Nothing between the latest tag and HEAD -- HEAD *is* the tag.
            f"2026.4.14.1..{head_sha}": "",
            # Summarised against the release before it.
            f"2026.4.10.1..{head_sha}": _log(("dev@example.com", "a fix")),
        },
    )
    resource = make_resource()
    versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    assert versions[0].version == "2026.4.14.1"
    assert versions[0].head_sha == head_sha
    assert versions[0].since == "2026.4.10.1"
    assert versions[0].commit_count == "1"
    assert versions[0].in_flight == ""


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_new_commits(mock_tmpdir, mock_run, tmp_path, monkeypatch):
    """When HEAD is ahead of the latest tag, return the next version."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "newcommit1" * 4

    mock_run.side_effect = _check_git_stub(
        tags=["2026.4.14.1"],
        head_sha=head_sha,
        logs={
            f"2026.4.14.1..{head_sha}": _log(
                ("dev@example.com", "feat: a thing"),
                ("alice@example.com", "fix: another thing"),
            )
        },
    )
    resource = make_resource()

    with patch("concourse.datetime") as mock_dt:
        fixed_date = datetime(2026, 4, 14, tzinfo=UTC).date()
        mock_dt.now.return_value.date.return_value = fixed_date
        versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    assert versions[0].version == "2026.4.14.2"
    assert versions[0].since == "2026.4.14.1"
    assert versions[0].head_sha == head_sha
    assert versions[0].commit_count == "2"


# ---------------------------------------------------------------------------
# download_version (in)
# ---------------------------------------------------------------------------


@patch.object(
    ReleaseResource, "_production_status", return_value=("2026.4.10.1", "known")
)
@patch("concourse._enrich_with_github")
@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_download_version_writes_all_outputs(
    mock_tmpdir, mock_run, mock_enrich, _mock_production, tmp_path
):
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "abc" * 13 + "a"

    git_log_output = "\n".join(
        [
            f"{head_sha}|dev@example.com|Dev Person|Fix bug",
            f"{'b' * 40}|alice@example.com|Alice Author|Add feature",
        ]
    )
    # clone, fetch, the first-parent line _already_picked reads (empty, so it
    # searches nothing), then the log.
    outputs = ["", "", "", git_log_output]
    call_index = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal call_index
        out = outputs[call_index % len(outputs)]
        call_index += 1
        return out

    mock_run.side_effect = run_side_effect
    mock_enrich.side_effect = lambda commits, *a, **kw: commits

    dest = tmp_path / "output"
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    version = make_version(head_sha=head_sha)
    resource.download_version(version, dest, MagicMock())

    assert (dest / "version").read_text() == version.version
    assert (dest / "since").read_text() == version.since
    commits = json.loads((dest / "commits.json").read_text())
    assert len(commits) == 2
    assert (dest / "checklist.md").exists()
    assert (dest / "changelog_entry.md").exists()
    assert (dest / "production_version").read_text() == "2026.4.10.1"
    assert (dest / "production_state").read_text() == "known"


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_download_version_no_since_uses_head_sha(mock_tmpdir, mock_run, tmp_path):
    """When version.since is empty, the full commit history up to head_sha is used."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "abc" * 13 + "a"
    outputs = [
        "",
        "",
        head_sha,
        f"{head_sha}|dev@example.com|Dev Person|Initial commit",
    ]
    call_index = 0

    def run_side_effect(cmd, **kwargs):
        nonlocal call_index
        out = outputs[call_index % len(outputs)]
        call_index += 1
        return out

    mock_run.side_effect = run_side_effect

    dest = tmp_path / "output"
    resource = make_resource()
    version = make_version(since="", head_sha=head_sha)
    resource.download_version(version, dest, MagicMock())

    # The git log call should use head_sha directly (no since..head_sha range)
    log_calls = [c for c in mock_run.call_args_list if "log" in c.args[0]]
    assert log_calls, "Expected a git log call"
    log_cmd = log_calls[0].args[0]
    # range spec should be just the SHA, not "..SHA"
    assert head_sha in log_cmd
    assert ".." not in "".join(
        c for c in log_cmd if c not in ["--format=%H|%ae|%an|%s"]
    )


# ---------------------------------------------------------------------------
# publish_new_version (out)
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_publish_new_version_invalid_action(mock_run, tmp_path):
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text("2026.4.14.1")

    resource = make_resource()
    with pytest.raises(ValueError, match="Invalid action"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="deploy",  # type: ignore[arg-type]
            repo_dir="app-source",
            version_file="release/version",
        )


@patch("concourse._run")
def test_publish_new_version_create(mock_run, tmp_path):
    """Create action: sets up branch, commits, pushes, tags."""
    version_str = "2026.4.14.1"

    # Set up workspace
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)

    app_dir = tmp_path / "app-source"
    app_dir.mkdir()

    pre_bump_sha = "pre1234" * 5 + "p"
    outputs = iter(
        [
            "",  # git config user.name
            "",  # git config user.email
            "",  # git ls-remote abandoned/2026.4.14.1 (never abandoned)
            "",  # git fetch origin main --tags
            "",  # git ls-remote (no in-flight release to supersede)
            "",  # git status --porcelain (check dirty before reset — no dirty files)
            "",  # git checkout main
            "",  # git reset --hard origin/main
            pre_bump_sha,  # git rev-parse HEAD (pre-bump)
            "",  # git checkout -b releases/2026.4.14.1
            "",  # git status --porcelain (staging check — empty, no dirty files)
            "",  # git tag --list (for prior tags in _collect_commits_range)
            "",  # git log (no commits in range)
            "",  # git log --merges (no merges to credit)
            "",  # git push origin releases/2026.4.14.1
            "",  # git tag 2026.4.14.1 <sha>
            "",  # git push origin refs/tags/2026.4.14.1
        ]
    )
    mock_run.side_effect = lambda cmd, **kw: next(outputs, "")

    resource = make_resource()
    returned_version, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert returned_version.version == version_str
    assert metadata["action"] == "create"

    # Verify tag was created pointing at pre_bump_sha
    tag_calls = [
        c
        for c in mock_run.call_args_list
        if "tag" in c.args[0] and pre_bump_sha in c.args[0]
    ]
    assert tag_calls, "Expected git tag call with pre_bump_sha"


@patch("concourse._run")
def test_create_release_retrigger_with_matching_tag_is_idempotent(mock_run, tmp_path):
    """A retriggered create action for an already-tagged version is a no-op.

    Concourse re-triggers the build job whenever fetch_new_versions returns a
    changed ReleaseVersion -- including when only commit_count/authors shift
    because new commits landed on the tracked branch while a release was
    still in flight, even though the release `version` string itself is
    unchanged. Without this guard, retrying `create` for a version that
    already has a matching tag crashes on git tag's "already exists" error.
    """
    version_str = "2026.7.22.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "abc1234" * 5

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return pre_bump_sha
        if "tag" in cmd and "--list" in cmd:
            return version_str  # the tag already exists remotely
        if cmd[:3] == ["git", "rev-list", "-n1"]:
            return pre_bump_sha  # existing tag points at the same commit
        if "status" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    returned_version, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert returned_version.version == version_str
    assert metadata["action"] == "create"

    tag_create_calls = [
        c for c in mock_run.call_args_list if c.args[0][:3] == ["git", "tag", "-a"]
    ]
    assert not tag_create_calls, "Should not re-create an already-existing tag"
    push_tag_calls = [
        c
        for c in mock_run.call_args_list
        if c.args[0][:2] == ["git", "push"] and "refs/tags/" in " ".join(c.args[0])
    ]
    assert not push_tag_calls, "Should not push a tag that already exists"
    branch_push_calls = [
        c
        for c in mock_run.call_args_list
        if c.args[0][:3] == ["git", "push", "origin"]
        and c.args[0][3].startswith("releases/")
    ]
    assert not branch_push_calls, "A retrigger should skip the branch push too"


@patch("concourse._run")
def test_create_release_retrigger_since_ref_excludes_self(mock_run, tmp_path):
    """since_ref on a retrigger is the prior release tag, not `version` itself.

    prior_tags[-1] is `version` once it is already tagged (it's the latest
    tag), so naively using that as since_ref would make the commit/changelog
    range for this release measure zero commits against itself instead of
    the actual prior release.
    """
    version_str = "2026.7.22.1"
    prior_version = "2026.7.21.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "abc1234" * 5

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return pre_bump_sha
        if "tag" in cmd and "--list" in cmd:
            return f"{prior_version}\n{version_str}"
        if cmd[:3] == ["git", "rev-list", "-n1"]:
            return pre_bump_sha  # existing tag points at the same commit
        if "status" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    returned_version, _ = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert returned_version.since == prior_version


@patch("concourse._run")
def test_create_release_tag_conflict_with_different_sha_raises(mock_run, tmp_path):
    """A tag pointing at a different commit is a real conflict, not a retrigger."""
    version_str = "2026.7.22.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "abc1234" * 5
    other_sha = "def5678" * 5

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return pre_bump_sha
        if "tag" in cmd and "--list" in cmd:
            return version_str
        if cmd[:3] == ["git", "rev-list", "-n1"]:
            return other_sha  # existing tag points at a different commit
        if "status" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    with pytest.raises(RuntimeError, match="does not match the commit being released"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="create",
            repo_dir="app-source",
            version_file="release/version",
        )


@patch("concourse._run")
def test_publish_new_version_create_stashes_dirty_files(mock_run, tmp_path):
    """Dirty files from bump_version_task are stashed before git reset --hard.

    Stashed changes are popped after the reset so they survive and land in the
    release commit.
    """
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "prebump1" * 5
    stash_calls: list[list[str]] = []
    status_call_count = 0

    def fake_run(cmd, **kw):
        nonlocal status_call_count
        if "stash" in cmd:
            stash_calls.append(list(cmd))
            return ""
        if "status" in cmd and "--porcelain" in cmd:
            status_call_count += 1
            # First call (pre-reset check): return dirty marker to trigger stash.
            # Second call (staging check after stash pop): return dirty to trigger add.
            return "M pyproject.toml" if status_call_count <= 2 else ""
        if "rev-parse" in cmd:
            return pre_bump_sha
        if "tag" in cmd and "--list" in cmd:
            return ""
        if "log" in cmd:
            return ""
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    stash_push = [c for c in stash_calls if "push" in c]
    stash_pop = [c for c in stash_calls if "pop" in c]
    assert stash_push, "Expected git stash push when dirty files are present"
    assert stash_pop, "Expected git stash pop to restore version-bump changes"
    # stash push must precede stash pop
    push_idx = stash_calls.index(stash_push[0])
    pop_idx = stash_calls.index(stash_pop[0])
    assert push_idx < pop_idx, "git stash push must precede git stash pop"


@patch("concourse._run")
def test_create_without_commit_hash_never_cherry_picks(mock_run, tmp_path):
    """Only a hotfix cherry-picks; a normal cut is the tracked branch as-is."""
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text("2026.4.14.1")
    (tmp_path / "app-source").mkdir()

    mock_run.side_effect = _FakeRemote()
    make_resource().publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    all_cmds = [" ".join(c.args[0]) for c in mock_run.call_args_list]
    assert not any("cherry-pick" in c for c in all_cmds)


# ---------------------------------------------------------------------------
# publish_new_version — hotfix, against real repositories
# ---------------------------------------------------------------------------
#
# These run real git instead of stubbing _run: what a hotfix contains is a
# property of the commit graph, which a stub can only restate.

PROD = "2026.9.1.1"
HOTFIX = "2026.9.10.1"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, message: str, **files: str) -> str:
    for name, content in files.items():
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class _World:
    origin: Path
    dev: Path
    fix_sha: str
    prod_sha: str  # the `Release PROD` commit the production image was built from


@pytest.fixture
def git_isolated(tmp_path, monkeypatch):
    """Keep the developer's git config (signing, hooks, identity) out of it."""
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def world(tmp_path, git_isolated) -> _World:
    """Build an origin with PROD released and finished, then unreleased work and a fix.

    Mirrors what the resource leaves behind: the PROD tag on the pre-bump
    commit, its `Release` and `Merge releases/` commits on main after it.
    """
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))

    cut = _commit(dev, "Initial", **{"app.txt": "broken\n", "version.txt": "0\n"})
    _git(dev, "checkout", "-q", "-b", f"releases/{PROD}")
    prod_sha = _commit(dev, f"Release {PROD}", **{"version.txt": f"{PROD}\n"})
    _git(dev, "checkout", "-q", "main")
    _git(
        dev,
        "merge",
        "-q",
        "--no-ff",
        f"releases/{PROD}",
        "-m",
        f"Merge releases/{PROD}",
    )
    _git(dev, "tag", "-a", PROD, "-m", f"Release {PROD}", cut)
    _git(dev, "branch", "-q", "-D", f"releases/{PROD}")

    _commit(dev, "Unreleased feature", **{"feature.txt": "unreleased\n"})
    fix_sha = _commit(dev, "Fix the bug", **{"app.txt": "fixed\n"})
    _commit(dev, "More unreleased work", **{"other.txt": "unreleased\n"})
    _git(dev, "push", "-q", "origin", "main", "--tags")
    return _World(origin=origin, dev=dev, fix_sha=fix_sha, prod_sha=prod_sha)


@pytest.fixture
def in_production(mocker):
    return mocker.patch.object(ReleaseResource, "_production_state", return_value=True)


def _workspace(tmp_path: Path, origin: Path, version: str = HOTFIX) -> Path:
    """Build a put's inputs: a single-branch checkout, bumped, and the version file."""
    sources = Path(tempfile.mkdtemp(dir=tmp_path))
    checkout = sources / "app-source"
    _git(tmp_path, "clone", "-q", "--single-branch", str(origin), str(checkout))
    (checkout / "version.txt").write_text(f"{version}\n")  # bump_version_task
    (sources / "release").mkdir()
    (sources / "release" / "version").write_text(version)
    return sources


def _put(
    sources: Path,
    action: Literal["create", "finish", "abandon"] = "create",
    **params: Any,
):
    return make_resource().publish_new_version(
        sources,
        MagicMock(),
        action=action,
        repo_dir="app-source",
        version_file="release/version",
        **params,
    )


def _tree(repo: Path, rev: str) -> list[str]:
    return _git(repo, "ls-tree", "--name-only", rev).split()


def test_hotfix_is_production_plus_the_fix(tmp_path, world, in_production):
    version, metadata = _put(
        _workspace(tmp_path, world.origin), commit_hash=world.fix_sha
    )

    tag_sha = _git(world.origin, "rev-list", "-n1", HOTFIX)
    assert version.head_sha == tag_sha
    assert version.since == PROD, "release notes must cover only the hotfix"
    assert version.in_flight == HOTFIX
    assert metadata["hotfix"] == world.fix_sha
    in_production.assert_called_once_with(PROD)

    assert _git(world.origin, "rev-parse", f"{tag_sha}^") == world.prod_sha
    assert _git(world.origin, "show", f"{tag_sha}:app.txt") == "fixed"
    assert "feature.txt" not in _tree(world.origin, tag_sha), (
        "unreleased work on main must not ride along with a hotfix"
    )
    assert "other.txt" not in _tree(world.origin, tag_sha)
    assert f"(cherry picked from commit {world.fix_sha})" in _git(
        world.origin, "log", "-1", "--format=%B", tag_sha
    )

    branch = f"releases/{HOTFIX}"
    assert _git(world.origin, "log", "-1", "--format=%s", branch) == f"Release {HOTFIX}"
    assert _git(world.origin, "rev-parse", f"{branch}^") == tag_sha
    assert _git(world.origin, "show", f"{branch}:version.txt") == HOTFIX


def test_hotfix_finishes_back_into_the_tracked_branch(tmp_path, world, in_production):
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")

    assert _git(world.origin, "show", "main:version.txt") == HOTFIX
    assert _git(world.origin, "show", "main:app.txt") == "fixed"
    assert _git(world.origin, "show", "main:feature.txt") == "unreleased"
    assert not _git(world.origin, "branch", "--list", f"releases/{HOTFIX}")


def test_finish_bounds_the_follow_up_in_to_the_merge_commit(tmp_path, world, mocker):
    """Concourse runs `in` on the finish version; it must not look up commits.

    An empty ``since`` listed, and looked up on GitHub one by one, the newest 50
    commits on the tracked branch: about 80s on xpro for notes nothing reads,
    long enough for a Concourse restart to land mid-step and error a deploy that
    had finished. The clone and the Production status read still run.
    """
    _put(_workspace(tmp_path, world.origin, version=CUT))
    finished, metadata = _put(
        _workspace(tmp_path, world.origin, version=CUT), action="finish"
    )

    merge = _git(world.origin, "rev-parse", "main")
    assert metadata["action"] == "finish"
    assert finished.in_flight == ""
    assert finished.head_sha == merge
    assert finished.since == _git(world.origin, "rev-parse", f"{merge}^1")

    enrich = mocker.patch(
        "concourse._enrich_with_github", side_effect=lambda commits, *a, **k: commits
    )
    dest = tmp_path / "get"
    make_resource(
        uri=f"file://{world.origin}", repository="mitodl/my-app", access_token="t"
    ).download_version(finished, dest, MagicMock())

    # The range is the merge commit alone, which is release bookkeeping and is
    # dropped from the notes, so there is no commit to look up.
    assert json.loads((dest / "commits.json").read_text()) == []
    enrich.assert_called_once()
    assert enrich.call_args.args[0] == []


def test_finish_with_no_parent_commit_leaves_since_empty(tmp_path, mocker):
    """A tip with no first parent cannot bound the range; it must not fail the put."""
    mocker.patch.object(ReleaseResource, "_finish_release", return_value="root" * 10)

    def fake_run(cmd, **kw):
        if "--verify" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return ""

    mocker.patch("concourse._run", side_effect=fake_run)
    (tmp_path / "release").mkdir()
    (tmp_path / "release" / "version").write_text(CUT)
    (tmp_path / "app-source").mkdir()

    finished, _ = make_resource().publish_new_version(
        tmp_path,
        MagicMock(),
        action="finish",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert finished.since == ""
    assert finished.head_sha == "root" * 10


def test_hotfix_refuses_while_another_release_is_in_flight(
    tmp_path, world, in_production
):
    """Doof refused too. The in-flight release is usually the one being fixed."""
    in_flight = "2026.9.9.1"
    _git(world.dev, "push", "-q", "origin", f"main:refs/heads/releases/{in_flight}")

    with pytest.raises(RuntimeError, match=f"Release {in_flight} is in flight"):
        _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert _git(world.origin, "branch", "--list", f"releases/{in_flight}"), (
        "a hotfix must not supersede the in-flight release"
    )
    assert not _git(world.origin, "tag", "--list", HOTFIX)
    assert not _git(world.origin, "branch", "--list", f"releases/{HOTFIX}")


@pytest.mark.parametrize("state", [False, None])
def test_hotfix_refuses_unless_production_is_confirmed(tmp_path, world, mocker, state):
    """Unlike supersede, not knowing is a refusal: the base would be a guess."""
    mocker.patch.object(ReleaseResource, "_production_state", return_value=state)

    with pytest.raises(RuntimeError, match="Cannot confirm that production"):
        _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert not _git(world.origin, "tag", "--list", HOTFIX)


def test_hotfix_refuses_a_commit_already_in_production(tmp_path, world, in_production):
    shipped = _git(world.dev, "rev-list", "--max-parents=0", "HEAD")

    with pytest.raises(RuntimeError, match="already in production"):
        _put(_workspace(tmp_path, world.origin), commit_hash=shipped)


def test_hotfix_refuses_without_a_release(tmp_path, git_isolated, in_production):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    fix = _commit(dev, "Fix", **{"version.txt": "0\n"})
    _git(dev, "push", "-q", "origin", "main")

    with pytest.raises(RuntimeError, match="no release to hotfix"):
        _put(_workspace(tmp_path, origin), commit_hash=fix)


def test_hotfix_retrigger_is_a_noop(tmp_path, world, in_production):
    first, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    second, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert second.head_sha == first.head_sha
    assert _git(world.origin, "rev-list", "-n1", HOTFIX) == first.head_sha


def test_hotfix_retrigger_for_a_different_commit_fails(tmp_path, world, in_production):
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    other = _commit(world.dev, "Another fix", **{"late.txt": "fix\n"})
    _git(world.dev, "push", "-q", "origin", "main")

    with pytest.raises(RuntimeError, match="is not a hotfix of"):
        _put(_workspace(tmp_path, world.origin), commit_hash=other)


def test_hotfix_of_a_merge_commit_takes_its_mainline_diff(
    tmp_path, world, in_production
):
    _git(world.dev, "checkout", "-q", "-b", "fix-branch")
    _commit(world.dev, "Fix on a branch", **{"hotfix.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "fix-branch", "-m", "Merge fix-branch")
    merge_sha = _git(world.dev, "rev-parse", "HEAD")
    _git(world.dev, "push", "-q", "origin", "main")

    version, _ = _put(_workspace(tmp_path, world.origin), commit_hash=merge_sha)

    tree = _tree(world.origin, version.head_sha)
    assert "hotfix.txt" in tree
    assert "feature.txt" not in tree


def test_hotfix_fetches_a_commit_the_checkout_does_not_have(
    tmp_path, world, in_production
):
    """The git resource checkout carries only the tracked branch."""
    _git(world.dev, "checkout", "-q", "-b", "hotfix-only", world.prod_sha)
    fix = _commit(world.dev, "Fix off main", **{"hotfix.txt": "fix\n"})
    _git(world.dev, "push", "-q", "origin", "hotfix-only")

    version, _ = _put(_workspace(tmp_path, world.origin), commit_hash=fix)

    assert "hotfix.txt" in _tree(world.origin, version.head_sha)


# ---------------------------------------------------------------------------
# Hotfix requests: check / in / out
# ---------------------------------------------------------------------------


def _request_hotfix(world: _World, name: str, sha: str) -> None:
    _git(world.dev, "tag", f"hotfix/{name}", sha)
    _git(world.dev, "push", "-q", "origin", f"hotfix/{name}")


def _remote_tags(origin: Path) -> list[str]:
    return _git(origin, "tag", "--list").split()


def _check_all(world: _World) -> list[ReleaseVersion]:
    return make_resource(uri=f"file://{world.origin}").fetch_new_versions(None)


def _check(world: _World) -> ReleaseVersion:
    """Return the newest version check offers, which the build job takes."""
    return _check_all(world)[-1]


def _cuts(world: _World, **kwargs: Any) -> list[ReleaseVersion]:
    """Return the re-emitted cuts: everything check offers but the newest."""
    resource = make_resource(uri=f"file://{world.origin}", **kwargs)
    return resource.fetch_new_versions(None)[:-1]


def test_check_offers_a_pending_hotfix(world):
    _request_hotfix(world, world.fix_sha, world.fix_sha)

    version = _check(world)

    assert version.hotfix == world.fix_sha
    assert version.head_sha == world.fix_sha
    assert version.since == PROD
    assert version.commit_count == "1"
    assert version.version == _compute_next_version([PROD])


# ---------------------------------------------------------------------------
# check: re-emitting the newest cuts, so a fresh version history is not empty
# ---------------------------------------------------------------------------

CUT = "2026.9.10.2"


def test_check_re_emits_what_create_emitted(tmp_path, world):
    """A rebuilt image gives the resource a fresh history; the deploy jobs need this.

    Concourse matches ``passed:`` by the digest of the version's JSON, so
    anything short of field-for-field equality strands them all the same.
    """
    created, _ = _put(_workspace(tmp_path, world.origin, version=CUT))

    versions = _check_all(world)

    assert versions[-2] == created
    assert versions[-1].version == CUT, "the newest version is still check's own"
    assert versions[-1] != created


def test_check_re_emits_what_create_emitted_after_finish(tmp_path, world):
    created, _ = _put(_workspace(tmp_path, world.origin, version=CUT))
    _put(_workspace(tmp_path, world.origin, version=CUT), action="finish")

    assert _cuts(world)[-1] == created


def test_check_re_emits_what_a_hotfix_create_emitted(tmp_path, world, in_production):
    created, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    assert created.hotfix == world.fix_sha

    assert _cuts(world)[-1] == created


def test_check_re_emits_a_finished_hotfix_too(tmp_path, world, in_production):
    created, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")

    assert _cuts(world)[-1] == created


def _subjects(commits: list[dict[str, Any]]) -> list[str]:
    return [c["message"] for c in commits]


def _get(tmp_path: Path, world: _World, version: ReleaseVersion) -> Path:
    dest = Path(tempfile.mkdtemp(dir=tmp_path))
    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock()
    )
    return dest


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "in-flight"])
def test_the_release_after_a_hotfix_does_not_list_the_fix_again(
    tmp_path, world, in_production, finished
):
    """The hotfix shipped a copy of the fix; the original is not unreleased work.

    Listing it again put the fix in the next release's changelog and checklist
    a second time and mentioned its author again.
    """
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    if finished:
        _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    assert version.since == HOTFIX
    assert version.commit_count == "2"
    dest = _get(tmp_path, world, version)
    commits = json.loads((dest / "commits.json").read_text())
    assert _subjects(commits) == ["More unreleased work", "Unreleased feature"]
    assert "Fix the bug" not in (dest / "changelog_entry.md").read_text()
    assert "Fix the bug" not in (dest / "checklist.md").read_text()


def test_the_release_after_two_hotfixes_lists_neither_fix(
    tmp_path, world, in_production
):
    """A hotfix of a hotfix carries the first one's picks in its ancestry too."""
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    second_fix = _commit(world.dev, "Fix it again", **{"app.txt": "fixed twice\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    second = "2026.9.10.2"
    _put(_workspace(tmp_path, world.origin, version=second), commit_hash=second_fix)
    _put(_workspace(tmp_path, world.origin, version=second), action="finish")

    version = _check(world)

    assert version.since == second
    commits = json.loads((_get(tmp_path, world, version) / "commits.json").read_text())
    assert _subjects(commits) == ["More unreleased work", "Unreleased feature"]


def test_a_hotfix_of_everything_unreleased_leaves_nothing_to_release(
    tmp_path, world, in_production
):
    """With every commit shipped by the hotfix, check offers no new release."""
    unreleased = _git(world.origin, "rev-list", f"{world.prod_sha}..main").split()
    unreleased = [
        sha
        for sha in unreleased
        if not _git(world.origin, "log", "-1", "--format=%s", sha).startswith("Merge")
    ]
    _put(_workspace(tmp_path, world.origin), commit_hash=" ".join(unreleased))
    _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    assert version.version == HOTFIX, "no new release for work already shipped"


def test_a_normal_release_after_a_hotfix_leaves_the_fix_out_of_its_changelog(
    tmp_path, world, in_production
):
    """The CHANGELOG.md entry that create writes is built from the same range."""
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")
    nxt = "2026.9.10.2"

    make_resource(changelog_style="cumulative").publish_new_version(
        _workspace(tmp_path, world.origin, version=nxt),
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    changelog = _git(world.origin, "show", f"releases/{nxt}:CHANGELOG.md")
    entry = changelog.split(f"## [{nxt}]")[1].split("## [")[0]
    assert "Unreleased feature" in entry
    assert "More unreleased work" in entry
    assert "Fix the bug" not in entry


def _fragment_world(world: _World) -> str:
    """Give main a fix that adds a changelog fragment; return the fix."""
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    (world.dev / "changelog.d").mkdir()
    fix = _commit(
        world.dev,
        "Fix with a fragment",
        **{"patch.txt": "fixed\n", "changelog.d/fix.md": "- Fixed it\n"},
    )
    _commit(world.dev, "Unreleased fragment", **{"changelog.d/later.md": "- Later\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    return fix


def _consume_fragment(sources: Path) -> Path:
    """Do what scriv's collect does in bump_version_task: delete the fragment."""
    (sources / "app-source" / "changelog.d" / "fix.md").unlink()
    return sources


def _hotfix_tree(tmp_path: Path, world: _World, fix: str) -> Path:
    """Build a workspace on production plus *fix*, as a hotfix bump sees it."""
    sources = _workspace(tmp_path, world.origin)
    checkout = sources / "app-source"
    _git(checkout, "checkout", "-q", "--detach", world.prod_sha)
    _git(checkout, "cherry-pick", "-x", fix)
    (checkout / "version.txt").write_text(f"{HOTFIX}\n")
    return sources


def test_finishing_a_hotfix_deletes_what_its_release_commit_consumed(
    tmp_path, world, in_production
):
    """The hotfix's fragment must not stay on main to be collected again."""
    fix = _fragment_world(world)
    _put(_consume_fragment(_hotfix_tree(tmp_path, world, fix)), commit_hash=fix)
    assert "fix.md" not in _git(world.origin, "ls-tree", "-r", f"releases/{HOTFIX}")

    _put(_workspace(tmp_path, world.origin), action="finish")

    fragments = _git(world.origin, "ls-tree", "--name-only", "main", "changelog.d/")
    assert fragments.split() == ["changelog.d/later.md"], "unreleased work stays"
    assert _git(world.origin, "log", "-1", "--format=%s", "main") == (
        f"Merge releases/{HOTFIX}"
    )
    assert len(_git(world.origin, "log", "-1", "--format=%P", "main").split()) == 2


def test_finishing_a_hotfix_keeps_a_consumed_file_edited_on_main(
    tmp_path, world, in_production
):
    """An edit made since is later work, not what the release consumed."""
    fix = _fragment_world(world)
    _put(_consume_fragment(_hotfix_tree(tmp_path, world, fix)), commit_hash=fix)
    _commit(world.dev, "Reword", **{"changelog.d/fix.md": "- Fixed it better\n"})
    _git(world.dev, "push", "-q", "origin", "main")

    _put(_workspace(tmp_path, world.origin), action="finish")

    assert _git(world.origin, "show", "main:changelog.d/fix.md") == "- Fixed it better"


def test_finishing_a_hotfix_keeps_a_consumed_file_whose_mode_changed_on_main(
    tmp_path, world, in_production
):
    """Same bytes under a new mode is still a change made since."""
    fix = _fragment_world(world)
    _put(_consume_fragment(_hotfix_tree(tmp_path, world, fix)), commit_hash=fix)
    _git(world.dev, "update-index", "--chmod=+x", "changelog.d/fix.md")
    _git(world.dev, "commit", "-q", "-m", "Make it executable")
    _git(world.dev, "push", "-q", "origin", "main")

    _put(_workspace(tmp_path, world.origin), action="finish")

    entry = _git(world.origin, "ls-tree", "main", "changelog.d/fix.md")
    assert entry.startswith("100755 "), entry


def test_finish_rerun_after_main_was_pushed_deletes_the_branch(
    tmp_path, world, in_production
):
    """A finish that pushed main but not the branch delete must not wedge."""
    _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    tip = _git(world.origin, "rev-parse", f"releases/{HOTFIX}")
    _put(_workspace(tmp_path, world.origin), action="finish")
    merged = _git(world.origin, "rev-parse", "main")
    _git(world.origin, "branch", f"releases/{HOTFIX}", tip)

    _put(_workspace(tmp_path, world.origin), action="finish")

    assert _git(world.origin, "rev-parse", "main") == merged
    assert not _git(world.origin, "branch", "--list", f"releases/{HOTFIX}")


def test_the_release_after_a_hotfix_of_a_merge_commit_counts_none_of_it(
    tmp_path, world, in_production
):
    """The branch a picked merge brought in shipped with it."""
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "pr")
    _commit(world.dev, "Fix on a branch", **{"patch.txt": "fixed\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #9")
    merge = _git(world.dev, "rev-parse", "HEAD")
    _git(world.dev, "push", "-q", "origin", "main")
    unreleased = [
        sha
        for sha in _git(
            world.origin, "rev-list", "--first-parent", f"{PROD}..main"
        ).split()
        if not _git(world.origin, "log", "-1", "--format=%s", sha).startswith(
            "Merge rel"
        )
    ]
    assert merge in unreleased
    _put(_workspace(tmp_path, world.origin), commit_hash=" ".join(unreleased))
    _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    assert version.version == HOTFIX, "everything shipped; nothing to release"


def test_the_release_after_a_hotfix_of_a_merge_still_lists_unpicked_work(
    tmp_path, world, in_production
):
    """Only what the picked merge brought in is left out."""
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "pr")
    _commit(world.dev, "Fix on a branch", **{"patch.txt": "fixed\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #9")
    merge = _git(world.dev, "rev-parse", "HEAD")
    _git(world.dev, "push", "-q", "origin", "main")
    _put(_workspace(tmp_path, world.origin), commit_hash=merge)
    _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    assert version.version != HOTFIX
    assert version.commit_count == "3"
    commits = json.loads((_get(tmp_path, world, version) / "commits.json").read_text())
    assert _subjects(commits) == [
        "More unreleased work",
        "Fix the bug",
        "Unreleased feature",
    ]


def test_the_release_after_a_hotfix_of_a_branch_commit_leaves_out_its_merge(
    tmp_path, world, in_production
):
    """A PR merged without squashing, hotfixed by its commit, is not listed again.

    Regression: ol-analytics-api PR #179 was merged with a merge commit, and
    `/doof hotfix` was given the PR's own commit. The pick left that commit out
    of the next release, but not the merge commit around it, so the release
    after the hotfix listed an empty "Merge pull request #179" and mentioned
    its author again.
    """
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "pr")
    branch_commit = _commit(world.dev, "Fix on a branch", **{"patch.txt": "fixed\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #9")
    _git(world.dev, "push", "-q", "origin", "main")
    _put(_workspace(tmp_path, world.origin), commit_hash=branch_commit)
    _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    assert version.commit_count == "3"
    commits = json.loads((_get(tmp_path, world, version) / "commits.json").read_text())
    assert _subjects(commits) == [
        "More unreleased work",
        "Fix the bug",
        "Unreleased feature",
    ]


def test_a_merge_reaching_past_a_shallow_boundary_is_still_listed(
    tmp_path, git_isolated
):
    """Commits hidden by a shallow clone may be unpicked, so the merge stays."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    _commit(origin, "Start", **{"a.txt": "0\n"})
    _git(origin, "tag", "base")
    _git(origin, "checkout", "-q", "-b", "pr")
    hidden = _commit(origin, "Old branch work", **{"b.txt": "1\n"})
    visible = _commit(origin, "Branch tip", **{"c.txt": "2\n"})
    _git(origin, "checkout", "-q", "main")
    _commit(origin, "Main work", **{"d.txt": "3\n"})
    _git(origin, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #9")
    merge = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "hotfix", "base")
    _git(origin, "cherry-pick", "-x", visible)
    _git(origin, "tag", "since")
    _git(origin, "checkout", "-q", "main")
    _git(origin, "merge", "-q", "--no-ff", "since", "-m", "Merge releases/2026.9.10.1")

    full = concourse._already_picked(origin, "since", "main", env=dict(os.environ))
    assert merge not in full, "one branch commit was not picked"
    assert hidden not in full

    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--no-local", f"file://{origin}", str(shallow))
    # Cut the clone at the branch tip, so the unpicked commit below it is hidden.
    (shallow / ".git" / "shallow").write_text(f"{visible}\n")
    _git(shallow, "fetch", "-q", "origin", "+refs/tags/*:refs/tags/*")

    picked = concourse._already_picked(
        shallow, "since", "origin/main", env=dict(os.environ)
    )

    assert merge not in picked


def test_a_merge_that_brought_in_unpicked_work_is_still_listed(
    tmp_path, world, in_production
):
    """Only a merge whose whole branch was picked is left out.

    The checklist lists a PR merged with a merge commit as that merge alone, so
    the merge has to stay while any commit it brought in is unreleased.
    """
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "pr")
    picked = _commit(world.dev, "Fix on a branch", **{"patch.txt": "fixed\n"})
    _commit(world.dev, "Follow-up on the branch", **{"patch2.txt": "more\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #9")
    _git(world.dev, "push", "-q", "origin", "main")
    _put(_workspace(tmp_path, world.origin), commit_hash=picked)
    _put(_workspace(tmp_path, world.origin), action="finish")

    version = _check(world)

    commits = json.loads((_get(tmp_path, world, version) / "commits.json").read_text())
    assert "Merge pull request #9" in _subjects(commits)
    # The merge and the unpicked follow-up; the picked commit is not counted.
    assert version.commit_count == "5"


def test_finishing_a_hotfix_matches_consumed_paths_literally(
    tmp_path, world, in_production
):
    """A consumed name holding [ ] must not take a file it happens to match."""
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    (world.dev / "changelog.d").mkdir()
    fix = _commit(
        world.dev,
        "Fix with a bracketed fragment",
        **{"patch.txt": "fixed\n", "changelog.d/fix[1].md": "- Fixed\n"},
    )
    _commit(world.dev, "Sibling", **{"changelog.d/fix1.md": "- Fixed\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    sources = _hotfix_tree(tmp_path, world, fix)
    (sources / "app-source" / "changelog.d" / "fix[1].md").unlink()
    _put(sources, commit_hash=fix)

    _put(_workspace(tmp_path, world.origin), action="finish")

    fragments = _git(world.origin, "ls-tree", "--name-only", "main", "changelog.d/")
    assert fragments.split() == ["changelog.d/fix1.md"]


def test_check_never_re_emits_an_abandoned_release(tmp_path, world, mocker):
    """Its tag is gone, so the release before it is rebuilt instead."""
    mocker.patch.object(ReleaseResource, "_reached_production", return_value=False)
    _put(_workspace(tmp_path, world.origin, version=CUT))
    _put(_workspace(tmp_path, world.origin, version=CUT), action="abandon")

    cut = _cuts(world)[-1]

    assert cut.version == PROD
    assert cut.head_sha == _git(world.origin, "rev-list", "-n1", PROD)
    assert cut.in_flight == PROD
    assert cut.since == ""
    assert cut.hotfix == ""


# ---------------------------------------------------------------------------
# abandon: an abandoned version is recorded and never cut again
# ---------------------------------------------------------------------------


@pytest.fixture
def never_shipped(mocker):
    return mocker.patch.object(
        ReleaseResource, "_reached_production", return_value=False
    )


def _cut_and_abandon(tmp_path: Path, world: _World) -> str:
    version = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=version))
    _put(_workspace(tmp_path, world.origin, version=version), action="abandon")
    return version


def test_check_never_offers_an_abandoned_version_again(tmp_path, world, never_shipped):
    """Its image tag was pushed, and a deploy by a re-used tag changes nothing."""
    abandoned = _cut_and_abandon(tmp_path, world)

    assert abandoned not in _remote_tags(world.origin)
    assert f"{ABANDONED_TAG_PREFIX}{abandoned}" in _remote_tags(world.origin)
    assert _git(
        world.origin, "rev-list", "-n1", f"{ABANDONED_TAG_PREFIX}{abandoned}"
    ) == (_git(world.origin, "rev-parse", "main")), (
        "the record names the commit the abandoned release was cut from"
    )
    assert _check(world).version == _compute_next_version([abandoned])


def test_a_superseded_version_is_recorded_too(tmp_path, world, never_shipped):
    """Cutting over an unshipped release deletes its tag the same way."""
    first = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=first))
    _commit(world.dev, "More work", **{"more.txt": "more\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    second = _check(world).version
    assert second == _compute_next_version([first])

    _, metadata = _put(_workspace(tmp_path, world.origin, version=second))
    _put(_workspace(tmp_path, world.origin, version=second), action="abandon")

    assert metadata["superseded"] == first
    assert {f"{ABANDONED_TAG_PREFIX}{first}", f"{ABANDONED_TAG_PREFIX}{second}"} <= set(
        _remote_tags(world.origin)
    )
    assert _check(world).version == _compute_next_version([first, second])


def test_create_refuses_an_abandoned_version(tmp_path, world, never_shipped):
    """A re-run of an old build can still carry one; check alone cannot stop it."""
    abandoned = _cut_and_abandon(tmp_path, world)

    with pytest.raises(RuntimeError, match="it was abandoned"):
        _put(_workspace(tmp_path, world.origin, version=abandoned))

    assert abandoned not in _remote_tags(world.origin)
    assert not _git(world.origin, "branch", "--list", f"releases/{abandoned}")


def test_abandoning_twice_is_still_a_no_op(tmp_path, world, never_shipped):
    abandoned = _cut_and_abandon(tmp_path, world)

    _, metadata = _put(
        _workspace(tmp_path, world.origin, version=abandoned), action="abandon"
    )

    assert f"{ABANDONED_TAG_PREFIX}{abandoned}" in _remote_tags(world.origin)
    assert metadata["abandoned_tag"] == "already-abandoned"


def test_abandon_of_the_next_version_fails_and_in_flight_names_the_release(
    tmp_path, world, never_shipped
):
    """Once the branch moves on, check's newest version is not the one in flight.

    Live on ol-analytics-api 2026-11-23: an abandon job bound the next version,
    found nothing to delete and succeeded, leaving the release in flight. That
    version now fails the build, and its `in_flight` field names the release
    the abandon has to cancel.
    """
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    _commit(world.dev, "Unreleased work", **{"later.txt": "later\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    offered = _check(world)
    assert offered.version != cut
    assert offered.in_flight == cut

    with pytest.raises(RuntimeError, match="it was never cut"):
        _put(
            _workspace(tmp_path, world.origin, version=offered.version),
            action="abandon",
        )
    assert cut in _remote_tags(world.origin)
    assert _git(world.origin, "branch", "--list", f"releases/{cut}")

    _put(
        _workspace(tmp_path, world.origin, version=offered.in_flight), action="abandon"
    )

    assert cut not in _remote_tags(world.origin)
    assert not _git(world.origin, "branch", "--list", f"releases/{cut}")
    assert f"{ABANDONED_TAG_PREFIX}{cut}" in _remote_tags(world.origin)


# ---------------------------------------------------------------------------
# abandon with require_request: only the release someone asked to cancel
# ---------------------------------------------------------------------------


def _request_abandon(world: _World, version: str) -> None:
    _git(world.dev, "fetch", "-q", "origin", f"releases/{version}")
    _git(world.dev, "tag", f"{ABANDON_REQUEST_TAG_PREFIX}{version}", "FETCH_HEAD")
    _git(world.dev, "push", "-q", "origin", f"{ABANDON_REQUEST_TAG_PREFIX}{version}")


def _abandon_in_flight(tmp_path: Path, world: _World):
    """Abandon what check names in flight, as abandon-<app>-release does."""
    in_flight = _check(world).in_flight
    return _put(
        _workspace(tmp_path, world.origin, version=in_flight),
        action="abandon",
        require_request=True,
    )


def test_a_requested_abandon_cancels_the_release_and_consumes_the_request(
    tmp_path, world, never_shipped
):
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    _request_abandon(world, cut)

    _, metadata = _abandon_in_flight(tmp_path, world)

    assert metadata["abandoned_tag"] == "deleted"
    assert not _git(world.origin, "branch", "--list", f"releases/{cut}")
    assert f"{ABANDONED_TAG_PREFIX}{cut}" in _remote_tags(world.origin)
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{cut}" not in _remote_tags(world.origin)


def test_an_abandon_nobody_requested_is_refused(tmp_path, world, never_shipped):
    """E.g. a manual trigger in the Concourse UI: nothing says which release."""
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))

    with pytest.raises(RuntimeError, match="no abandon-request/"):
        _abandon_in_flight(tmp_path, world)

    assert cut in _remote_tags(world.origin)
    assert _git(world.origin, "branch", "--list", f"releases/{cut}")


def test_an_abandon_requested_for_a_superseded_release_spares_its_successor(
    tmp_path, world, never_shipped
):
    """The race: `/doof abandon` saw A, then a supersede cut B before the build.

    Without the request the build's check names B in flight and the job
    cancels B, a release nobody asked to abandon.
    """
    first = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=first))
    _request_abandon(world, first)
    _commit(world.dev, "More work", **{"more.txt": "more\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    second = _check(world).version
    _, created = _put(_workspace(tmp_path, world.origin, version=second))
    assert created["superseded"] == first
    assert _check(world).in_flight == second
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{first}" not in _remote_tags(world.origin), (
        "the supersede cancelled the requested release, so its request is spent"
    )

    with pytest.raises(RuntimeError, match=f"no abandon-request/{second} tag"):
        _abandon_in_flight(tmp_path, world)

    assert second in _remote_tags(world.origin)
    assert _git(world.origin, "branch", "--list", f"releases/{second}")

    _request_abandon(world, second)
    _abandon_in_flight(tmp_path, world)

    assert not _git(world.origin, "branch", "--list", f"releases/{second}")
    assert f"{ABANDONED_TAG_PREFIX}{second}" in _remote_tags(world.origin)


def test_a_refused_abandon_keeps_its_request_for_a_re_run(
    tmp_path, world, never_shipped, mocker
):
    """A re-run of the failed build binds the same version and needs the request."""
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    _request_abandon(world, cut)
    mocker.patch.object(
        ReleaseResource,
        "_abandon_release",
        side_effect=RuntimeError("Could not delete the tag"),
    )

    with pytest.raises(RuntimeError, match="Could not delete the tag"):
        _abandon_in_flight(tmp_path, world)

    assert f"{ABANDON_REQUEST_TAG_PREFIX}{cut}" in _remote_tags(world.origin)


def test_re_running_a_finished_abandon_needs_no_request(tmp_path, world, never_shipped):
    """A re-run after the issue put failed must reach the issue put again.

    The first run's release put consumed the request, and the re-run binds
    the same version. It deletes nothing, so it stays a no-op.
    """
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    _request_abandon(world, cut)
    _put(
        _workspace(tmp_path, world.origin, version=cut),
        action="abandon",
        require_request=True,
    )
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{cut}" not in _remote_tags(world.origin)

    _, metadata = _put(
        _workspace(tmp_path, world.origin, version=cut),
        action="abandon",
        require_request=True,
    )

    assert metadata["abandoned_tag"] == "already-abandoned"


def test_a_look_alike_request_tag_is_not_a_request(tmp_path, world, never_shipped):
    """`git ls-remote` matches the end of a ref name; the check must not."""
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    look_alike = f"x/refs/tags/{ABANDON_REQUEST_TAG_PREFIX}{cut}"
    _git(world.dev, "tag", look_alike, "main")
    _git(world.dev, "push", "-q", "origin", look_alike)

    with pytest.raises(RuntimeError, match="no abandon-request/"):
        _abandon_in_flight(tmp_path, world)

    assert cut in _remote_tags(world.origin)
    assert _git(world.origin, "branch", "--list", f"releases/{cut}")


def test_a_rejected_branch_deletion_fails_the_abandon_and_keeps_the_request(
    tmp_path, world, never_shipped, mocker
):
    """Deletion is best-effort; the put must still notice the branch survived.

    Otherwise the issue put that follows closes the gate issue of a release
    that is still in flight, and the spent request cannot be retried.
    """
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))
    _request_abandon(world, cut)
    real_delete = concourse._delete_remote_ref

    def protected_branch(repo_path, ref, *, env):
        if ref != f"releases/{cut}":
            real_delete(repo_path, ref, env=env)

    protection = mocker.patch(
        "concourse._delete_remote_ref", side_effect=protected_branch
    )

    with pytest.raises(RuntimeError, match=f"refs/heads/releases/{cut}"):
        _abandon_in_flight(tmp_path, world)

    assert _git(world.origin, "branch", "--list", f"releases/{cut}")
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{cut}" in _remote_tags(world.origin)

    mocker.stop(protection)
    _, metadata = _abandon_in_flight(tmp_path, world)

    assert metadata["abandoned_tag"] == "deleted"
    assert not _git(world.origin, "branch", "--list", f"releases/{cut}")
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{cut}" not in _remote_tags(world.origin)


def test_a_partial_cut_with_an_abandon_pending_is_not_re_cut(
    tmp_path, world, never_shipped
):
    """A retried cut must not hand a queued abandon a release nobody named.

    A cut that pushed its branch but not its tag is normally cleared and cut
    again under the same number. If an abandon was requested for that number
    meanwhile, the fresh cut would be what the queued abandon cancels.
    """
    version = _check(world).version
    _git(world.dev, "push", "-q", "origin", f"main:refs/heads/releases/{version}")
    _request_abandon(world, version)

    with pytest.raises(RuntimeError, match="Refusing to re-cut"):
        _put(_workspace(tmp_path, world.origin, version=version))

    assert version not in _remote_tags(world.origin)

    _, metadata = _put(
        _workspace(tmp_path, world.origin, version=version),
        action="abandon",
        require_request=True,
    )

    assert metadata["abandoned_tag"] == "deleted"
    assert not _git(world.origin, "branch", "--list", f"releases/{version}")
    assert f"{ABANDON_REQUEST_TAG_PREFIX}{version}" not in _remote_tags(world.origin)
    assert f"{ABANDONED_TAG_PREFIX}{version}" in _remote_tags(world.origin)
    assert _check(world).version != version, "the number is retired"

    _, rerun = _put(
        _workspace(tmp_path, world.origin, version=version),
        action="abandon",
        require_request=True,
    )

    assert rerun["abandoned_tag"] == "already-abandoned"


def test_a_request_that_outlives_a_partial_cut_abandon_binds_nothing(
    tmp_path, world, never_shipped, mocker
):
    """Request deletion is best-effort, so a survivor must not bind a later cut."""
    version = _check(world).version
    _git(world.dev, "push", "-q", "origin", f"main:refs/heads/releases/{version}")
    _request_abandon(world, version)
    request = f"{ABANDON_REQUEST_TAG_PREFIX}{version}"
    real_delete = concourse._delete_remote_ref

    def protected_request(repo_path, ref, *, env):
        if ref != f"refs/tags/{request}":
            real_delete(repo_path, ref, env=env)

    mocker.patch("concourse._delete_remote_ref", side_effect=protected_request)
    _put(
        _workspace(tmp_path, world.origin, version=version),
        action="abandon",
        require_request=True,
    )
    assert request in _remote_tags(world.origin)

    following = _check(world).version
    assert following != version
    _put(_workspace(tmp_path, world.origin, version=following))

    with pytest.raises(RuntimeError, match=f"no abandon-request/{following} tag"):
        _abandon_in_flight(tmp_path, world)

    assert _git(world.origin, "branch", "--list", f"releases/{following}")


def test_a_look_alike_release_branch_is_not_in_flight(tmp_path, world, never_shipped):
    """`git ls-remote --heads` matches the end of a branch name too."""
    version = _check(world).version
    look_alike = f"x/refs/heads/releases/{version}"
    _git(world.dev, "push", "-q", "origin", f"main:refs/heads/{look_alike}")

    with pytest.raises(RuntimeError, match="it was never cut"):
        _put(_workspace(tmp_path, world.origin, version=version), action="abandon")

    assert _git(world.origin, "branch", "--list", look_alike)


@pytest.mark.parametrize(
    "output",
    [
        # A trailing non-breaking space, which str.strip() would remove.
        "0123abcd\trefs/tags/abandon-request/2026.1.1.1\u00a0\n",
        # A ref field after a Unicode line separator, which splitlines() splits on.
        "0123abcd\trefs/tags/x\u2028\trefs/tags/abandon-request/2026.1.1.1\n",
        "0123abcd\trefs/tags/x/refs/tags/abandon-request/2026.1.1.1\n",
        "",
    ],
)
def test_lists_ref_compares_the_ref_field_verbatim(output):
    assert not _lists_ref(output, "refs/tags/abandon-request/2026.1.1.1")


def test_lists_ref_finds_the_exact_ref():
    output = (
        "0123abcd\trefs/tags/x/refs/tags/abandon-request/2026.1.1.1\n"
        "4567cdef\trefs/tags/abandon-request/2026.1.1.1\n"
    )
    assert _lists_ref(output, "refs/tags/abandon-request/2026.1.1.1")


def test_a_look_alike_hotfix_request_does_not_stop_the_cut(
    tmp_path, world, in_production
):
    """Only the real request has to be gone; a look-alike is someone else's tag."""
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    look_alike = f"x/refs/tags/hotfix/{world.fix_sha}"
    _git(world.dev, "tag", look_alike, world.fix_sha)
    _git(world.dev, "push", "-q", "origin", look_alike)

    version, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert version.hotfix == world.fix_sha
    assert f"hotfix/{world.fix_sha}" not in _remote_tags(world.origin)


def test_without_require_request_no_request_is_needed(tmp_path, world, never_shipped):
    """Pipelines that do not opt in keep working until they do."""
    cut = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=cut))

    _put(_workspace(tmp_path, world.origin, version=cut), action="abandon")

    assert not _git(world.origin, "branch", "--list", f"releases/{cut}")


def test_a_shipped_release_that_keeps_its_tag_is_not_recorded(
    tmp_path, world, in_production
):
    """Its tag stays, and check already counts a tag that is there."""
    version = _check(world).version
    _put(_workspace(tmp_path, world.origin, version=version))
    _put(_workspace(tmp_path, world.origin, version=version), action="abandon")

    assert version in _remote_tags(world.origin)
    assert not any(
        tag.startswith(ABANDONED_TAG_PREFIX) for tag in _remote_tags(world.origin)
    )


def test_check_re_emits_the_semver_baseline_of_a_first_release(tmp_path, git_isolated):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    _commit(dev, "Initial", **{"version.txt": "0\n"})
    _git(dev, "tag", "v1.2.3")
    _commit(dev, "Work", **{"app.txt": "work\n"})
    _git(dev, "push", "-q", "origin", "main", "--tags")
    sources = _workspace(tmp_path, origin, version=CUT)
    resource = make_resource(uri=f"file://{origin}", semver_tag_fallback=True)
    created, _ = resource.publish_new_version(
        sources,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )
    assert created.since == "v1.2.3"

    assert resource.fetch_new_versions(None)[-2] == created


def test_check_does_not_mistake_a_cherry_pick_on_main_for_a_hotfix(tmp_path, world):
    """Only a pick made directly on production's commit is a hotfix."""
    _git(world.dev, "checkout", "-q", "-b", "elsewhere", world.prod_sha)
    picked = _commit(world.dev, "Fix elsewhere", **{"elsewhere.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "cherry-pick", "-x", picked)
    _git(world.dev, "push", "-q", "origin", "main")
    created, _ = _put(_workspace(tmp_path, world.origin, version=CUT))
    assert created.hotfix == ""

    assert _cuts(world)[-1] == created


def test_check_re_emits_a_hotfix_of_an_unfinished_release(
    tmp_path, git_isolated, in_production
):
    """Production's release never merged back, so the hotfix sits on its tag."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    cut = _commit(dev, "Initial", **{"app.txt": "broken\n", "version.txt": "0\n"})
    _git(dev, "tag", "-a", PROD, "-m", f"Release {PROD}", cut)
    fix = _commit(dev, "Fix the bug", **{"app.txt": "fixed\n"})
    _git(dev, "push", "-q", "origin", "main", "--tags")
    created, _ = _put(_workspace(tmp_path, origin), commit_hash=fix)
    assert _git(origin, "rev-parse", f"{created.head_sha}^") == cut

    cuts = make_resource(uri=f"file://{origin}").fetch_new_versions(None)[:-1]

    assert cuts[-1] == created


def test_check_re_emits_a_hotfix_of_a_merge_commit(tmp_path, world, in_production):
    _git(world.dev, "checkout", "-q", "-b", "fix-branch")
    _commit(world.dev, "Fix on a branch", **{"hotfix.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "merge", "-q", "--no-ff", "fix-branch", "-m", "Merge fix-branch")
    _git(world.dev, "push", "-q", "origin", "main")
    merge_sha = _git(world.dev, "rev-parse", "HEAD")
    created, _ = _put(_workspace(tmp_path, world.origin), commit_hash=merge_sha)
    assert created.hotfix == merge_sha

    assert _cuts(world)[-1] == created


def test_check_re_emits_the_cuts_before_the_latest(tmp_path, world):
    """If the latest cut's build failed, the deploy jobs need the one before."""
    first, _ = _put(_workspace(tmp_path, world.origin, version=CUT))
    _put(_workspace(tmp_path, world.origin, version=CUT), action="finish")
    _commit(world.dev, "Later work", **{"later.txt": "later\n"})
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "push", "-q", "origin", "main")
    second, _ = _put(_workspace(tmp_path, world.origin, version="2026.9.10.3"))

    cuts = _cuts(world)

    assert [cut.version for cut in cuts] == [PROD, CUT, "2026.9.10.3"]
    assert cuts[1:] == [first, second]


def test_check_re_emits_only_the_newest_cuts(tmp_path, world):
    for n in range(2, 5):
        _git(world.dev, "tag", "-a", f"2026.9.10.{n}", "-m", "r", "main")
    _git(world.dev, "push", "-q", "origin", "--tags")

    assert [cut.version for cut in _cuts(world)] == [
        "2026.9.10.2",
        "2026.9.10.3",
        "2026.9.10.4",
    ]


def test_check_does_not_mistake_a_pick_on_an_unfinished_release_for_a_hotfix(
    tmp_path, world, mocker
):
    """A pick landed on main right on top of a release that shipped but never finished.

    Its parent is that release's tag, exactly where a hotfix would sit, but it
    is on main's first-parent line, where a hotfix never is.
    """
    mocker.patch.object(ReleaseResource, "_reached_production", return_value=True)
    _put(_workspace(tmp_path, world.origin, version=CUT))
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "elsewhere", world.prod_sha)
    picked = _commit(world.dev, "Fix elsewhere", **{"elsewhere.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "cherry-pick", "-x", picked)
    assert _git(world.dev, "rev-parse", "HEAD^") == _git(
        world.origin, "rev-list", "-n1", CUT
    )
    _git(world.dev, "push", "-q", "origin", "main")
    created, _ = _put(_workspace(tmp_path, world.origin, version="2026.9.10.3"))
    assert created.hotfix == ""

    assert _cuts(world)[-1] == created


def test_check_does_not_mistake_a_pick_past_the_shallow_clone_for_a_hotfix(
    tmp_path, world, mocker
):
    """The same pick, but main has moved past it by more than the clone's depth.

    The truncated first-parent line no longer reaches it, which proves
    nothing; the clone has to be deepened until it does.
    """
    mocker.patch.object(ReleaseResource, "_reached_production", return_value=True)
    _put(_workspace(tmp_path, world.origin, version=CUT))
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "elsewhere", world.prod_sha)
    picked = _commit(world.dev, "Fix elsewhere", **{"elsewhere.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "cherry-pick", "-x", picked)
    _git(world.dev, "push", "-q", "origin", "main")
    created, _ = _put(_workspace(tmp_path, world.origin, version="2026.9.10.3"))
    assert created.hotfix == ""
    for n in range(5):
        _commit(world.dev, f"Later {n}", **{"later.txt": f"{n}\n"})
    _git(world.dev, "push", "-q", "origin", "main")

    assert _cuts(world, clone_depth=3)[-1] == created


def test_check_finds_a_hotfix_past_the_shallow_clone(tmp_path, world, in_production):
    """Main has moved far past where the hotfix merged back in."""
    created, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    for n in range(5):
        _commit(world.dev, f"Later {n}", **{"later.txt": f"{n}\n"})
    _git(world.dev, "push", "-q", "origin", "main")

    assert _cuts(world, clone_depth=3)[-1] == created


def test_create_emits_exactly_the_fields_check_rebuilds(tmp_path, world):
    """A new field changes every digest, and the next image rebuild strands again.

    Adding one is fine, but it has to be rebuildable from the tags, and the
    rebuild in ReleaseResource._cut has to set it.
    """
    created, _ = _put(_workspace(tmp_path, world.origin, version=CUT))

    assert set(created.to_flat_dict()) == {
        "version",
        "head_sha",
        "since",
        "commit_count",
        "authors",
        "in_flight",
        "hotfix",
    }


def test_check_offers_one_version_before_any_release(tmp_path, git_isolated):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    _commit(dev, "Initial", **{"app.txt": "work\n"})
    _git(dev, "push", "-q", "origin", "main")

    versions = make_resource(uri=f"file://{origin}").fetch_new_versions(None)

    assert len(versions) == 1
    assert versions[0].in_flight == ""


def test_check_ignores_a_hotfix_tag_that_is_not_a_full_sha(world):
    """Create deletes a request by its full-SHA name, so it could never consume this."""
    _request_hotfix(world, world.fix_sha[:7], world.fix_sha)

    version = _check(world)

    assert version.hotfix == ""
    assert version.head_sha == _git(world.origin, "rev-parse", "main")


def test_in_lists_only_the_hotfix_commit(tmp_path, world):
    """Unreleased work between production and the fix is not in the hotfix."""
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock()
    )

    assert (dest / "hotfix").read_text() == world.fix_sha
    commits = json.loads((dest / "commits.json").read_text())
    assert [c["sha"] for c in commits] == [world.fix_sha]


def _merge_pull_request(world: _World) -> tuple[str, list[str]]:
    """Merge Alice's two-commit PR into main with Bob's merge commit, as GitHub does."""
    _git(world.dev, "checkout", "-q", "-b", "feat")
    branch_shas = []
    for name, message in (("one.txt", "feat: part one"), ("two.txt", "feat: part two")):
        (world.dev / name).write_text(f"{message}\n")
        _git(world.dev, "add", "-A")
        _git(
            world.dev,
            "commit",
            "-q",
            "--author",
            "Alice <alice@example.com>",
            "-m",
            message,
        )
        branch_shas.append(_git(world.dev, "rev-parse", "HEAD"))
    _git(world.dev, "checkout", "-q", "main")
    _git(
        world.dev,
        "-c",
        "user.name=Bob",
        "-c",
        "user.email=bob@example.com",
        "merge",
        "-q",
        "--no-ff",
        "feat",
        "-m",
        "Merge pull request #7 from mitodl/feat\n\nfeat: the feature",
    )
    _git(world.dev, "push", "-q", "origin", "main")
    return _git(world.dev, "rev-parse", "HEAD"), branch_shas


def _enrich_all_to_pr_7(commits, _token, _repository):
    """Stand in for GitHub, which resolves the merge and what it merged to #7."""
    for commit in commits:
        if commit["message"].startswith(("Merge pull request #7", "feat: part")):
            commit["pr_number"] = 7
            commit["pr_title"] = "feat: the feature"
    return commits


def test_in_lists_a_merged_pr_once_not_once_per_commit(tmp_path, world, mocker):
    """Each merged commit enriches to the same PR, so each was another item."""
    mocker.patch("concourse._enrich_with_github", side_effect=_enrich_all_to_pr_7)
    # The token enrichment needs would otherwise send a real production lookup.
    mocker.patch.object(
        ReleaseResource, "_production_status", return_value=("", "unknown")
    )
    merge_sha, branch_shas = _merge_pull_request(world)
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(
        uri=f"file://{world.origin}", access_token="t", repository="mitodl/my-app"
    ).download_version(version, dest, MagicMock())

    commits = json.loads((dest / "commits.json").read_text())
    shas = [c["sha"] for c in commits]
    assert merge_sha in shas
    assert not set(branch_shas) & set(shas)
    assert world.fix_sha in shas, "commits made on main are still listed"
    checklist = (dest / "checklist.md").read_text()
    assert checklist.count("(#7)") == 1


def test_a_merged_pr_is_credited_to_its_author_not_its_merger(tmp_path, world):
    """The checklist asks the author to sign off, and Bob only clicked merge."""
    merge_sha, _ = _merge_pull_request(world)
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock()
    )

    commits = json.loads((dest / "commits.json").read_text())
    merge = next(c for c in commits if c["sha"] == merge_sha)
    assert merge["author"] == "alice@example.com"
    assert merge["author_name"] == "Alice"
    assert "### Bob" not in (dest / "checklist.md").read_text()


def test_create_lists_a_merged_pr_once(world):
    """The cut's commit list (changelog) follows the same first-parent rule."""
    merge_sha, branch_shas = _merge_pull_request(world)

    commits = make_resource()._collect_commits_range(
        world.dev, PROD, "main", env=dict(os.environ)
    )

    shas = [c["sha"] for c in commits]
    assert shas[0] == merge_sha
    assert not set(branch_shas) & set(shas)
    assert commits[0]["author"] == "alice@example.com"


def test_a_merge_at_a_shallow_clone_boundary_keeps_its_merger(tmp_path, world):
    """Its parents are past the depth, so there is no branch tip to credit."""
    merge_sha, _ = _merge_pull_request(world)
    shallow = tmp_path / "shallow"
    _git(
        tmp_path, "clone", "-q", "--depth", "1", f"file://{world.origin}", str(shallow)
    )

    commits = _first_parent_commits(shallow, merge_sha, env=dict(os.environ))

    assert [(c["sha"], c["author"]) for c in commits] == [
        (merge_sha, "bob@example.com")
    ]


def test_in_writes_an_empty_hotfix_file_for_a_normal_release(tmp_path, world):
    """The pipeline load_vars this file on every release, so it must exist."""
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock()
    )

    assert (dest / "hotfix").read_text() == ""


def test_in_writes_an_empty_production_version_when_unknown(tmp_path, world):
    """The file always exists, so a load_var of it never fails on absence."""
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock()
    )

    assert (dest / "production_version").read_text() == ""
    assert (dest / "production_state").read_text() == "unknown"


def test_in_accepts_a_cache_bust_param(tmp_path, world):
    """Concourse passes get params as keyword arguments; an unknown one fails.

    The param exists so a get that needs production state current can differ
    from the cached one on every build.
    """
    version = _check(world)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        version, dest, MagicMock(), cache_bust="1760000000000000000"
    )

    assert (dest / "version").read_text() == version.version


def test_hotfix_consumes_its_request(tmp_path, world, in_production):
    _request_hotfix(world, world.fix_sha, world.fix_sha)

    version, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert f"hotfix/{world.fix_sha}" not in _remote_tags(world.origin)
    assert version.hotfix == world.fix_sha


def test_a_refused_hotfix_still_consumes_its_request(tmp_path, world, in_production):
    """Otherwise every later check would offer the refused hotfix again."""
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    _git(world.dev, "push", "-q", "origin", "main:refs/heads/releases/2026.9.9.1")

    with pytest.raises(RuntimeError, match="is in flight"):
        _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert f"hotfix/{world.fix_sha}" not in _remote_tags(world.origin)


def test_hotfix_stops_when_its_request_cannot_be_deleted(
    tmp_path, world, in_production
):
    """A request that survives would be offered again by every later check."""
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    hook = world.origin / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "while read -r _old _new ref; do\n"
        '  case "$ref" in refs/tags/hotfix/*) echo protected >&2; exit 1;; esac\n'
        "done\n"
    )
    hook.chmod(0o755)

    with pytest.raises(RuntimeError, match="Could not delete the hotfix request"):
        _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert f"hotfix/{world.fix_sha}" in _remote_tags(world.origin)
    assert not _git(world.origin, "branch", "--list", f"releases/{HOTFIX}")


def _release_branch_listed_run(cmd: list[str], **_kwargs: Any) -> str:
    """Stand in for _run: `ls-remote` lists the ref it was asked for, else a SHA."""
    sha = "mergesha1" * 5
    if cmd[:2] == ["git", "ls-remote"]:
        return f"{sha}\t{cmd[-1]}\n"
    return sha


@patch("concourse._run")
def test_publish_new_version_finish(mock_run, tmp_path):
    """Finish action: merges release branch into the configured branch."""
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    mock_run.side_effect = _release_branch_listed_run

    resource = make_resource()
    returned_version, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="finish",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert returned_version.version == version_str
    assert metadata["action"] == "finish"

    all_cmds = [c.args[0] for c in mock_run.call_args_list]

    merge_cmds = [c for c in all_cmds if "merge" in c]
    assert merge_cmds, "Expected a git merge call"
    merge_cmd = merge_cmds[0]
    assert f"origin/releases/{version_str}" in merge_cmd
    assert "--no-ff" in merge_cmd

    push_cmds = [c for c in all_cmds if "push" in c]
    assert push_cmds, "Expected a git push call"
    # Push should target the configured branch (main by default)
    assert any("main" in " ".join(c) for c in push_cmds), (
        "Push should target the configured branch"
    )
    # Release branch must be deleted so check stops seeing a release in flight
    delete_cmds = [c for c in push_cmds if "--delete" in c]
    assert any(f"releases/{version_str}" in " ".join(c) for c in delete_cmds), (
        "Finish must delete the release branch from the remote"
    )

    # The release branch fetch must use an explicit refspec so
    # refs/remotes/origin/releases/<version> exists locally regardless of the
    # checkout's pre-existing remote.origin.fetch config -- a plain branch-name
    # fetch silently lands in FETCH_HEAD with no ref to merge against when the
    # branch was never part of that config (concourse/concourse-release-resource
    # production incident: "not something we can merge" on origin/releases/...).
    fetch_cmds = [c for c in all_cmds if "fetch" in c]
    assert fetch_cmds, "Expected a git fetch call"
    fetch_cmd = fetch_cmds[0]
    assert (
        f"+refs/heads/releases/{version_str}:refs/remotes/origin/releases/{version_str}"
        in fetch_cmd
    ), "Release branch fetch must use an explicit refspec, not a plain branch name"


@patch("concourse._run")
def test_publish_new_version_finish_uses_configured_branch(mock_run, tmp_path):
    """Finish respects the source-level branch setting, not always 'main'."""
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text("2026.4.14.1")
    (tmp_path / "app-source").mkdir()

    mock_run.side_effect = _release_branch_listed_run

    resource = make_resource(branch="develop")
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="finish",
        repo_dir="app-source",
        version_file="release/version",
    )

    all_cmds = [c.args[0] for c in mock_run.call_args_list]
    push_cmds = [c for c in all_cmds if "push" in c]
    assert any("develop" in " ".join(c) for c in push_cmds), (
        "Push should target the configured branch 'develop'"
    )


# ---------------------------------------------------------------------------
# Changelog integration in out (create)
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_create_writes_cumulative_changelog(mock_run, tmp_path):
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)

    app_dir = tmp_path / "app-source"
    app_dir.mkdir()
    changelog_path = app_dir / "CHANGELOG.md"

    def fake_run(cmd, **kw):
        if "status" in cmd:
            return ""
        if "tag" in cmd and "--list" in cmd:
            return ""
        if "log" in cmd:
            return ""
        if "rev-parse" in cmd:
            return "sha1234" * 7
        if "diff" in cmd and "--cached" in cmd:
            return ""  # nothing staged yet for changelog check
        return ""

    mock_run.side_effect = fake_run

    resource = make_resource(
        changelog_style="cumulative", changelog_file="CHANGELOG.md"
    )
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert changelog_path.exists(), "CHANGELOG.md should be created"
    content = changelog_path.read_text()
    assert f"## [{version_str}]" in content
    assert "Keep a Changelog" in content


@patch("concourse._run")
def test_create_writes_per_release_changelog(mock_run, tmp_path):
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)

    app_dir = tmp_path / "app-source"
    app_dir.mkdir()

    def fake_run(cmd, **kw):
        if "status" in cmd:
            return ""
        if "tag" in cmd and "--list" in cmd:
            return ""
        if "log" in cmd:
            return ""
        if "rev-parse" in cmd:
            return "sha1234" * 7
        return ""

    mock_run.side_effect = fake_run

    resource = make_resource(changelog_style="per_release", changelog_dir="releases")
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    release_file = app_dir / "releases" / f"RELEASE_{version_str}.md"
    assert release_file.exists(), f"Expected {release_file}"
    assert f"## [{version_str}]" in release_file.read_text()


# ---------------------------------------------------------------------------
# _get_in_flight_release_version
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_get_in_flight_release_version_none_when_no_branches(mock_run, tmp_path):
    """Returns None when git branch -r lists no releases/ branches."""
    mock_run.return_value = ""
    result = _get_in_flight_release_version(tmp_path, env={})
    assert result is None


@patch("concourse._run")
def test_get_in_flight_release_version_returns_latest(mock_run, tmp_path):
    """Returns the most recent date-format version when multiple branches exist."""
    mock_run.return_value = (
        "aaa\trefs/heads/releases/2026.4.10.1\nbbb\trefs/heads/releases/2026.4.14.1\n"
    )
    result = _get_in_flight_release_version(tmp_path, env={})
    assert result == "2026.4.14.1"


@patch("concourse._run")
def test_get_in_flight_release_version_ignores_non_date_branches(mock_run, tmp_path):
    """Non date-format branch names under releases/ are ignored."""
    mock_run.return_value = (
        "aaa\trefs/heads/releases/my-feature\nbbb\trefs/heads/releases/2026.4.14.1\n"
    )
    result = _get_in_flight_release_version(tmp_path, env={})
    assert result == "2026.4.14.1"


@patch("concourse._run")
def test_get_in_flight_release_version_asks_the_remote(mock_run, tmp_path):
    """Detection must query the remote, not local origin/* tracking refs.

    An ``out`` step's workspace checkout is produced by the ``git`` resource
    and only tracks the configured branch, so ``git branch -r`` would report
    no in-flight release there no matter how many exist on the remote.
    """
    mock_run.return_value = ""
    _get_in_flight_release_version(tmp_path, env={})
    cmd = mock_run.call_args.args[0]
    assert cmd[:2] == ["git", "ls-remote"]
    assert "refs/heads/releases/*" in cmd


# ---------------------------------------------------------------------------
# fetch_new_versions — in-flight releases are reported, not obeyed
# ---------------------------------------------------------------------------


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_advances_past_an_in_flight_release(
    mock_tmpdir, mock_run, tmp_path
):
    """An unfinished release must never freeze check.

    Pinning check to the in-flight version meant one failed `action=finish`
    stopped the resource from ever reporting a new version or new commits
    again -- silently, for as long as the abandoned `releases/X` branch sat on
    the remote. Check now advances and reports the in-flight release instead,
    leaving it to `action=create` to supersede it.
    """
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    new_head_sha = "newcommit1" * 4  # commit pushed to main after the cut

    mock_run.side_effect = _check_git_stub(
        tags=["2026.4.10.1", "2026.4.14.1"],
        head_sha=new_head_sha,
        in_flight=["2026.4.14.1"],
        logs={
            f"2026.4.14.1..{new_head_sha}": _log(
                ("dev@example.com", "feat: landed while the release was stuck")
            )
        },
    )
    resource = make_resource()

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    v = versions[0]
    assert v.version == "2026.4.14.2"
    assert v.head_sha == new_head_sha
    assert v.since == "2026.4.14.1"
    assert v.commit_count == "1"
    assert v.in_flight == "2026.4.14.1"


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_clears_in_flight_after_branch_deleted(
    mock_tmpdir, mock_run, tmp_path
):
    """Once the release branch is gone, nothing is in flight."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "newcommit1" * 4

    mock_run.side_effect = _check_git_stub(
        tags=["2026.4.14.1"],
        head_sha=head_sha,
        logs={
            f"2026.4.14.1..{head_sha}": _log(
                ("dev@example.com", "feat: a thing"),
                ("alice@example.com", "fix: another"),
            )
        },
    )
    resource = make_resource()

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    assert versions[0].version == "2026.4.14.2"
    assert versions[0].head_sha == head_sha
    assert versions[0].in_flight == ""


@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_fetch_new_versions_ignores_its_own_release_commits(
    mock_tmpdir, mock_run, tmp_path
):
    """A finished release must not read as two commits waiting to be released.

    `finish` lands "Release X" and "Merge releases/X" on the tracked branch,
    on top of a tag planted on the pre-bump HEAD -- so `<tag>..origin/main` is
    never empty once a release completes.
    """
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    head_sha = "mergecommit" * 4

    mock_run.side_effect = _check_git_stub(
        tags=["2026.4.10.1", "2026.4.14.1"],
        head_sha=head_sha,
        logs={
            f"2026.4.14.1..{head_sha}": _log(
                ("ci@example.com", "Merge releases/2026.4.14.1"),
                ("ci@example.com", "Release 2026.4.14.1"),
            ),
            f"2026.4.10.1..{head_sha}": _log(("dev@example.com", "feat: real work")),
        },
    )
    resource = make_resource()

    with patch("concourse.datetime") as mock_dt:
        mock_dt.now.return_value.date.return_value = datetime(
            2026, 4, 14, tzinfo=UTC
        ).date()
        versions = resource.fetch_new_versions(None)

    assert len(versions) == 1
    # Still the released version -- not 2026.4.14.2 containing its own bookkeeping.
    assert versions[0].version == "2026.4.14.1"
    assert versions[0].commit_count == "1"


# ---------------------------------------------------------------------------
# publish_new_version — action=abandon
# ---------------------------------------------------------------------------


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon(mock_run, _mock_reached, tmp_path):
    """Abandon deletes the release branch and tag from the remote."""
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(version_str, calls, in_flight=True)

    returned_version, metadata = _abandon_a_release(
        make_resource(), tmp_path, version_str
    )

    assert returned_version.version == version_str
    assert metadata["action"] == "abandon"
    assert returned_version.head_sha == "mainshaa1" * 5

    push_cmds = [c for c in calls if "push" in c and "--delete" in c]
    deleted_refs = {" ".join(c) for c in push_cmds}
    assert any(f"releases/{version_str}" in r for r in deleted_refs), (
        "Abandon must delete the releases/ branch"
    )
    assert any(f"refs/tags/{version_str}" in r for r in deleted_refs), (
        "Abandon must delete the version tag"
    )


def _ls_remote_stub(version_str: str, calls: list[list[str]], *, refs: set[str]):
    """Build an `_run` side effect for a remote listing exactly *refs*."""

    def track_run(cmd, **kw):
        calls.append(list(cmd))
        if "ls-remote" in cmd:
            ref = cmd[-1]
            return f"{'a' * 40}\t{ref}\n" if ref in refs else ""
        if "rev-parse" in cmd:
            return "mainshaa1" * 5
        return ""

    return track_run


@patch("concourse._run")
def test_publish_new_version_abandon_idempotent(mock_run, tmp_path):
    """Abandoning an already-abandoned release is a no-op that touches nothing."""
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _ls_remote_stub(
        version_str, calls, refs={f"refs/tags/{ABANDONED_TAG_PREFIX}{version_str}"}
    )

    returned_version, metadata = _abandon_a_release(
        make_resource(), tmp_path, version_str
    )

    assert returned_version.version == version_str
    assert metadata["action"] == "abandon"
    # Nothing was deleted on this run, so the metadata must not say so.
    assert metadata["abandoned_tag"] == "already-abandoned"
    assert not [c for c in calls if "push" in c]


@patch("concourse._run")
def test_publish_new_version_abandon_refuses_a_version_never_cut(mock_run, tmp_path):
    """No branch, no tag and no record of an abandon: there is nothing to cancel.

    This is the version an abandon job binds when check has moved past the
    in-flight release to the next one. Passing it quietly left the real
    release, and its gate issue, in place behind a green build.
    """
    version_str = "2026.4.14.2"
    calls: list[list[str]] = []
    mock_run.side_effect = _ls_remote_stub(version_str, calls, refs=set())

    with pytest.raises(RuntimeError, match="it was never cut"):
        _abandon_a_release(make_resource(), tmp_path, version_str)

    assert not [c for c in calls if "push" in c]


@patch("concourse._run")
def test_publish_new_version_abandon_refuses_an_empty_version(mock_run, tmp_path):
    """An empty in_flight file means nothing is in flight."""
    calls: list[list[str]] = []
    mock_run.side_effect = _ls_remote_stub("", calls, refs=set())

    with pytest.raises(RuntimeError, match="nothing to cancel"):
        _abandon_a_release(make_resource(), tmp_path, "")

    assert not [c for c in calls if "push" in c]


@patch("concourse._run")
def test_publish_new_version_abandon_refuses_a_finished_release(mock_run, tmp_path):
    """Abandon refuses a version whose branch is gone but whose tag remains.

    An abandon job binds whatever version of the resource is latest, and after
    `action=finish` publishes one that is a release live in production.
    Deleting its tag would strand what production runs, and the best-effort
    deletes would report success while doing it.
    """
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    calls: list[list[str]] = []

    def track_run(cmd, **kw):
        calls.append(list(cmd))
        if "ls-remote" in cmd and "--heads" in cmd:
            return ""  # releases/<version> deleted by action=finish
        if "ls-remote" in cmd and "--tags" in cmd:
            return f"tagsha0011{'0' * 30}\trefs/tags/{version_str}\n"
        if "rev-parse" in cmd:
            return "mainshaa1" * 5
        return ""

    mock_run.side_effect = track_run

    resource = make_resource()
    with pytest.raises(RuntimeError, match="not in flight"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="abandon",
            repo_dir="app-source",
            version_file="release/version",
        )

    assert not [c for c in calls if "push" in c and "--delete" in c], (
        "Nothing may be deleted once the refusal fires"
    )


def _abandon_run_stub(
    version_str: str,
    calls: list[list[str]],
    *,
    in_flight: bool,
    tag_delete_fails: bool = False,
    tombstone_push_fails: bool = False,
):
    """Build an `_run` side effect for an abandon of *version_str*.

    Models the remote: `in_flight` controls whether `releases/<version>` is
    listed to begin with, the tag always is, and a ref stops being listed once
    its deletion has been pushed.  That last part is what lets the ordering
    and half-done cases be told apart at all.

    With *tag_delete_fails* the tag's deletion push raises and the tag stays
    on the remote, which is the case that must not go on to delete the branch.
    With *tombstone_push_fails* the push recording the abandoned version raises.
    """
    branch_line = f"brnchsha01{'0' * 30}\trefs/heads/releases/{version_str}\n"
    tag_line = f"tagsha0011{'0' * 30}\trefs/tags/{version_str}\n"
    tombstone = f"refs/tags/{ABANDONED_TAG_PREFIX}{version_str}"
    deleted: set[str] = set()
    pushed: set[str] = set()

    def track_run(cmd, **kw):  # noqa: PLR0911
        calls.append(list(cmd))
        if "push" in cmd and "--delete" not in cmd and cmd[-1].endswith(tombstone):
            if tombstone_push_fails:
                raise subprocess.CalledProcessError(1, cmd, "", "remote rejected")
            pushed.add(tombstone)
            return ""
        if "ls-remote" in cmd and cmd[-1] == tombstone:
            return f"tombsha001{'0' * 30}\t{tombstone}\n" if tombstone in pushed else ""
        if "push" in cmd and "--delete" in cmd:
            ref = cmd[-1]
            if tag_delete_fails and ref.startswith("refs/tags/"):
                raise subprocess.CalledProcessError(1, cmd, "", "remote rejected")
            deleted.add(ref)
            return ""
        if "ls-remote" in cmd and "--heads" in cmd:
            gone = f"releases/{version_str}" in deleted
            return "" if (not in_flight or gone) else branch_line
        if "ls-remote" in cmd and "--tags" in cmd:
            return "" if f"refs/tags/{version_str}" in deleted else tag_line
        if "rev-parse" in cmd:
            return "mainshaa1" * 5
        return ""

    return track_run


def _abandon_a_release(resource, tmp_path, version_str):
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir(exist_ok=True)
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir(exist_ok=True)
    return resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="abandon",
        repo_dir="app-source",
        version_file="release/version",
    )


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon_deletes_both_refs_when_not_shipped(
    mock_run, _mock_reached, tmp_path
):
    """An in-flight release that never shipped loses its branch and its tag."""
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(version_str, calls, in_flight=True)

    _version, metadata = _abandon_a_release(make_resource(), tmp_path, version_str)

    deleted_refs = {" ".join(c) for c in calls if "push" in c and "--delete" in c}
    assert any(f"releases/{version_str}" in r for r in deleted_refs)
    assert any(f"refs/tags/{version_str}" in r for r in deleted_refs)
    assert metadata["abandoned_tag"] == "deleted"


@patch("concourse.ReleaseResource._reached_production", return_value=True)
@patch("concourse._run")
def test_publish_new_version_abandon_keeps_the_tag_of_a_shipped_release(
    mock_run, _mock_reached, tmp_path
):
    """A release that shipped but never finished keeps its tag.

    Its production deploy succeeded and only `action: finish` failed, so it is
    still in flight and the branch goes, but the tag is what production runs
    from -- exactly how `_supersede_in_flight_release` treats the same state.
    """
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(version_str, calls, in_flight=True)

    _version, metadata = _abandon_a_release(make_resource(), tmp_path, version_str)

    deleted_refs = {" ".join(c) for c in calls if "push" in c and "--delete" in c}
    assert any(f"releases/{version_str}" in r for r in deleted_refs)
    assert not any(f"refs/tags/{version_str}" in r for r in deleted_refs), (
        "The tag of a release that reached production must survive the abandon"
    )
    assert metadata["abandoned_tag"] == "kept"


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon_deletes_the_tag_before_the_branch(
    mock_run, _mock_reached, tmp_path
):
    """Tag first, so a half-done abandon leaves the retryable state behind.

    Both pushes are best-effort, so either can be the one that fails.  If the
    branch went first and the tag delete failed, the leftover state would be
    the one the guard refuses, and the abandon could never be retried.
    """
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(version_str, calls, in_flight=True)

    _abandon_a_release(make_resource(), tmp_path, version_str)

    deletes = [" ".join(c) for c in calls if "push" in c and "--delete" in c]
    assert f"refs/tags/{version_str}" in deletes[0]
    assert f"releases/{version_str}" in deletes[1]


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon_keeps_the_branch_when_the_tag_survives(
    mock_run, _mock_reached, tmp_path
):
    """A tag deletion that fails must not be followed by a branch deletion.

    Deleting a ref is best-effort so an already-absent one is not an error,
    which on its own would let the branch go while the tag stayed -- the one
    state `abandon` refuses, and one no retry could clear.
    """
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(
        version_str, calls, in_flight=True, tag_delete_fails=True
    )

    with pytest.raises(RuntimeError, match="left in place"):
        _abandon_a_release(make_resource(), tmp_path, version_str)

    deletes = [" ".join(c) for c in calls if "push" in c and "--delete" in c]
    assert not any(f"releases/{version_str}" in d for d in deletes), (
        "The branch must survive a tag deletion that did not take"
    )


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon_records_the_version_before_deleting(
    mock_run, _mock_reached, tmp_path
):
    """The record goes first, so a half-done abandon never frees the number."""
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(version_str, calls, in_flight=True)

    _abandon_a_release(make_resource(), tmp_path, version_str)

    pushes = [" ".join(c) for c in calls if "push" in c]
    assert pushes[0].endswith(f":refs/tags/{ABANDONED_TAG_PREFIX}{version_str}")
    assert "--delete" in pushes[1]


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_publish_new_version_abandon_deletes_nothing_when_the_record_fails(
    mock_run, _mock_reached, tmp_path
):
    """Both refs stay, so the release is still in flight and the abandon retryable."""
    version_str = "2026.4.14.1"
    calls: list[list[str]] = []
    mock_run.side_effect = _abandon_run_stub(
        version_str, calls, in_flight=True, tombstone_push_fails=True
    )

    with pytest.raises(subprocess.CalledProcessError):
        _abandon_a_release(make_resource(), tmp_path, version_str)

    assert not [c for c in calls if "push" in c and "--delete" in c]


@patch("concourse._run")
def test_publish_new_version_invalid_action_includes_abandon(mock_run, tmp_path):
    """Error message for invalid action mentions all three valid actions."""
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text("2026.4.14.1")

    resource = make_resource()
    with pytest.raises(ValueError, match="abandon"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="deploy",  # type: ignore[arg-type]
            repo_dir="app-source",
            version_file="release/version",
        )


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_github_token_defaults_to_static_access_token():
    resource = make_resource(access_token="static-tok")
    assert resource.github_token == "static-tok"


def test_github_token_is_none_when_unauthenticated():
    assert make_resource().github_token is None


@patch("concourse.GithubIntegration")
@patch("concourse.Auth")
def test_github_token_mints_installation_token(mock_auth, mock_integration):
    mock_integration.return_value.get_access_token.return_value.token = "ghs_minted"

    resource = make_resource(
        auth_method="app",
        access_token=None,
        app_id="810341",
        app_installation_id="46690837",
        private_ssh_key="-----BEGIN RSA PRIVATE KEY-----",
    )

    assert resource.github_token == "ghs_minted"
    mock_auth.AppAuth.assert_called_once_with(
        "810341", "-----BEGIN RSA PRIVATE KEY-----"
    )
    # Concourse source values arrive as strings; PyGithub asserts an int here.
    mock_integration.return_value.get_access_token.assert_called_once_with(46690837)


@patch("concourse.GithubIntegration")
@patch("concourse.Auth")
def test_installation_token_is_minted_once_and_cached(mock_auth, mock_integration):
    """Repeated use within one invocation must not burn extra API calls."""
    mock_integration.return_value.get_access_token.return_value.token = "ghs_minted"

    resource = make_resource(
        auth_method="app",
        app_id="810341",
        app_installation_id="46690837",
        private_ssh_key="key",
    )
    tokens = {resource.github_token for _ in range(3)}

    assert tokens == {"ghs_minted"}
    assert mock_integration.return_value.get_access_token.call_count == 1


@patch("concourse.GithubIntegration")
@patch("concourse.Auth")
def test_app_auth_ignores_stale_access_token(mock_auth, mock_integration):
    """An access_token left in source must not shadow app auth."""
    mock_integration.return_value.get_access_token.return_value.token = "ghs_minted"

    resource = make_resource(
        auth_method="app",
        access_token="expired-pat",
        app_id="810341",
        app_installation_id="46690837",
        private_ssh_key="key",
    )

    assert resource.github_token == "ghs_minted"


# ---------------------------------------------------------------------------
# _authed_uri
# ---------------------------------------------------------------------------


def test_authed_uri_embeds_token_for_https():
    assert (
        _authed_uri("https://github.com/mitodl/my-app.git", "tok")
        == "https://x-access-token:tok@github.com/mitodl/my-app.git"
    )


def test_authed_uri_replaces_existing_credentials():
    assert (
        _authed_uri("https://x-access-token:old@github.com/mitodl/my-app.git", "new")
        == "https://x-access-token:new@github.com/mitodl/my-app.git"
    )


def test_authed_uri_preserves_non_default_port():
    assert (
        _authed_uri("https://github.example.com:8443/mitodl/my-app.git", "tok")
        == "https://x-access-token:tok@github.example.com:8443/mitodl/my-app.git"
    )


@pytest.mark.parametrize(
    ("uri", "token"),
    [
        ("git@github.com:mitodl/my-app.git", "tok"),  # SSH remote
        ("ssh://git@github.com/mitodl/my-app.git", "tok"),  # SSH remote
        ("https://github.com/mitodl/my-app.git", None),  # no token
        ("https://github.com/mitodl/my-app.git", ""),  # no token
    ],
)
def test_authed_uri_returns_uri_unchanged(uri, token):
    assert _authed_uri(uri, token) == uri


# ---------------------------------------------------------------------------
# Token plumbing into git operations
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_clone_embeds_token_and_redacts_it(mock_run):
    _clone(
        "https://github.com/mitodl/my-app.git",
        Path("/tmp/repo"),  # noqa: S108
        env={},
        access_token="tok",
    )

    clone_cmd = mock_run.call_args_list[0]
    authed = "https://x-access-token:tok@github.com/mitodl/my-app.git"
    assert authed in clone_cmd.args[0]
    assert clone_cmd.kwargs["redact"] == "tok"


@patch("concourse.subprocess.run")
def test_run_redacts_the_token_from_the_raised_cmd(mock_subprocess_run):
    """CalledProcessError stringifies cmd, so an authed URL would leak there."""
    mock_subprocess_run.return_value = MagicMock(
        returncode=128, stdout="", stderr="fatal: repository not found"
    )
    secret = "ghs_installationtoken"
    authed = f"https://x-access-token:{secret}@github.com/mitodl/my-app.git"

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _run(["git", "clone", authed, "/tmp/repo"], redact=secret)  # noqa: S108

    assert secret not in str(excinfo.value)
    assert "x-access-token:***@github.com" in excinfo.value.cmd[2]


@patch("concourse.subprocess.run")
def test_run_leaves_cmd_alone_without_redact(mock_subprocess_run):
    mock_subprocess_run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _run(["git", "status"])

    assert excinfo.value.cmd == ["git", "status"]


@patch("concourse._run")
def test_clone_leaves_ssh_uri_alone(mock_run):
    _clone(
        "git@github.com:mitodl/my-app.git",
        Path("/tmp/repo"),  # noqa: S108
        env={},
        access_token="tok",
    )

    assert "git@github.com:mitodl/my-app.git" in mock_run.call_args_list[0].args[0]


@patch("concourse.GithubIntegration")
@patch("concourse.Auth")
@patch("concourse._run")
@patch("concourse.tempfile.TemporaryDirectory")
def test_check_clones_with_installation_token(
    mock_tmpdir, mock_run, mock_auth, mock_integration, tmp_path
):
    """App auth must reach the clone, so a private repo is readable without SSH."""
    mock_tmpdir.return_value.__enter__.return_value = str(tmp_path)
    mock_integration.return_value.get_access_token.return_value.token = "ghs_minted"
    mock_run.return_value = ""

    resource = make_resource(
        auth_method="app",
        app_id="810341",
        app_installation_id="46690837",
        private_ssh_key="key",
    )
    resource.fetch_new_versions(None)

    clone_cmd = next(
        call for call in mock_run.call_args_list if "clone" in call.args[0]
    )
    assert (
        "https://x-access-token:ghs_minted@github.com/mitodl/my-app.git"
        in clone_cmd.args[0]
    )


# ---------------------------------------------------------------------------
# Release-machinery commit filtering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subject",
    [
        "Release 2026.4.14.1",
        "Release 2026.12.1.3",
        "Merge releases/2026.4.14.1",
    ],
)
def test_is_release_machinery_matches_this_resources_own_commits(subject):
    assert _is_release_machinery(subject)


@pytest.mark.parametrize(
    "subject",
    [
        "Release the kraken",
        "feat: release notes page",
        "Merge releases/my-feature",
        "Merge pull request #12 from mitodl/fix",
        "Release 2026.4.14.1 was broken, reverting",
    ],
)
def test_is_release_machinery_leaves_real_commits_alone(subject):
    assert not _is_release_machinery(subject)


def test_parse_commit_log_drops_release_machinery_commits():
    """A release's checklist must not list the previous release's bookkeeping."""
    output = (
        "aaa111|ci@example.com|Concourse CI|Merge releases/2026.4.14.1\n"
        "bbb222|ci@example.com|Concourse CI|Release 2026.4.14.1\n"
        "ccc333|dev@example.com|Dev|feat: something real\n"
    )
    commits = _parse_commit_log(output)
    assert [c["message"] for c in commits] == ["feat: something real"]


@patch("concourse._run")
def test_commit_info_range_excludes_release_machinery(mock_run, tmp_path):
    """Machinery commits must not inflate commit_count or the author list."""
    mock_run.return_value = (
        "aaa111|ci@example.com|Merge releases/2026.4.14.1\n"
        "bbb222|ci@example.com|Release 2026.4.14.1\n"
        "ccc333|dev@example.com|feat: something real\n"
    )
    count, authors = _commit_info_range(tmp_path, "2026.4.14.1", "headsha", env={})
    assert count == 1
    assert authors == "dev@example.com"


@patch("concourse._run")
def test_commit_info_range_keeps_subjects_containing_a_pipe(mock_run, tmp_path):
    """%s is last and split off last, so a piped subject stays intact."""
    mock_run.return_value = "aaa111|dev@example.com|feat: support a|b syntax\n"
    count, authors = _commit_info_range(tmp_path, "", "headsha", env={})
    assert count == 1
    assert authors == "dev@example.com"


# ---------------------------------------------------------------------------
# publish_new_version — create supersedes an in-flight release
# ---------------------------------------------------------------------------


class _FakeRemote:
    """A stateful `_run` stub that models ref deletion actually taking effect.

    `_assert_refs_deleted` re-queries the remote after a delete, so a stub that
    always reports the same refs would make every supersede look like a failed
    deletion.
    """

    def __init__(self, *, branches=(), tags=(), head="prebump1" * 5):
        self.branches = set(branches)
        self.tags = set(tags)
        self.head = head
        self.commands: list[str] = []

    def __call__(self, cmd, **_kwargs):
        self.commands.append(" ".join(cmd))
        if cmd[:2] == ["git", "ls-remote"]:
            return self._ls_remote(cmd[-1])
        if cmd[:4] == ["git", "push", "origin", "--delete"]:
            ref = cmd[4]
            if ref.startswith("refs/tags/"):
                self.tags.discard(ref[len("refs/tags/") :])
            else:
                self.branches.discard(ref)
            return ""
        if cmd[:2] == ["git", "rev-parse"]:
            return self.head
        if "tag" in cmd and "--list" in cmd:
            return "\n".join(sorted(self.tags))
        if cmd[:3] == ["git", "rev-list", "-n1"]:
            return "othersha" * 5
        return ""

    def _ls_remote(self, pattern: str) -> str:
        if pattern.startswith("refs/tags/"):
            name = pattern[len("refs/tags/") :]
            return f"aaa\trefs/tags/{name}\n" if name in self.tags else ""
        prefix = "refs/heads/"
        if pattern.endswith("*"):
            stem = pattern[len(prefix) : -1]
            return "".join(
                f"aaa\t{prefix}{b}\n"
                for b in sorted(self.branches)
                if b.startswith(stem)
            )
        name = pattern[len(prefix) :]
        return f"aaa\t{prefix}{name}\n" if name in self.branches else ""


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_create_supersedes_a_release_that_never_shipped(
    mock_run, _mock_shipped, tmp_path
):
    """A cut that never reached production is discarded branch and tag.

    Its tag would otherwise sit between the real releases and corrupt the
    `since` boundary of every later release.
    """
    version_str = "2026.4.14.2"
    stale = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    remote = _FakeRemote(branches={f"releases/{stale}"}, tags={stale})
    mock_run.side_effect = remote
    resource = make_resource()
    returned_version, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    all_cmds = remote.commands
    assert any("--delete" in c and f"releases/{stale}" in c for c in all_cmds), (
        "Must delete the superseded release branch"
    )
    assert any("--delete" in c and f"refs/tags/{stale}" in c for c in all_cmds), (
        "An unshipped release's tag must go with its branch"
    )
    assert metadata["superseded"] == stale
    assert metadata["superseded_tag"] == "deleted"
    assert returned_version.in_flight == version_str


@patch("concourse.ReleaseResource._reached_production", return_value=True)
@patch("concourse._run")
def test_create_keeps_the_tag_of_a_superseded_release_that_shipped(
    mock_run, _mock_shipped, tmp_path
):
    """A release whose finish failed after shipping keeps its tag.

    ol-analytics-api sat exactly here: 2026.8.3.1 deployed to production
    repeatedly while its releases/ branch never merged. That tag is the only
    thing tying what production runs back to a commit, so superseding must
    take the branch and leave the tag -- which also makes it the correct
    `since` boundary for the new release, whose predecessor really is live.
    """
    version_str = "2026.4.14.2"
    stale = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    remote = _FakeRemote(branches={f"releases/{stale}"}, tags={stale})
    mock_run.side_effect = remote
    resource = make_resource()
    _, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    all_cmds = remote.commands
    assert any("--delete" in c and f"releases/{stale}" in c for c in all_cmds), (
        "Must still delete the superseded release branch"
    )
    assert not any("--delete" in c and f"refs/tags/{stale}" in c for c in all_cmds), (
        "Must not delete the tag for code that reached production"
    )
    assert not any(c.startswith("git tag -d") for c in all_cmds), (
        "Must not delete the shipped tag locally either -- it is the since boundary"
    )
    assert metadata["superseded_tag"] == "kept"


@patch("concourse._run")
def test_create_does_not_supersede_itself(mock_run, tmp_path):
    """A retriggered create for the in-flight version must not delete its own refs."""
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    pre_bump_sha = "prebump1" * 5

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "ls-remote"] and cmd[-1].startswith(
            "refs/tags/abandoned/"
        ):
            return ""
        if cmd[:2] == ["git", "ls-remote"]:
            return f"abc\trefs/heads/releases/{version_str}\n"
        if cmd[:2] == ["git", "rev-parse"]:
            return pre_bump_sha
        if "tag" in cmd and "--list" in cmd:
            return version_str
        if cmd[:3] == ["git", "rev-list", "-n1"]:
            return pre_bump_sha
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    _, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    all_cmds = [" ".join(c.args[0]) for c in mock_run.call_args_list]
    assert not any("--delete" in c for c in all_cmds), (
        "A retrigger must not delete the release it is re-creating"
    )
    assert "superseded" not in metadata


# ---------------------------------------------------------------------------
# publish_new_version — finish is idempotent
# ---------------------------------------------------------------------------


@patch("concourse._run")
def test_finish_is_a_noop_when_the_release_branch_is_gone(mock_run, tmp_path):
    """Re-running finish must succeed rather than fail on a missing branch.

    The production job legitimately re-runs without a new release. That used
    to fail every time, which is why the pipeline wrapped this put in a
    `try` -- and that `try` then silently swallowed the genuine finish
    failure that froze the resource.
    """
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    head = "mainhead" * 5

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "ls-remote"]:
            return ""  # branch already deleted by a prior successful finish
        if cmd[:2] == ["git", "rev-parse"]:
            return head
        return ""

    mock_run.side_effect = fake_run
    resource = make_resource()
    returned_version, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="finish",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert returned_version.head_sha == head
    assert metadata["action"] == "finish"
    all_cmds = [" ".join(c.args[0]) for c in mock_run.call_args_list]
    assert not any("merge" in c for c in all_cmds), (
        "Nothing to merge when the release branch is already gone"
    )
    assert not any("--delete" in c for c in all_cmds)


# ---------------------------------------------------------------------------
# _reached_production — did an in-flight release actually ship?
# ---------------------------------------------------------------------------


def _deployments(*states: str):
    """Build a fake get_deployments() result with the given status states."""
    deployment = MagicMock()
    deployment.get_statuses.return_value = [MagicMock(state=state) for state in states]
    return [deployment]


def test_reached_production_is_true_without_credentials():
    """Unknowable means "keep the tag" -- never destroy the only prod marker."""
    resource = make_resource(access_token=None, repository=None)
    assert resource._reached_production("2026.4.14.1") is True


@patch("concourse.Github")
def test_reached_production_true_on_a_successful_deployment(mock_github):
    mock_github.return_value.get_repo.return_value.get_deployments.return_value = (
        _deployments("in_progress", "success")
    )
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._reached_production("2026.4.14.1") is True


@patch("concourse.Github")
def test_reached_production_false_when_no_deployment_succeeded(mock_github):
    """A cut that only ever failed to deploy is safe to discard entirely."""
    mock_github.return_value.get_repo.return_value.get_deployments.return_value = (
        _deployments("failure", "error")
    )
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._reached_production("2026.4.14.1") is False


@patch("concourse.Github")
def test_reached_production_false_when_never_deployed(mock_github):
    mock_github.return_value.get_repo.return_value.get_deployments.return_value = []
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._reached_production("2026.4.14.1") is False


@patch("concourse.Github")
def test_reached_production_queries_the_configured_environment(mock_github):
    """The environment name must match the pipeline's GitHub Deployment."""
    get_deployments = mock_github.return_value.get_repo.return_value.get_deployments
    get_deployments.return_value = []
    resource = make_resource(
        access_token="tok",
        repository="mitodl/my-app",
        production_environment="prod",
    )
    resource._reached_production("2026.4.14.1")
    get_deployments.assert_called_once_with(ref="2026.4.14.1", environment="prod")


@patch("concourse.Github", side_effect=RuntimeError("GitHub is down"))
def test_reached_production_is_true_when_the_api_fails(_mock_github):
    """An API failure must not be read as "never shipped" and delete the tag."""
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._reached_production("2026.4.14.1") is True


# ---------------------------------------------------------------------------
# _production_version -- what is production running?
# ---------------------------------------------------------------------------


def _deployment(ref: str, *states: str, succeeded_at: int = 0) -> MagicMock:
    """Build one fake deployment of *ref* with the given status states.

    Statuses are stamped one minute apart in the order given, starting at
    *succeeded_at* hours into a fixed day, so a later state is a later status.
    """
    deployment = MagicMock(ref=ref)
    deployment.get_statuses.return_value = [
        MagicMock(
            state=state,
            created_at=datetime(2026, 4, 20, succeeded_at, minute, tzinfo=UTC),
        )
        for minute, state in enumerate(states)
    ]
    return deployment


def _production_version_given(mock_github: MagicMock, *deployments: MagicMock) -> str:
    """Run _production_version over *deployments*, listed newest-created first."""
    get_repo = mock_github.return_value.get_repo
    get_repo.return_value.get_deployments.return_value = list(deployments)
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    return resource._production_version()


def test_production_version_is_unknown_without_credentials():
    resource = make_resource(access_token=None, repository=None)
    assert resource._production_version() == ""


@patch("concourse.Github")
def test_production_version_skips_deploys_that_never_succeeded(mock_github):
    """A failed or running deploy leaves production on the one before it."""
    assert (
        _production_version_given(
            mock_github,
            _deployment("2026.4.20.1", "in_progress"),
            _deployment("2026.4.18.1", "in_progress", "failure"),
            _deployment("2026.4.14.1", "in_progress", "success", succeeded_at=2),
            _deployment("2026.4.10.1", "in_progress", "success", succeeded_at=1),
        )
        == "2026.4.14.1"
    )


@patch("concourse.Github")
def test_production_version_follows_a_rollback(mock_github):
    """Not by version: re-running an older build rolls production back."""
    assert (
        _production_version_given(
            mock_github,
            _deployment("2026.4.10.1", "in_progress", "success", succeeded_at=2),
            _deployment("2026.4.14.1", "in_progress", "success", succeeded_at=1),
        )
        == "2026.4.10.1"
    )


@patch("concourse.Github")
def test_production_version_is_whichever_deploy_finished_last(mock_github):
    """Two overlapping deploys leave production on the later finisher."""
    assert (
        _production_version_given(
            mock_github,
            # Started second, finished first.
            _deployment("2026.4.14.1", "in_progress", "success", succeeded_at=2),
            # Started first, finished last.
            _deployment("2026.4.10.1", "in_progress", "success", succeeded_at=3),
        )
        == "2026.4.10.1"
    )


@patch("concourse.Github")
def test_production_version_is_unknown_after_a_non_release_deploy(mock_github):
    """Production deployed from something that is not a release runs no release."""
    assert (
        _production_version_given(
            mock_github,
            _deployment("main", "success", succeeded_at=2),
            _deployment("2026.4.14.1", "success", succeeded_at=1),
        )
        == ""
    )


@patch("concourse.Github")
def test_production_version_outlives_an_older_non_release_deploy(mock_github):
    assert (
        _production_version_given(
            mock_github,
            _deployment("2026.4.14.1", "success", succeeded_at=2),
            _deployment("main", "success", succeeded_at=1),
        )
        == "2026.4.14.1"
    )


@patch("concourse.Github")
def test_production_version_is_unknown_once_the_success_is_withdrawn(mock_github):
    """A later inactive/failure/error status means it is no longer running."""
    for later in ("inactive", "failure", "error"):
        assert (
            _production_version_given(
                mock_github,
                _deployment("2026.4.14.1", "in_progress", "success", later),
                _deployment("2026.4.10.1", "success", succeeded_at=0),
            )
            == ""
        ), later


@patch("concourse.Github")
def test_production_version_is_unknown_on_a_tied_success(mock_github):
    """Two releases succeeding in the same second cannot be ordered."""
    assert (
        _production_version_given(
            mock_github,
            _deployment("2026.4.14.1", "success", succeeded_at=2),
            _deployment("2026.4.10.1", "success", succeeded_at=2),
        )
        == ""
    )


@patch("concourse.Github")
def test_production_version_is_unknown_when_nothing_succeeded(mock_github):
    assert _production_version_given(mock_github, _deployment("2026.4.14.1")) == ""


@patch("concourse.Github")
def test_production_version_gives_up_past_the_scan_limit(mock_github):
    """A success buried under a long run of failures is reported as unknown."""
    failures = [
        _deployment(f"2026.4.{day}.1", "failure")
        for day in range(1, 1 + _PRODUCTION_SCAN_LIMIT)
    ]
    buried = _deployment("2026.3.1.1", "success")
    assert _production_version_given(mock_github, *failures, buried) == ""
    buried.get_statuses.assert_not_called()


@patch("concourse.Github")
def test_production_version_queries_the_configured_environment(mock_github):
    get_deployments = mock_github.return_value.get_repo.return_value.get_deployments
    get_deployments.return_value = []
    resource = make_resource(
        access_token="tok", repository="mitodl/my-app", production_environment="prod"
    )
    resource._production_version()
    get_deployments.assert_called_once_with(environment="prod")


@patch("concourse.Github", side_effect=RuntimeError("GitHub is down"))
def test_production_version_is_unknown_when_the_api_fails(_mock_github):
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._production_version() == ""


def _production_status_given(
    mock_github: MagicMock, *deployments: MagicMock
) -> tuple[str, str]:
    """Run _production_status over *deployments*, listed newest-created first."""
    get_repo = mock_github.return_value.get_repo
    get_repo.return_value.get_deployments.return_value = list(deployments)
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    return resource._production_status()


@patch("concourse.Github")
def test_production_status_is_known_with_the_live_release(mock_github):
    state = _production_status_given(
        mock_github, _deployment("2026.4.14.1", "in_progress", "success")
    )
    assert state == ("2026.4.14.1", "known")


@patch("concourse.Github")
def test_production_status_is_none_for_an_empty_history(mock_github):
    """Production has never been deployed: a first release is not a guess."""
    assert _production_status_given(mock_github) == ("", "none")


@patch("concourse.Github")
def test_production_status_is_none_when_the_whole_history_never_succeeded(mock_github):
    state = _production_status_given(
        mock_github, _deployment("2026.4.14.1", "in_progress", "failure")
    )
    assert state == ("", "none")


@patch("concourse.Github")
def test_production_status_is_unknown_when_the_window_is_truncated(mock_github):
    """A success may sit beyond the scan window, so this cannot say none."""
    failures = [
        _deployment(f"2026.4.{day}.1", "failure")
        for day in range(1, 1 + _PRODUCTION_SCAN_LIMIT)
    ]
    older = _deployment("2026.3.1.1", "failure")
    assert _production_status_given(mock_github, *failures, older) == ("", "unknown")


def test_production_status_is_unknown_without_credentials():
    resource = make_resource(access_token=None, repository=None)
    assert resource._production_status() == ("", "unknown")


@patch("concourse.Github", side_effect=RuntimeError("boom"))
def test_production_status_is_unknown_when_the_api_fails(_mock_github):
    resource = make_resource(access_token="tok", repository="mitodl/my-app")
    assert resource._production_status() == ("", "unknown")


@patch("concourse.Github")
def test_production_status_is_unknown_on_a_tied_success(mock_github):
    state = _production_status_given(
        mock_github,
        _deployment("2026.4.14.1", "success"),
        _deployment("2026.4.15.1", "success"),
    )
    assert state == ("", "unknown")


@patch("concourse.Github")
def test_production_status_is_unknown_after_a_non_release_deploy(mock_github):
    assert _production_status_given(mock_github, _deployment("main", "success")) == (
        "",
        "unknown",
    )


# ---------------------------------------------------------------------------
# create — partial cuts, stale-ref survival, and version ordering
# ---------------------------------------------------------------------------


class _UndeletableSet(set):  # type: ignore[type-arg]
    """A set whose discard() is a no-op, standing in for a protected ref."""

    def discard(self, value):
        return


@patch("concourse._run")
def test_create_clears_a_branch_left_by_a_failed_tag_push(mock_run, tmp_path):
    """A cut that pushed its branch but not its tag must not wedge retries.

    `_create_release` pushes the branch before the tag, so a failed tag push
    leaves `releases/X` present with no X tag. That is not a completed release
    -- the genuine retrigger path is guarded by `version in prior_tags` -- but
    the stale branch still holds the previous attempt's release commit, so this
    run's push would be rejected as a non-fast-forward and every retry after it
    would fail identically.
    """
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    # Branch present, tag absent -- the partial-cut state.
    remote = _FakeRemote(branches={f"releases/{version_str}"}, tags=set())
    mock_run.side_effect = remote

    resource = make_resource()
    _, metadata = resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert any(
        "--delete" in c and f"releases/{version_str}" in c for c in remote.commands
    ), "Must clear the partially-created release branch before re-cutting"
    # Not a supersede -- it is the same version being re-cut.
    assert "superseded" not in metadata
    # The branch is pushed again as part of the fresh cut.
    assert any(c == f"git push origin releases/{version_str}" for c in remote.commands)


@patch("concourse._run")
def test_create_leaves_a_complete_cut_alone(mock_run, tmp_path):
    """Branch *and* tag present is a real retrigger -- delete nothing."""
    version_str = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    remote = _FakeRemote(
        branches={f"releases/{version_str}"}, tags={version_str}, head="othersha" * 5
    )
    mock_run.side_effect = remote

    resource = make_resource()
    resource.publish_new_version(
        tmp_path,
        MagicMock(),
        action="create",
        repo_dir="app-source",
        version_file="release/version",
    )

    assert not any("--delete" in c for c in remote.commands), (
        "A completed cut being retriggered must not have its refs deleted"
    )


@patch("concourse.ReleaseResource._reached_production", return_value=False)
@patch("concourse._run")
def test_create_fails_loudly_when_a_superseded_ref_survives(
    mock_run, _mock_shipped, tmp_path
):
    """A suppressed deletion failure must not be reported as a supersede.

    `_abandon_release` silences CalledProcessError to stay idempotent, which
    equally hides a protected ref or a transient remote failure. Continuing
    would leave a branch that a later check rediscovers as in-flight -- the
    exact failure this resource exists to prevent.
    """
    version_str = "2026.4.14.2"
    stale = "2026.4.14.1"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    remote = _FakeRemote(branches={f"releases/{stale}"}, tags={stale})
    # Deletion silently does nothing, as a protected ref would.
    remote.branches = _UndeletableSet(remote.branches)
    mock_run.side_effect = remote

    resource = make_resource()
    with pytest.raises(RuntimeError, match="Failed to delete"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="create",
            repo_dir="app-source",
            version_file="release/version",
        )


@patch("concourse._run")
def test_create_refuses_to_supersede_a_newer_release(mock_run, tmp_path):
    """An older build must not delete a newer release's refs.

    `create` binds the version Concourse resolved when the build was
    scheduled, so a delayed or concurrent build can carry a version older than
    the release now in flight.
    """
    version_str = "2026.4.14.1"
    newer = "2026.4.14.2"
    version_file = tmp_path / "release" / "version"
    version_file.parent.mkdir()
    version_file.write_text(version_str)
    (tmp_path / "app-source").mkdir()

    remote = _FakeRemote(branches={f"releases/{newer}"}, tags={newer})
    mock_run.side_effect = remote

    resource = make_resource()
    with pytest.raises(RuntimeError, match="Refusing to supersede"):
        resource.publish_new_version(
            tmp_path,
            MagicMock(),
            action="create",
            repo_dir="app-source",
            version_file="release/version",
        )

    assert not any("--delete" in c for c in remote.commands), (
        "Must not delete the newer release's refs before refusing"
    )


# ---------------------------------------------------------------------------
# _run_push: a push GitHub fails is retried, one it refuses is not
# ---------------------------------------------------------------------------

_GITHUB_PUSH_FAILURE = (
    "remote: fatal error in commit_refs_rules\n"
    " ! [remote rejected] 2026.11.5.1 -> 2026.11.5.1 (fatal error in "
    "commit_refs_rules)"
)


def _push_failing(times: int, stderr: str):
    """Return a ``_run`` double whose first *times* calls fail with *stderr*."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if len(calls) <= times:
            raise subprocess.CalledProcessError(1, cmd, "", stderr)
        return "pushed"

    fake_run.calls = calls  # type: ignore[attr-defined]
    return fake_run


@patch("concourse.time.sleep")
@patch("concourse._run")
def test_run_push_retries_a_github_side_failure_then_succeeds(mock_run, mock_sleep):
    """The mitxonline 2026.11.5.1 cut died on one 'fatal error in commit_refs_rules'."""
    fake = _push_failing(1, _GITHUB_PUSH_FAILURE)
    mock_run.side_effect = fake

    out = _run_push(["git", "push", "origin", "refs/tags/2026.11.5.1"])

    assert out == "pushed"
    assert len(fake.calls) == 2
    mock_sleep.assert_called_once()


@pytest.mark.parametrize(
    "stderr",
    [
        "remote: Permission denied to ol-release-bot[bot].\nfatal: unable to access",
        " ! [rejected] main -> main (non-fast-forward)",
        "error: failed to push some refs ([remote rejected] protected branch)",
    ],
)
@patch("concourse.time.sleep")
@patch("concourse._run")
def test_run_push_does_not_retry_a_refusal(mock_run, mock_sleep, stderr):
    """A 403 or a non-fast-forward will fail the same way again; surface it now."""
    fake = _push_failing(5, stderr)
    mock_run.side_effect = fake

    with pytest.raises(subprocess.CalledProcessError):
        _run_push(["git", "push", "origin", "main"])

    assert len(fake.calls) == 1
    mock_sleep.assert_not_called()


@patch("concourse.time.sleep")
@patch("concourse._run")
def test_run_push_gives_up_after_the_attempt_limit(mock_run, mock_sleep):
    fake = _push_failing(99, _GITHUB_PUSH_FAILURE)
    mock_run.side_effect = fake

    with pytest.raises(subprocess.CalledProcessError):
        _run_push(["git", "push", "origin", "main"])

    assert len(fake.calls) == _PUSH_ATTEMPTS
    assert mock_sleep.call_count == _PUSH_ATTEMPTS - 1


@patch("concourse.time.sleep")
@patch("concourse._run")
def test_run_push_retries_an_http_5xx(mock_run, mock_sleep):
    mock_run.side_effect = _push_failing(
        1,
        "fatal: unable to access 'https://github.com/x/y/': The requested URL "
        "returned error: 502",
    )

    assert _run_push(["git", "push", "origin", "main"]) == "pushed"


@patch("concourse.time.sleep")
@patch("concourse._run")
def test_cut_survives_a_transient_tag_push_failure(mock_run, mock_sleep, tmp_path):
    """The branch is pushed once and the tag push is retried, not the whole cut."""
    version = "2026.11.5.1"
    tag_push = ["git", "push", "origin", f"refs/tags/{version}"]
    calls: list[list[str]] = []
    tag_failures = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if cmd == tag_push and not tag_failures:
            tag_failures.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, "", _GITHUB_PUSH_FAILURE)
        return ""

    mock_run.side_effect = fake_run

    make_resource()._commit_and_push_cut(
        tmp_path, version, f"releases/{version}", "abc1234" * 5, [], env={}
    )

    assert calls.count(tag_push) == 2
    assert calls.count(["git", "push", "origin", f"releases/{version}"]) == 1


# ---------------------------------------------------------------------------
# hotfix of several commits
# ---------------------------------------------------------------------------
#
# A fix that took a second attempt is two commits on the tracked branch, and
# the second does not apply without the first.  These run real git too.


def _follow_up_fix(world: _World) -> str:
    """Land a commit on main that corrects the fix, so it needs the fix first."""
    sha = _commit(world.dev, "Fix the fix", **{"app.txt": "fixed properly\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    return sha


def _file_at(repo: Path, rev: str, name: str) -> str:
    return _git(repo, "show", f"{rev}:{name}")


def test_hotfix_of_several_commits_is_production_plus_those_commits(
    tmp_path, world, in_production
):
    follow = _follow_up_fix(world)

    version, metadata = _put(
        _workspace(tmp_path, world.origin), commit_hash=f"{world.fix_sha} {follow}"
    )

    assert version.hotfix == f"{world.fix_sha} {follow}"
    assert metadata["hotfix"] == version.hotfix
    assert version.since == PROD
    assert _file_at(world.origin, version.head_sha, "app.txt") == "fixed properly"
    tree = _tree(world.origin, version.head_sha)
    assert "feature.txt" not in tree, "unreleased work must not ride along"
    assert "other.txt" not in tree
    log = _git(world.origin, "log", "--format=%B", f"{PROD}..{version.head_sha}")
    assert f"(cherry picked from commit {world.fix_sha})" in log
    assert f"(cherry picked from commit {follow})" in log


def test_hotfix_picks_in_ancestry_order_whatever_order_it_was_given(
    tmp_path, world, in_production
):
    """The follow-up conflicts without the fix, so asking for it first must not fail."""
    follow = _follow_up_fix(world)

    version, _ = _put(
        _workspace(tmp_path, world.origin), commit_hash=f"{follow} {world.fix_sha}"
    )

    assert version.hotfix == f"{world.fix_sha} {follow}"
    assert _file_at(world.origin, version.head_sha, "app.txt") == "fixed properly"


def test_hotfix_names_a_commit_twice_as_one(tmp_path, world, in_production):
    version, _ = _put(
        _workspace(tmp_path, world.origin),
        commit_hash=f"{world.fix_sha}  {world.fix_sha[:12]}",
    )

    assert version.hotfix == world.fix_sha


def test_hotfix_refuses_every_commit_when_one_cannot_be_found(
    tmp_path, world, in_production
):
    """Nothing is spent or cut: a typo in one commit must not half-do the rest."""
    missing = "0" * 40
    _request_hotfix(world, world.fix_sha, world.fix_sha)

    with pytest.raises(RuntimeError, match=f"Cannot find commit {missing}"):
        _put(
            _workspace(tmp_path, world.origin),
            commit_hash=f"{world.fix_sha} {missing}",
        )

    assert f"hotfix/{world.fix_sha}" in _remote_tags(world.origin), (
        "a request is only spent once every commit in it is known"
    )
    assert HOTFIX not in _remote_tags(world.origin)
    assert f"releases/{HOTFIX}" not in _git(world.origin, "branch", "--list")


def test_hotfix_refuses_the_whole_request_when_some_is_in_production(
    tmp_path, world, in_production
):
    shipped = _git(world.dev, "rev-list", "--max-parents=0", "HEAD")

    with pytest.raises(RuntimeError, match=f"{shipped} is already in production") as e:
        _put(
            _workspace(tmp_path, world.origin),
            commit_hash=f"{world.fix_sha} {shipped}",
        )

    assert "drop them from the request" in str(e.value)
    assert HOTFIX not in _remote_tags(world.origin)


def test_hotfix_refuses_a_pick_that_changes_nothing(tmp_path, world, in_production):
    """The same change under another SHA is empty on top of the first: refused."""
    _git(world.dev, "checkout", "-q", "-b", "twin", world.prod_sha)
    twin = _commit(world.dev, "The same fix again", **{"app.txt": "fixed\n"})
    _git(world.dev, "push", "-q", "origin", "twin")

    with pytest.raises(RuntimeError, match="changed nothing") as e:
        _put(
            _workspace(tmp_path, world.origin),
            commit_hash=f"{world.fix_sha} {twin}",
        )

    assert "Drop it from the request" in str(e.value)
    assert HOTFIX not in _remote_tags(world.origin)


def test_hotfix_names_the_commit_that_does_not_apply(tmp_path, world, in_production):
    """The follow-up needs the fix, which this request leaves out."""
    follow = _follow_up_fix(world)
    other = _commit(world.dev, "Unrelated fix", **{"late.txt": "fix\n"})
    _git(world.dev, "push", "-q", "origin", "main")

    _request_hotfix(world, follow, follow)
    _request_hotfix(world, other, other)

    with pytest.raises(RuntimeError, match=f"Cherry-picking {follow}") as e:
        _put(_workspace(tmp_path, world.origin), commit_hash=f"{follow} {other}")

    assert "(commit 1 of 2)" in str(e.value)
    assert "it conflicts with what production runs." in str(e.value)
    assert "add that commit" in str(e.value)
    assert HOTFIX not in _remote_tags(world.origin)
    assert not [t for t in _remote_tags(world.origin) if t.startswith("hotfix/")], (
        "a failed pick spends every request, or check offers it again"
    )


def test_hotfix_refuses_a_commit_hash_of_only_whitespace(
    tmp_path, world, in_production
):
    """A put that meant a hotfix must not quietly cut the tracked branch instead."""
    with pytest.raises(RuntimeError, match="needs at least one commit"):
        _put(_workspace(tmp_path, world.origin), commit_hash="  \n")

    assert HOTFIX not in _remote_tags(world.origin)


def test_hotfix_tries_every_request_before_stopping_on_one_it_cannot_delete(
    tmp_path, world, in_production
):
    follow = _follow_up_fix(world)
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    _request_hotfix(world, follow, follow)
    hook = world.origin / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "while read -r _old _new ref; do\n"
        f'  [ "$ref" = refs/tags/hotfix/{world.fix_sha} ] && exit 1\n'
        "done\n"
        "exit 0\n"
    )
    hook.chmod(0o755)

    with pytest.raises(RuntimeError, match="Could not delete the hotfix request"):
        _put(
            _workspace(tmp_path, world.origin),
            commit_hash=f"{world.fix_sha} {follow}",
        )

    tags = _remote_tags(world.origin)
    assert f"hotfix/{world.fix_sha}" in tags
    assert f"hotfix/{follow}" not in tags


def test_a_single_commit_that_does_not_apply_keeps_its_message(
    tmp_path, world, in_production
):
    follow = _follow_up_fix(world)

    with pytest.raises(RuntimeError) as e:
        _put(_workspace(tmp_path, world.origin), commit_hash=follow)

    assert str(e.value) == (
        f"Cherry-picking {follow} onto {PROD} failed. It does not apply to what "
        "production runs; release it normally instead."
    )


def test_hotfix_refuses_more_commits_than_the_cap_and_spends_the_requests(
    tmp_path, world, in_production, monkeypatch
):
    monkeypatch.setattr("concourse.MAX_HOTFIX_COMMITS", 2)
    follow = _follow_up_fix(world)
    last = _commit(world.dev, "One more", **{"more.txt": "x\n"})
    _git(world.dev, "push", "-q", "origin", "main")
    shas = [world.fix_sha, follow, last]
    for sha in shas:
        _request_hotfix(world, sha, sha)

    with pytest.raises(RuntimeError, match="at most 2 commits and 3 were requested"):
        _put(_workspace(tmp_path, world.origin), commit_hash=" ".join(shas))

    assert not [t for t in _remote_tags(world.origin) if t.startswith("hotfix/")], (
        "otherwise every later check would offer the same oversized request"
    )


def test_hotfix_consumes_every_request(tmp_path, world, in_production):
    follow = _follow_up_fix(world)
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    _request_hotfix(world, follow, follow)

    _put(_workspace(tmp_path, world.origin), commit_hash=f"{world.fix_sha} {follow}")

    assert not [t for t in _remote_tags(world.origin) if t.startswith("hotfix/")]


def test_hotfix_of_several_commits_retrigger_is_a_noop(tmp_path, world, in_production):
    follow = _follow_up_fix(world)
    commits = f"{world.fix_sha} {follow}"

    first, _ = _put(_workspace(tmp_path, world.origin), commit_hash=commits)
    second, _ = _put(_workspace(tmp_path, world.origin), commit_hash=commits)

    assert second.head_sha == first.head_sha
    assert second.hotfix == first.hotfix
    assert _git(world.origin, "rev-list", "-n1", HOTFIX) == first.head_sha


def test_hotfix_retrigger_still_finds_its_base_after_a_later_release(
    tmp_path, world, in_production
):
    """The newest release is not this hotfix's base once another has been cut."""
    first, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)
    _put(_workspace(tmp_path, world.origin), action="finish")
    _put(_workspace(tmp_path, world.origin, version=CUT))
    _put(_workspace(tmp_path, world.origin, version=CUT), action="finish")

    again, _ = _put(_workspace(tmp_path, world.origin), commit_hash=world.fix_sha)

    assert again.head_sha == first.head_sha
    assert again.since == PROD


@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_check_finds_a_hotfix_at_any_clone_depth(
    tmp_path, world, in_production, several, finished, depth
):
    """Picks deeper than the clone holds are deepened into, not taken as none."""
    commits = [world.fix_sha]
    if several:
        commits.append(_follow_up_fix(world))
        commits.append(_commit(world.dev, "And again", **{"more.txt": "x\n"}))
        _git(world.dev, "push", "-q", "origin", "main")
    created, _ = _put(_workspace(tmp_path, world.origin), commit_hash=" ".join(commits))
    if finished:
        _put(_workspace(tmp_path, world.origin), action="finish")
        _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
        for n in range(5):
            _commit(world.dev, f"Later {n}", **{"later.txt": f"{n}\n"})
        _git(world.dev, "push", "-q", "origin", "main")

    assert _cuts(world, clone_depth=depth)[-1] == created


def test_hotfix_retrigger_keeps_the_order_the_commits_were_picked_in(
    tmp_path, world, in_production, monkeypatch
):
    """A retrigger that orders the commits differently still names the same cut.

    A deeper clone can show ancestry the first one could not, so ordering the
    request again may not give the order the tag was picked in.
    """
    follow = _follow_up_fix(world)
    commits = f"{world.fix_sha} {follow}"
    first, _ = _put(_workspace(tmp_path, world.origin), commit_hash=commits)
    monkeypatch.setattr(
        "concourse._order_by_ancestry",
        lambda repo, shas, **kwargs: _order_by_ancestry(repo, shas, **kwargs)[::-1],
    )

    again, _ = _put(_workspace(tmp_path, world.origin), commit_hash=commits)

    assert again.hotfix == first.hotfix


def test_hotfix_retrigger_for_part_of_the_commits_fails(tmp_path, world, in_production):
    follow = _follow_up_fix(world)
    _put(_workspace(tmp_path, world.origin), commit_hash=f"{world.fix_sha} {follow}")

    with pytest.raises(RuntimeError, match="is not a hotfix of"):
        _put(_workspace(tmp_path, world.origin), commit_hash=follow)


def test_check_offers_every_pending_request_as_one_hotfix(world):
    follow = _follow_up_fix(world)
    # Pushed newest first, so the order comes from ancestry and not from the tags.
    _request_hotfix(world, follow, follow)
    _request_hotfix(world, world.fix_sha, world.fix_sha)

    versions = _check_all(world)
    version = versions[-1]

    assert version.hotfix == f"{world.fix_sha} {follow}"
    assert version.head_sha == follow
    assert version.since == PROD
    assert version.commit_count == "2"
    assert version.version == _compute_next_version([PROD])
    assert _check_all(world) == versions, (
        "the same requests must be the same version, or every check is a new one"
    )


def test_check_counts_a_commit_whose_parent_is_also_requested(world):
    """`<sha>^!` over both would hide the fix as the follow-up's parent."""
    follow = _follow_up_fix(world)
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    _request_hotfix(world, follow, follow)

    assert _check(world).commit_count == "2"


def test_in_lists_every_hotfix_commit_newest_first(tmp_path, world):
    follow = _follow_up_fix(world)
    _request_hotfix(world, world.fix_sha, world.fix_sha)
    _request_hotfix(world, follow, follow)
    dest = tmp_path / "get"

    make_resource(uri=f"file://{world.origin}").download_version(
        _check(world), dest, MagicMock()
    )

    assert (dest / "hotfix").read_text() == f"{world.fix_sha} {follow}"
    commits = json.loads((dest / "commits.json").read_text())
    assert [c["sha"] for c in commits] == [follow, world.fix_sha]


def test_check_re_emits_what_a_hotfix_of_several_commits_emitted(
    tmp_path, world, in_production
):
    follow = _follow_up_fix(world)
    created, _ = _put(
        _workspace(tmp_path, world.origin), commit_hash=f"{follow} {world.fix_sha}"
    )
    assert created.hotfix == f"{world.fix_sha} {follow}"

    assert _cuts(world)[-1] == created


def test_check_re_emits_a_finished_hotfix_of_several_commits(
    tmp_path, world, in_production
):
    follow = _follow_up_fix(world)
    created, _ = _put(
        _workspace(tmp_path, world.origin), commit_hash=f"{world.fix_sha} {follow}"
    )
    _put(_workspace(tmp_path, world.origin), action="finish")

    assert _cuts(world)[-1] == created


def test_check_does_not_mistake_a_run_of_picks_on_main_for_a_hotfix(
    tmp_path, world, mocker
):
    """Two picks landed on main right on top of a release are no hotfix either."""
    mocker.patch.object(ReleaseResource, "_reached_production", return_value=True)
    _put(_workspace(tmp_path, world.origin, version=CUT))
    _git(world.dev, "pull", "-q", "--no-rebase", "origin", "main")
    _git(world.dev, "checkout", "-q", "-b", "elsewhere", world.prod_sha)
    first = _commit(world.dev, "Fix elsewhere", **{"elsewhere.txt": "fix\n"})
    second = _commit(world.dev, "Fix elsewhere again", **{"again.txt": "fix\n"})
    _git(world.dev, "checkout", "-q", "main")
    _git(world.dev, "cherry-pick", "-x", first)
    _git(world.dev, "cherry-pick", "-x", second)
    assert _git(world.dev, "rev-parse", "HEAD~2") == _git(
        world.origin, "rev-list", "-n1", CUT
    )
    _git(world.dev, "push", "-q", "origin", "main")
    created, _ = _put(_workspace(tmp_path, world.origin, version="2026.9.10.3"))
    assert created.hotfix == ""

    assert _cuts(world)[-1] == created
