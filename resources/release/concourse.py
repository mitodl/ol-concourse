"""Concourse resource for git release orchestration.

resources:
  - name: app-release
    type: release
    check_every: 1h  # not never: see "The latest cuts are re-emitted" in README
    source:
      uri: git@github.com:mitodl/my-app.git
      branch: main
      private_key: ((github.private_key))
      access_token: ((github.token))
      repository: mitodl/my-app
      # ...or GitHub App auth instead of access_token, which has no expiry to
      # keep track of.  Use an https:// uri so that git pushes authenticate with
      # the minted installation token rather than needing an SSH private_key:
      # auth_method: app
      # app_id: ((github.release_bot_app_id))
      # app_installation_id: ((github.release_bot_app_installation_id))
      # private_ssh_key: ((github.release_bot_app_pem))
      changelog_style: cumulative   # or "per_release", or omit to disable
      changelog_file: CHANGELOG.md  # only used when changelog_style=cumulative
      changelog_dir: releases        # only used when changelog_style=per_release
      semver_tag_fallback: true      # treat vX.Y.Z / X.Y.Z tags as the baseline
                                     # when no date-format tags exist yet
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator

from concoursetools import BuildMetadata, ConcourseResource, TypedVersion
from github import Auth, Github, GithubIntegration

VERSION_PATTERN = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d+)$")
SEMVER_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")

# A hotfix is requested by pushing a ``hotfix/<full sha>`` tag, which
# ``action=create`` deletes when it cuts that hotfix.
HOTFIX_TAG_PREFIX = "hotfix/"
HOTFIX_REQUEST_PATTERN = re.compile(r"^hotfix/([0-9a-f]{40})$")
# The most commits one hotfix may carry.  A hotfix is production plus a fix, so
# a request for more is a pasted log, not a fix.
MAX_HOTFIX_COMMITS = 10
# Abandoning a release that was tagged leaves an ``abandoned/<version>`` tag
# at the commit the version tag named, so that version is never cut again.
# Re-using it would re-use its image tag, and a deploy by that tag changes
# nothing.  It does not match VERSION_PATTERN, so nothing re-emits it.
ABANDONED_TAG_PREFIX = "abandoned/"
# An abandon is requested by pushing an ``abandon-request/<version>`` tag.
# With ``require_request``, ``action=abandon`` refuses a version no request
# names and deletes the request once that version is abandoned.  It binds the
# job, which takes no parameters, to the release the requester saw in flight.
# It does not match VERSION_PATTERN or the ``abandoned/`` prefix.
ABANDON_REQUEST_TAG_PREFIX = "abandon-request/"
# What ``cherry-pick -x`` appends to a hotfix commit.  The last one names the
# commit picked; earlier ones were carried over from the fix's own message.
CHERRY_PICK_TRAILER = re.compile(r"\(cherry picked from commit ([0-9a-f]{40})\)")

# Commits this resource itself creates during a release: the version-bump /
# changelog commit written by ``action=create`` and the no-ff merge commit
# written by ``action=finish``.  Because the tag is planted on the *pre-bump*
# HEAD, both of these land on the tracked branch *after* the tag, so the range
# ``<latest tag>..origin/<branch>`` is never empty once a release finishes.
# Left unfiltered, every completed release immediately looks like two
# unreleased commits and offers itself as the content of the next release.
RELEASE_MACHINERY_PATTERN = re.compile(
    r"^(Release|Merge releases/)\s*\d{4}\.\d{1,2}\.\d{1,2}\.\d+$"
)

# Default minimum clone depth.  Configurable via the ``clone_depth`` source
# param.  Increase if the previous release tag is more than this many commits
# back — a full clone (``clone_depth: 0``) is the safest option for busy repos.
_DEFAULT_CLONE_DEPTH = 200

# How many of the newest production deployments `in` looks through for one
# that succeeded.  Bounds the API calls when failed deploys pile up on top of
# the last good one; past it, production's version is reported as unknown.
_PRODUCTION_SCAN_LIMIT = 20

# How many of the newest release tags ``check`` re-emits the cut of.  See
# ``ReleaseResource._recent_cuts``.
_RECUT_TAGS = 3

# A ``git push`` that GitHub's own servers fail is retried this many times in
# all, ``_PUSH_RETRY_DELAY`` seconds apart.  See ``_run_push``.
_PUSH_ATTEMPTS = 3
_PUSH_RETRY_DELAY = 5

# What git prints when the remote, rather than the request, is at fault, e.g.
# ``remote: fatal error in commit_refs_rules`` or an HTTP 502 from the proxy.
# A permission error or a non-fast-forward is not transient and never matches.
_TRANSIENT_PUSH_ERROR = re.compile(
    r"fatal error in|internal (?:server )?error|returned error: 5\d\d|HTTP 5\d\d"
    r"|bad gateway|service unavailable|gateway time-?out",
    re.IGNORECASE,
)

CHANGELOG_HEADER = """\
# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
"""


# ---------------------------------------------------------------------------
# Version type
# ---------------------------------------------------------------------------


@dataclass
class ReleaseVersion(TypedVersion):
    """Version emitted by the release resource.

    All fields are strings to satisfy the Concourse version protocol.

    ``head_sha`` binds the version to an immutable commit so that subsequent
    ``in`` and ``out`` steps operate on exactly the same code that was
    evaluated during ``check``, eliminating race conditions from new commits
    landing between steps.

    ``commit_count`` and ``authors`` are lightweight metadata included so
    that the Slack release bot can surface a human-readable summary from the
    Concourse version object alone (e.g. ``/release-notes``) without needing
    to trigger the full pipeline.  They are not used for version ordering.

    ``in_flight`` reports a release that was cut but never *finished* — i.e.
    a ``releases/YYYY.M.D.N`` branch still present on the remote.  It is not a
    deployment status: a release whose production deploy succeeded and whose
    ``action=finish`` then failed is still in flight by this definition, and
    that is exactly the case this field exists to surface.  It is reported
    rather than acted upon: ``check`` always advances to the true next version
    so that an unfinished release can never freeze the resource, and
    superseding the in-flight release is the explicit job of ``action=create``.
    Defaults to empty so version dicts recorded before this field existed
    still deserialize.

    ``hotfix`` is set while a hotfix request is pending: the version is then
    production plus the requested commits, not the tracked branch.  It holds
    their full SHAs separated by whitespace, in the order they are picked
    (ancestry order, oldest first), and ``head_sha`` is the last of them.  One
    commit reads exactly as it always did.  Empty by default for the same
    reason.
    """

    version: str  # YYYY.M.D.N (no leading zeros — PEP 440 compliant)
    head_sha: str  # full SHA of HEAD at check time
    since: str  # previous tag (YYYY.M.D.N, vX.Y.Z/X.Y.Z semver, or empty string)
    commit_count: str  # number of commits since last release tag
    authors: str  # comma-separated sorted author email list
    in_flight: str = ""  # cut-but-unfinished release version, or empty string
    hotfix: str = ""  # commits to cherry-pick onto production, or empty string


# ---------------------------------------------------------------------------
# Resource
# ---------------------------------------------------------------------------


class ReleaseResource(ConcourseResource[ReleaseVersion]):
    """Concourse resource for git release orchestration.

    Implements:
    - check: Detect unreleased commits and compute the next YYYY.M.D.N version.
    - in:    Write version, commits.json, checklist.md, and changelog_entry.md.
    - out:   Create the release branch/tag and optional changelog file (action=create),
             or merge the release branch back to main (action=finish).
    """

    def __init__(  # noqa: PLR0913
        self,
        /,
        uri: str,
        branch: str = "main",
        private_key: str | None = None,
        access_token: str | None = None,
        app_id: int | str | None = None,
        app_installation_id: int | str | None = None,
        private_ssh_key: str | None = None,
        auth_method: Literal["token", "app"] = "token",
        repository: str | None = None,
        git_user_name: str = "Concourse CI",
        git_user_email: str = "concourse@example.com",
        changelog_style: Literal["cumulative", "per_release"] | None = None,
        changelog_file: str = "CHANGELOG.md",
        changelog_dir: str = "releases",
        clone_depth: int = _DEFAULT_CLONE_DEPTH,
        semver_tag_fallback: bool = False,
        production_environment: str = "Production",
    ) -> None:
        """Initialize the release resource with git and GitHub configuration.

        Two authentication methods are supported.  ``auth_method: token`` (the
        default) uses the static *access_token* source field.  ``auth_method:
        app`` authenticates as a GitHub App installation, minting a short-lived
        installation access token from *app_id*, *app_installation_id* and the
        App's PEM private key (*private_ssh_key*) — preferred, since there is no
        token expiry to track.  Note that *private_ssh_key* is the GitHub App's
        private key and is unrelated to *private_key*, which is an SSH key used
        for git transport when *uri* is an ``ssh://``/``git@`` URL.

        When *semver_tag_fallback* is ``True`` and no date-format (YYYY.M.D.N)
        tags exist in the repository, the resource falls back to the most recent
        tag matching ``vX.Y.Z`` or ``X.Y.Z``.  The semver tag is used only as
        the *since* boundary for commit counting and changelog generation; the
        emitted version is always a new date-format string.  This is intended for
        repositories transitioning from a semver release workflow.
        """
        super().__init__(ReleaseVersion)
        self.uri = uri
        self.branch = branch
        self.private_key = private_key
        self.access_token = access_token
        self.app_id = app_id
        self.app_installation_id = app_installation_id
        self.private_ssh_key = private_ssh_key
        self.auth_method = auth_method
        self._installation_token: str | None = None
        self.repository = repository
        self.git_user_name = git_user_name
        self.git_user_email = git_user_email
        self.changelog_style = changelog_style
        self.changelog_file = changelog_file
        self.changelog_dir = changelog_dir
        self.clone_depth = clone_depth
        self.semver_tag_fallback = semver_tag_fallback
        self.production_environment = production_environment

    @property
    def github_token(self) -> str | None:
        """Return the token for GitHub API calls and HTTPS git operations.

        Under ``auth_method: app`` this mints a GitHub App installation access
        token on first use and caches it for the life of the process.  A single
        ``check``/``in``/``out`` invocation runs in its own container, well
        inside the token's one hour validity, so no refresh is needed.

        :raises ValueError: If ``auth_method: app`` is set without the App
            credentials it needs.
        """
        if self.auth_method == "token":
            return self.access_token
        if self._installation_token is None:
            if not (self.app_id and self.app_installation_id and self.private_ssh_key):
                msg = (
                    "auth_method: app requires app_id, app_installation_id and "
                    "private_ssh_key to be set in the resource source"
                )
                raise ValueError(msg)
            self._installation_token = (
                GithubIntegration(auth=Auth.AppAuth(self.app_id, self.private_ssh_key))
                .get_access_token(int(self.app_installation_id))
                .token
            )
        return self._installation_token

    # ------------------------------------------------------------------
    # check
    # ------------------------------------------------------------------

    def fetch_new_versions(
        self, previous_version: ReleaseVersion | None
    ) -> list[ReleaseVersion]:
        """Return the next release version if unreleased commits exist.

        The last element is the next YYYY.MM.DD.N version when HEAD of the
        tracked branch has moved past the latest release tag, or the existing
        latest version when no new commits exist.  It is preceded by the
        versions ``action=create`` emitted when it cut the newest release tags;
        see :meth:`_recent_cuts` for why.
        """
        with (
            _git_ssh_env(self.private_key) as env,
            tempfile.TemporaryDirectory() as tmpdir,
        ):
            repo_path = Path(tmpdir) / "repo"
            _clone(
                self.uri,
                repo_path,
                env=env,
                depth=self.clone_depth,
                access_token=self.github_token,
            )
            tags = _get_release_tags(repo_path, env=env)
            versions = self._compute_versions(repo_path, tags, env=env)
            cuts = self._recent_cuts(repo_path, tags, env=env)
        # Oldest first: Concourse treats the last version as the newest, and
        # the build job and the release bot both take the newest.
        return [*(cut for cut in cuts if cut not in versions), *versions]

    def _recent_cuts(
        self, repo_path: Path, tags: list[str], env: dict[str, str]
    ) -> list[ReleaseVersion]:
        """Rebuild what ``action=create`` emitted for the newest release tags.

        Returns them oldest first, at most ``_RECUT_TAGS`` of them.

        Concourse keeps a resource's versions per resource config, and a
        custom type's config includes the type's image version.  Rebuilding
        this resource's image therefore moves every pipeline's release
        resource to a fresh version history the next time it is checked or
        put to.  The deploy jobs take this resource with ``passed:`` the
        build job, and Concourse matches that constraint by version digest
        against the *current* history, so a fresh history strands them: the
        build job's outputs, the releases they would deploy, are not in it,
        and nothing can run until a new release is cut.

        Emitting those outputs again, byte for byte, puts them back.  Every
        field is recoverable from the tags: the tag's commit, the tag before
        it as the baseline, and for a hotfix the commit ``cherry-pick -x``
        recorded.  More than the newest tag, because the newest cut's build
        may have failed after the cut, and the deploy jobs then need the
        release before it, as they would have without a fresh history.
        Ordinarily all of these are already in the history, from the build
        job's own puts, and re-emitting them only reorders them beneath the
        next version, which stays the newest.  An abandoned
        release's tag is gone, so it is never resurrected.
        """
        first = max(len(tags) - _RECUT_TAGS, 0)
        cuts = []
        for index in range(first, len(tags)):
            cut = self._cut(repo_path, tags, index, env=env)
            if cut:
                cuts.append(cut)
        return cuts

    def _cut(
        self, repo_path: Path, tags: list[str], index: int, *, env: dict[str, str]
    ) -> ReleaseVersion | None:
        """Rebuild what ``action=create`` emitted for ``tags[index]``, if it can."""
        version = tags[index]
        try:
            tag_sha = _run(
                ["git", "rev-list", "-n1", version], cwd=repo_path, env=env
            ).strip()
        except subprocess.CalledProcessError:
            return None
        if not tag_sha:
            return None

        # The same baseline action=create chose: the release before this one,
        # or the semver fallback when this is the first date-format release.
        since = tags[index - 1] if index > 0 else ""
        if not since and self.semver_tag_fallback:
            semver_tags = _get_semver_tags(repo_path, env=env)
            since = semver_tags[-1] if semver_tags else ""

        hotfix = self._hotfix_source(repo_path, version, tag_sha, since, env=env)
        if hotfix is None:
            return None
        return ReleaseVersion(
            version=version,
            head_sha=tag_sha,
            since=since,
            commit_count="0",
            authors="",
            in_flight=version,
            hotfix=hotfix,
        )

    def _hotfix_source(
        self,
        repo_path: Path,
        version: str,
        tag_sha: str,
        base_tag: str,
        *,
        env: dict[str, str],
    ) -> str | None:
        """Return the commits a hotfix tag was cherry-picked from, or empty.

        A hotfix tag sits on the last of a run of ``cherry-pick -x`` commits,
        one per fix commit, made directly on what production was built from:
        the base release's ``Release <base>`` commit, or the base tag itself
        when that commit never reached the tracked branch (see
        :meth:`_create_hotfix`).  The trailer alone is not enough, since anyone
        can land a cherry-pick on the tracked branch, so the run has to start
        on that base, and the tag must not be on the tracked branch's
        first-parent line, where every normal cut is and a hotfix never is: it
        only reaches the branch through its release's merge.  Returns the
        commits picked, oldest first, separated by whitespace, which is what
        :meth:`_create_hotfix` put in the version.  ``None`` when the clone
        cannot be deepened far enough to tell.
        """
        picks = self._recorded_picks(repo_path, version, tag_sha, base_tag, env=env)
        if picks is None:
            return None
        if not picks:
            return ""
        on_mainline = self._on_first_parent_line(repo_path, tag_sha, env=env)
        if on_mainline is None:
            return None
        return "" if on_mainline else " ".join(picks)

    def _existing_hotfix(
        self,
        repo_path: Path,
        version: str,
        base_tag: str,
        commit_shas: list[str],
        *,
        env: dict[str, str],
    ) -> tuple[str, str, str]:
        """Return what :meth:`_create_hotfix` returned when it cut *version*.

        Re-cherry-picking would mint a new SHA, so the tagged commit is
        identified by the trailers ``cherry-pick -x`` wrote instead: every pick
        between *base_tag* and the tag, so a request for only some of them
        does not read as the hotfix that was cut.

        :raises RuntimeError: If the tag is not a hotfix of exactly
            *commit_shas*, or the clone cannot be deepened far enough to tell.
        """
        tag_sha = _run(
            ["git", "rev-list", "-n1", version], cwd=repo_path, env=env
        ).strip()
        picked = self._recorded_picks(repo_path, version, tag_sha, base_tag, env=env)
        if picked is None:
            msg = (
                f"Tag {version!r} already exists at {tag_sha}, and the clone "
                "cannot be deepened far enough to tell which commits it was cut "
                "from. Refusing to overwrite it."
            )
            raise RuntimeError(msg)
        if len(picked) != len(commit_shas) or set(picked) != set(commit_shas):
            msg = (
                f"Tag {version!r} already exists at {tag_sha}, which is not a "
                f"hotfix of {', '.join(commit_shas)}. Refusing to overwrite it."
            )
            raise RuntimeError(msg)
        # The order they were picked in, which is what the version named and
        # what check rebuilds; ordering them again could differ.
        return tag_sha, base_tag, " ".join(picked)

    def _recorded_picks(
        self,
        repo_path: Path,
        version: str,
        tag_sha: str,
        base_tag: str,
        *,
        env: dict[str, str],
    ) -> list[str] | None:
        """Return :func:`_picks_on_base` for tag *version*, deepening until it can tell.

        A hotfix of several commits reaches further below its tag than the
        clone may hold, and reading the run as no hotfix there would rebuild
        its version without them.  ``None`` if deepening gets no further.
        """
        boundary: set[str] | None = None
        while (picks := _picks_on_base(repo_path, tag_sha, base_tag, env=env)) is None:
            shallow = _shallow_commits(repo_path, env=env)
            if shallow == boundary:
                return None
            boundary = shallow
            # Enough for the whole run below the tag in one go.  The tag itself
            # is fetched, since an unfinished hotfix is on no branch, and
            # deepening the branch with --tags does not reach below a tag the
            # clone already has.
            _run(
                [
                    "git",
                    "fetch",
                    f"--deepen={MAX_HOTFIX_COMMITS + 1}",
                    "origin",
                    f"refs/tags/{version}",
                ],
                cwd=repo_path,
                env=env,
            )
        return picks

    def _on_first_parent_line(
        self, repo_path: Path, sha: str, *, env: dict[str, str]
    ) -> bool | None:
        """Return whether *sha* is on the tracked branch's first-parent line.

        The line is walked newest first, so once it reaches an ancestor of
        *sha* it has passed every place *sha* could be.  Short of that, a
        shallow clone's line just stopped early, which proves nothing, so the
        clone is deepened until it does.  ``None`` if deepening gets no
        further.
        """
        oldest = ""
        while True:
            mainline = _run(
                ["git", "rev-list", "--first-parent", f"origin/{self.branch}"],
                cwd=repo_path,
                env=env,
            ).split()
            if sha in mainline:
                return True
            # Checked before giving up: deepening at the repository's first
            # commit adds nothing to the line but unshallows that commit.
            boundary = mainline[-1] in _shallow_commits(repo_path, env=env)
            if not boundary or _is_ancestor(repo_path, mainline[-1], sha, env=env):
                return False
            if mainline[-1] == oldest:
                return None
            oldest = mainline[-1]
            _run(
                ["git", "fetch", f"--deepen={self.clone_depth}", "origin", self.branch],
                cwd=repo_path,
                env=env,
            )

    def _compute_versions(
        self, repo_path: Path, tags: list[str], env: dict[str, str]
    ) -> list[ReleaseVersion]:
        latest_tag = tags[-1] if tags else None

        head_sha = _run(
            ["git", "rev-parse", f"origin/{self.branch}"],
            cwd=repo_path,
            env=env,
        ).strip()

        # An unfinished release is reported, never obeyed.  This used to pin
        # check to the in-flight version until the release was finished or
        # abandoned, which meant a single failed `action=finish` froze the
        # resource indefinitely: no new version, no new commits, no signal.
        # Superseding an in-flight release is `action=create`'s job.
        in_flight = _get_in_flight_release_version(repo_path, env=env) or ""
        # Every number ever cut, including abandoned ones, so none is reused.
        cut_versions = [*tags, *_get_abandoned_versions(repo_path, env=env)]

        # Pending hotfix requests win over the tracked branch.  They are how
        # the release bot tells the build job which commits to cherry-pick,
        # since triggering a Concourse job carries no parameters.  Every
        # pending request is one hotfix, so the version is the same for as long
        # as the same requests are pending.
        if hotfixes := _pending_hotfix_requests(repo_path, env=env):
            count, authors = _hotfix_commit_info(repo_path, hotfixes, env=env)
            return [
                ReleaseVersion(
                    version=_compute_next_version(cut_versions),
                    head_sha=hotfixes[-1],
                    since=latest_tag or "",
                    commit_count=str(count),
                    authors=authors,
                    in_flight=in_flight,
                    hotfix=" ".join(hotfixes),
                )
            ]

        if latest_tag:
            count, authors = _commit_info_range(
                repo_path, latest_tag, head_sha, env=env
            )
            if count == 0:
                # Nothing to release: either HEAD is the tagged commit, or the
                # only commits on top of the tag are this resource's own
                # release machinery.  Report the existing version, summarised
                # against the release *before* it so commit_count and authors
                # describe what that release contained.
                since = tags[-2] if len(tags) >= 2 else ""  # noqa: PLR2004
                if not since and self.semver_tag_fallback:
                    semver_tags = _get_semver_tags(repo_path, env=env)
                    if semver_tags:
                        since = semver_tags[-1]
                prior_count, prior_authors = _commit_info_range(
                    repo_path, since, head_sha, env=env
                )
                return [
                    ReleaseVersion(
                        version=latest_tag,
                        head_sha=head_sha,
                        since=since,
                        commit_count=str(prior_count),
                        authors=prior_authors,
                        in_flight=in_flight,
                    )
                ]
            since = latest_tag
        else:
            # No date-format tags yet — optionally anchor diff at latest semver tag.
            since = ""
            if self.semver_tag_fallback:
                semver_tags = _get_semver_tags(repo_path, env=env)
                if semver_tags:
                    since = semver_tags[-1]

            if since:
                count, authors = _commit_info_range(repo_path, since, head_sha, env=env)
            else:
                count, authors = _commit_info_all(repo_path, head_sha, env=env)

        next_version = _compute_next_version(cut_versions)
        return [
            ReleaseVersion(
                version=next_version,
                head_sha=head_sha,
                since=since,
                commit_count=str(count),
                authors=authors,
                in_flight=in_flight,
            )
        ]

    # ------------------------------------------------------------------
    # in (get)
    # ------------------------------------------------------------------

    def download_version(
        self,
        version: ReleaseVersion,
        destination_dir: Path,
        build_metadata: BuildMetadata,
        cache_bust: str = "",
    ) -> tuple[ReleaseVersion, dict[str, str]]:
        """Write release metadata to destination_dir.

        ``cache_bust`` is accepted and ignored.  Concourse caches a ``get``'s
        output by resource, version and params, and production state is not
        part of the version, so a get that needs it current passes a value
        that differs on every build (a timestamp, say) to force a fresh ``in``.

        Outputs:
        - version            plain version string
        - commits.json       structured commit list
        - checklist.md       GitHub Issue body (for use as body_file)
        - changelog_entry.md single Keep a Changelog entry for this version
        - production_version the release production is running, or empty
        - production_state   ``known``, ``none`` or ``unknown``
        """
        with (
            _git_ssh_env(self.private_key) as env,
            tempfile.TemporaryDirectory() as tmpdir,
        ):
            repo_path = Path(tmpdir) / "repo"
            _clone(
                self.uri,
                repo_path,
                env=env,
                depth=self.clone_depth,
                access_token=self.github_token,
            )
            commits = self._collect_commits(repo_path, version, env=env)
        production_version, production_state = self._production_status()

        destination_dir.mkdir(parents=True, exist_ok=True)
        (destination_dir / "version").write_text(version.version)
        (destination_dir / "since").write_text(version.since)
        (destination_dir / "in_flight").write_text(version.in_flight)
        (destination_dir / "hotfix").write_text(version.hotfix)
        (destination_dir / "production_version").write_text(production_version)
        (destination_dir / "production_state").write_text(production_state)
        (destination_dir / "commits.json").write_text(json.dumps(commits, indent=2))
        (destination_dir / "checklist.md").write_text(
            _build_checklist(version.version, commits)
        )
        (destination_dir / "changelog_entry.md").write_text(
            _build_changelog_entry(version.version, commits)
        )

        # Write .git/ref and .git/short_ref so downstream steps that expect the
        # same layout as the standard Concourse git resource can read the SHA.
        git_dir = destination_dir / ".git"
        git_dir.mkdir(exist_ok=True)
        (git_dir / "ref").write_text(version.head_sha)
        (git_dir / "short_ref").write_text(version.head_sha[:7])

        metadata = {
            "version": version.version,
            "commit_count": version.commit_count,
        }
        if version.in_flight:
            metadata["in_flight"] = version.in_flight
        if version.hotfix:
            metadata["hotfix"] = version.hotfix
        if production_version:
            metadata["production_version"] = production_version
        return version, metadata

    def _collect_commits(
        self, repo_path: Path, version: ReleaseVersion, env: dict[str, str]
    ) -> list[dict[str, Any]]:
        """Return enriched commit list between the previous tag and head_sha.

        A hotfix contains exactly the commits it was asked for, whatever sits
        between the previous release and them on the tracked branch.  They are
        listed newest first, like any other range.

        Only the tracked branch's first-parent line is listed; see
        :func:`_first_parent_commits`.
        """
        if version.hotfix:
            commits = []
            for sha in reversed(version.hotfix.split()):
                commits += _first_parent_commits(repo_path, f"{sha}^!", env=env)
            token = self.github_token
            if token and self.repository:
                commits = _enrich_with_github(commits, token, self.repository)
            return commits
        return self._collect_commits_range(
            repo_path, version.since, version.head_sha, env=env
        )

    def publish_new_version(  # noqa: PLR0913
        self,
        sources_dir: Path,
        build_metadata: BuildMetadata,
        *,
        action: Literal["create", "finish", "abandon"],
        repo_dir: str,
        version_file: str,
        commit_hash: str | None = None,
        require_request: bool = False,
    ) -> tuple[ReleaseVersion, dict[str, str]]:
        """Create or finish a release.

        action=create:
          1. Record the pre-bumpver HEAD SHA (this becomes the release tag).
          2. Create release/YYYY.MM.DD.N branch.
          3. Stage + commit dirty files (version bump from bump_version_task)
             and the changelog update in a single "Release YYYY.MM.DD.N" commit.
          4. Push branch and tag.

        action=create with commit_hash cuts a hotfix instead: production plus
        those commits, not the tracked branch.  ``commit_hash`` holds one or
        more commit SHAs separated by whitespace.  See :meth:`_create_hotfix`.

        action=finish:
          1. Fetch the configured branch and the release branch.
          2. Merge release/YYYY.MM.DD.N into the configured branch (--no-ff).
          3. Push, then delete the release branch from the remote.

        action=abandon:
          1. Refuse an empty version, a version that was never cut, and one
             with nothing in flight whose tag is still on the remote.  A
             version already abandoned is a no-op.
          2. Delete the release branch, and the version tag unless the release
             already reached production.  A deleted tag leaves an
             ``abandoned/<version>`` tag behind.
          3. Subsequent check calls compute the next version past it.

        action=abandon with require_request also refuses a version that no
        ``abandon-request/<version>`` tag names, and deletes that tag once the
        version is abandoned.  See :meth:`_abandon_requested_release`.

        ``repo_dir`` is the path within the Concourse workspace to the
        checked-out git repository (i.e. the ``get`` output directory name).
        This is intentionally distinct from the source-level ``repository``
        field (which holds ``owner/repo`` for GitHub API calls).
        """
        if action not in ("create", "finish", "abandon"):
            msg = (
                f"Invalid action '{action}'. Must be 'create', 'finish', or 'abandon'."
            )
            raise ValueError(msg)

        version_str = (sources_dir / version_file).read_text().strip()
        repo_path = sources_dir / repo_dir

        superseded = ""
        superseded_tag_kept = False
        abandoned_tag = ""
        hotfix = ""
        with _git_ssh_env(self.private_key) as env:
            _configure_git_identity(
                repo_path, self.git_user_name, self.git_user_email, env=env
            )
            if token := self.github_token:
                _configure_https_auth(repo_path, token, env=env)

            if action == "create":
                _refuse_abandoned_version(repo_path, version_str, env=env)
            if action == "create" and commit_hash:
                head_sha, since, hotfix = self._create_hotfix(
                    repo_path, version_str, commit_hash, env=env
                )
            elif action == "create":
                (
                    head_sha,
                    since,
                    superseded,
                    superseded_tag_kept,
                ) = self._create_release(repo_path, version_str, env=env)
            elif action == "finish":
                head_sha = self._finish_release(repo_path, version_str, env=env)
                # Concourse runs `in` on this version right after the put. An
                # empty `since` makes it list, and look up on GitHub, up to
                # the 50 newest commits on the tracked branch (about 80s on
                # xpro, for a result nothing reads). The parent bounds the
                # range to the merge commit, so a Concourse restart has far
                # less time to land mid-step and error a finished deploy.
                since = _first_parent_of(repo_path, head_sha, env=env)
            else:  # abandon
                head_sha, abandoned_tag = self._abandon_requested_release(
                    repo_path,
                    version_str,
                    env=env,
                    require_request=require_request,
                )
                since = ""

        metadata = {"version": version_str, "action": action}
        if action == "abandon":
            metadata["abandoned_tag"] = abandoned_tag
        if hotfix:
            metadata["hotfix"] = hotfix
        if superseded:
            metadata["superseded"] = superseded
            metadata["superseded_tag"] = "kept" if superseded_tag_kept else "deleted"
        return (
            ReleaseVersion(
                version=version_str,
                head_sha=head_sha,
                since=since,
                commit_count="0",
                authors="",
                # A freshly created release is, by definition, the one now in
                # flight; finishing or abandoning clears it.
                in_flight=version_str if action == "create" else "",
                hotfix=hotfix,
            ),
            metadata,
        )

    def _create_release(
        self,
        repo_path: Path,
        version: str,
        env: dict[str, str],
    ) -> tuple[str, str, str, bool]:
        """Create the release branch and version tag.

        Returns ``(pre_bump_sha, since_ref, superseded, superseded_tag_kept)``
        where *pre_bump_sha* is the HEAD SHA that was tagged, *since_ref* is
        the baseline ref used for commit range computation (previous
        date-format tag, semver fallback, or empty), *superseded* is the
        version of an earlier in-flight release that this one replaced (or
        empty), and *superseded_tag_kept* records whether that release's tag
        was left in place because it had already reached production.

        Version-bump file changes (from bump_version_task) and the changelog
        update go in a single "Release {version}" commit so that the entire
        release is one atomic unit.
        """
        branch_name = f"releases/{version}"

        _run(["git", "fetch", "origin", self.branch, "--tags"], cwd=repo_path, env=env)

        superseded, superseded_tag_kept = self._supersede_in_flight_release(
            repo_path, version, env=env
        )

        # Stash uncommitted changes (version-bump files from bump_version_task) after
        # fetch but before the hard reset.  git reset --hard discards working-tree
        # modifications; stashing here preserves them so they can be committed as
        # part of the release commit below.
        had_stash = bool(
            _run(["git", "status", "--porcelain"], cwd=repo_path, env=env).strip()
        )
        if had_stash:
            _run(
                [
                    "git",
                    "stash",
                    "push",
                    "--include-untracked",
                    "-m",
                    "bump_version_task changes",
                ],
                cwd=repo_path,
                env=env,
            )

        # Ensure we are on the correct branch and up-to-date with the remote
        # before capturing the pre-bump SHA; avoids tagging the wrong commit
        # if the workspace is in a detached-HEAD state.
        _run(["git", "checkout", self.branch], cwd=repo_path, env=env)
        _run(
            ["git", "reset", "--hard", f"origin/{self.branch}"],
            cwd=repo_path,
            env=env,
        )

        if had_stash:
            _run(["git", "stash", "pop"], cwd=repo_path, env=env)

        # The tag marks the last commit of the source that was cut for this
        # release — the HEAD of the tracked branch before any release machinery
        # runs.  This matches what was built and pushed to the container registry.
        pre_bump_sha = _run(
            ["git", "rev-parse", "HEAD"], cwd=repo_path, env=env
        ).strip()

        _run(
            ["git", "checkout", "-b", branch_name],
            cwd=repo_path,
            env=env,
        )

        # Collect commits for changelog (between last tag and pre-bump HEAD).
        prior_tags = _get_release_tags(repo_path, env=env)

        if version in prior_tags:
            # This "create" action is a retrigger of a release that already
            # completed -- e.g. Concourse re-running the job because new
            # commits landed on the tracked branch while the release was
            # still in flight, which changes commit_count/authors on an
            # otherwise-unchanged version and looks like a new resource
            # version to Concourse. Verify the existing tag points at the
            # commit we'd have tagged and treat that as already done --
            # skipping the branch push, commit-range/changelog work, and
            # re-tagging entirely, so a retrigger is a true no-op. A tag
            # that exists but points elsewhere is a genuine conflict, not
            # a retrigger -- surface it loudly.
            existing_tag_sha = _run(
                ["git", "rev-list", "-n1", version], cwd=repo_path, env=env
            ).strip()
            if existing_tag_sha != pre_bump_sha:
                msg = (
                    f"Tag {version!r} already exists at {existing_tag_sha}, which "
                    f"does not match the commit being released ({pre_bump_sha}). "
                    "Refusing to overwrite an existing tag with different content."
                )
                raise RuntimeError(msg)
            # since_ref must be the release *before* this one -- prior_tags[-1]
            # would be `version` itself here, since it's already the latest tag.
            idx = prior_tags.index(version)
            since_ref = prior_tags[idx - 1] if idx > 0 else ""
            if not since_ref and self.semver_tag_fallback:
                semver_tags = _get_semver_tags(repo_path, env=env)
                since_ref = semver_tags[-1] if semver_tags else ""
            return pre_bump_sha, since_ref, superseded, superseded_tag_kept

        if prior_tags:
            since_ref = prior_tags[-1]
        elif self.semver_tag_fallback:
            semver_tags = _get_semver_tags(repo_path, env=env)
            since_ref = semver_tags[-1] if semver_tags else ""
        else:
            since_ref = ""
        commits = self._collect_commits_range(
            repo_path, since_ref, pre_bump_sha, env=env
        )
        self._commit_and_push_cut(
            repo_path, version, branch_name, pre_bump_sha, commits, env=env
        )
        return pre_bump_sha, since_ref, superseded, superseded_tag_kept

    def _commit_and_push_cut(  # noqa: PLR0913
        self,
        repo_path: Path,
        version: str,
        branch_name: str,
        tag_sha: str,
        commits: list[dict[str, Any]],
        *,
        env: dict[str, str],
    ) -> None:
        """Commit the version bump and changelog, then push the branch and tag.

        The tag goes on *tag_sha*, the source that was cut, not on the
        ``Release`` commit added on top of it.
        """
        # Stage only already-tracked modified files (from bump_version_task).
        # Using `git add -u` instead of `git add -A` avoids accidentally
        # staging untracked build artefacts or temporary files.
        staged_any = False
        if _run(["git", "status", "--porcelain"], cwd=repo_path, env=env).strip():
            _run(["git", "add", "-u"], cwd=repo_path, env=env)
            staged_any = True

        if self.changelog_style:
            self._stage_changelog(repo_path, version, commits, env=env)
            staged_any = True

        if staged_any:
            _run(
                ["git", "commit", "-m", f"Release {version}"],
                cwd=repo_path,
                env=env,
            )

        _run_push(["git", "push", "origin", branch_name], cwd=repo_path, env=env)
        _run(
            ["git", "tag", "-a", version, "-m", f"Release {version}", tag_sha],
            cwd=repo_path,
            env=env,
        )
        _run_push(
            ["git", "push", "origin", f"refs/tags/{version}"],
            cwd=repo_path,
            env=env,
        )

    def _create_hotfix(
        self,
        repo_path: Path,
        version: str,
        commit_hash: str,
        *,
        env: dict[str, str],
    ) -> tuple[str, str, str]:
        """Cut *version* as production plus the commits in *commit_hash*.

        *commit_hash* is one or more commit SHAs separated by whitespace, at
        most :data:`MAX_HOTFIX_COMMITS`.  They are picked in the tracked
        branch's ancestry order, whatever order they were given in, because
        several commits of one fix touch the same lines and a later pick can
        conflict with a commit that comes after it.  Commits unrelated to each
        other are picked in SHA order.

        Every commit is resolved before any request is spent or any pick
        starts, so a typo in one cannot leave the others half done.

        Returns ``(tag_sha, since_ref, hotfix)``: the last cherry-picked
        commit, which is the one tagged, the production release it was cut
        from, and the full SHAs picked, oldest first, separated by whitespace.

        A hotfix cannot be cut from the tracked branch the way a normal release
        is.  That branch almost always holds unreleased work, and the fix is
        usually already merged into it, so cherry-picking onto its HEAD either
        ships everything unreleased alongside the fix or fails outright on an
        empty cherry-pick.

        An in-flight release is refused rather than superseded: it is usually
        the release being worked around, and discarding it is not what someone
        asking for a hotfix means.

        :raises RuntimeError: If another release is in flight, there is no
            release to hotfix, production cannot be confirmed to be running the
            latest release, *commit_hash* is already in production, or the
            cherry-pick or version bump does not apply.
        """
        branch_name = f"releases/{version}"
        _run(["git", "fetch", "origin", self.branch, "--tags"], cwd=repo_path, env=env)

        commit_shas = _resolve_hotfix_commits(repo_path, commit_hash, env=env)
        # Every request is spent, whether or not the cut then succeeds: one
        # left behind would make every later check offer this hotfix again.
        _consume_hotfix_requests(repo_path, commit_shas, env=env)
        if len(commit_shas) > MAX_HOTFIX_COMMITS:
            msg = (
                f"A hotfix carries at most {MAX_HOTFIX_COMMITS} commits and "
                f"{len(commit_shas)} were requested. A hotfix is production "
                "plus a fix; release normally instead."
            )
            raise RuntimeError(msg)
        commit_shas = _order_by_ancestry(repo_path, commit_shas, env=env)
        hotfix = " ".join(commit_shas)

        in_flight = _get_in_flight_release_version(repo_path, env=env)
        if in_flight and in_flight != version:
            msg = (
                f"Release {in_flight} is in flight. Finish or abandon it before "
                f"cutting hotfix {version}."
            )
            raise RuntimeError(msg)

        tags = _get_release_tags(repo_path, env=env)
        prior_tags = [tag for tag in tags if tag != version]
        if not prior_tags:
            msg = f"There is no release to hotfix: {self.branch} has no release tags."
            raise RuntimeError(msg)
        base_tag = prior_tags[-1]

        if version in tags:
            # A retrigger of a cut that completed.  Its base is the release
            # just before it, as when it was cut, not the newest: a release
            # cut since would be no base of it.
            index = tags.index(version)
            base_tag = tags[index - 1] if index > 0 else base_tag
            return self._existing_hotfix(
                repo_path, version, base_tag, commit_shas, env=env
            )
        if in_flight == version:
            self._clear_partial_cut(repo_path, version, env=env)

        if self._production_state(base_tag) is not True:
            msg = (
                f"Cannot confirm that production is running {base_tag}, the latest "
                f"release: GitHub reports no successful {self.production_environment}"
                " deployment of it, or could not be asked. A hotfix is cut from "
                "what production runs, so this will not guess."
            )
            raise RuntimeError(msg)
        base_sha = self._production_commit(repo_path, base_tag, env=env)

        _refuse_shipped_commits(repo_path, commit_shas, base_sha, base_tag, env=env)

        # Set the bump_version_task changes aside so the tree is clean for the
        # checkout and cherry-pick, then put them back on top.
        had_stash = bool(
            _run(["git", "status", "--porcelain"], cwd=repo_path, env=env).strip()
        )
        if had_stash:
            _run(
                [
                    "git",
                    "stash",
                    "push",
                    "--include-untracked",
                    "-m",
                    "bump_version_task changes",
                ],
                cwd=repo_path,
                env=env,
            )
        _run(["git", "checkout", "-b", branch_name, base_sha], cwd=repo_path, env=env)

        for index, commit_sha in enumerate(commit_shas, start=1):
            tag_sha = _cherry_pick(
                repo_path,
                commit_sha,
                onto=base_tag,
                position=(index, len(commit_shas)),
                env=env,
            )

        if had_stash:
            try:
                _run(["git", "stash", "pop"], cwd=repo_path, env=env)
            except subprocess.CalledProcessError as exc:
                msg = (
                    f"The version bump from bump_version_task does not apply to "
                    f"{base_tag}: the version files on {self.branch} have diverged "
                    "from production's."
                )
                raise RuntimeError(msg) from exc

        commits = self._collect_commits_range(repo_path, base_tag, tag_sha, env=env)
        self._commit_and_push_cut(
            repo_path, version, branch_name, tag_sha, commits, env=env
        )
        return tag_sha, base_tag, hotfix

    def _production_commit(
        self, repo_path: Path, release_tag: str, *, env: dict[str, str]
    ) -> str:
        """Return the commit production was built from for *release_tag*.

        That is the release's ``Release <version>`` commit (the tag plus its
        version bump) rather than the tag, which marks the source before the
        bump.  Falls back to the tag when that commit is not on the tracked
        branch, e.g. a release that shipped but never finished.
        """
        tag_sha = _run(
            ["git", "rev-list", "-n1", release_tag], cwd=repo_path, env=env
        ).strip()
        log = _run(
            [
                "git",
                "log",
                "--ancestry-path",
                "--format=%H %P%x09%s",
                f"{tag_sha}..origin/{self.branch}",
            ],
            cwd=repo_path,
            env=env,
        )
        for line in log.splitlines():
            shas, _, subject = line.partition("\t")
            sha, *parents = shas.split()
            if parents[:1] == [tag_sha] and subject == f"Release {release_tag}":
                return sha
        return tag_sha

    def _supersede_in_flight_release(
        self, repo_path: Path, version: str, *, env: dict[str, str]
    ) -> tuple[str, bool]:
        """Supersede an older in-flight release.

        Returns ``(superseded_version, tag_kept)``, or ``("", False)`` when
        there was nothing to supersede.

        Cutting a new release supersedes one still in flight.  Left in place,
        its branch keeps reporting a release that will never finish.

        Its *tag*, though, is only safe to remove if the release never
        shipped.  A release whose ``action=finish`` failed after a successful
        production deploy is still in flight by this definition, and its tag
        is the only thing tying what production is running back to a commit —
        so a shipped release keeps its tag and loses only its branch.  That
        also leaves the tag as the ``since`` boundary for this new release,
        which is correct: its contents are already live.

        Re-cutting the version that is *already* in flight deletes nothing
        *provided that cut completed* — see :meth:`_clear_partial_cut` for the
        case where it did not.

        Only an *older* release is ever superseded.  ``create`` binds the
        version Concourse resolved when the build was scheduled, so a delayed
        or concurrent build can carry a version older than the release now in
        flight; letting it proceed would delete a newer release's refs and
        replace them with an older cut.

        :raises RuntimeError: If the superseded refs are still present on the
            remote afterwards.
        """
        in_flight = _get_in_flight_release_version(repo_path, env=env)
        if not in_flight:
            return "", False
        if in_flight == version:
            self._clear_partial_cut(repo_path, version, env=env)
            return "", False
        if _parse_version_tuple(in_flight) > _parse_version_tuple(version):
            msg = (
                f"Refusing to supersede release {in_flight!r} with the older "
                f"version {version!r}. This build resolved its version before "
                f"{in_flight} was cut; re-run it against a current check."
            )
            raise RuntimeError(msg)
        tag_kept = self._reached_production(in_flight)
        self._abandon_release(repo_path, in_flight, env=env, delete_tag=not tag_kept)
        _assert_refs_deleted(
            repo_path,
            branch=f"releases/{in_flight}",
            tag=None if tag_kept else in_flight,
            env=env,
        )
        if not tag_kept:
            # The abandoned tag is gone from the remote but still present
            # locally, where _get_release_tags reads from when picking the
            # since boundary below.
            with suppress(subprocess.CalledProcessError):
                _run(["git", "tag", "-d", in_flight], cwd=repo_path, env=env)
        # An abandon requested for the superseded release has nothing left to
        # cancel, and no later build binds that version, so nothing else would
        # ever consume the request.  Best-effort: a survivor is only clutter.
        _delete_remote_ref(
            repo_path,
            f"refs/tags/{ABANDON_REQUEST_TAG_PREFIX}{in_flight}",
            env=env,
        )
        return in_flight, tag_kept

    def _finish_release(
        self, repo_path: Path, version: str, env: dict[str, str]
    ) -> str:
        """Merge the release branch into the configured tracked branch.

        Returns the merge commit SHA.

        Idempotent: if the release branch is already gone from the remote the
        release has been finished (or abandoned) and there is nothing to do,
        so this returns the current tip of the tracked branch instead of
        failing.  That matters because the production job can legitimately
        re-run without a new release — callers should therefore treat a raised
        error here as a real, unfinished release rather than routine noise to
        swallow.
        """
        branch_name = f"releases/{version}"

        if not _remote_branch_exists(repo_path, branch_name, env=env):
            _run(["git", "fetch", "origin", self.branch], cwd=repo_path, env=env)
            return _run(
                ["git", "rev-parse", f"origin/{self.branch}"],
                cwd=repo_path,
                env=env,
            ).strip()

        # Plain `git fetch origin <name>` only creates a `refs/remotes/origin/<name>`
        # tracking ref if one is already configured for that name. The checkout's
        # git config only tracks `self.branch` (set up by the initial `git`
        # resource get), so a release branch fetched here for the first time
        # would land in FETCH_HEAD with no ref pointing at it -- `origin/<name>`
        # then fails to resolve at all ("not something we can merge"), not a
        # real merge conflict. An explicit refspec sidesteps this regardless of
        # what the checkout's pre-existing remote config looks like.
        _run(
            [
                "git",
                "fetch",
                "origin",
                self.branch,
                f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}",
            ],
            cwd=repo_path,
            env=env,
        )
        _run(["git", "checkout", self.branch], cwd=repo_path, env=env)
        _run(
            ["git", "reset", "--hard", f"origin/{self.branch}"],
            cwd=repo_path,
            env=env,
        )
        _run(
            ["git", "merge", "--no-ff", "--no-commit", f"origin/{branch_name}"],
            cwd=repo_path,
            env=env,
        )
        # No MERGE_HEAD means the branch was already merged: an earlier finish
        # pushed the merge and then failed to delete the branch.  There is
        # nothing to commit, and pushing the unchanged branch is a no-op.
        if _merge_in_progress(repo_path, env=env):
            _drop_what_the_release_commit_consumed(
                repo_path, f"origin/{branch_name}", version, env=env
            )
            _run(
                ["git", "commit", "-q", "-m", f"Merge releases/{version}"],
                cwd=repo_path,
                env=env,
            )
        _run_push(["git", "push", "origin", self.branch], cwd=repo_path, env=env)
        # Remove the release branch so subsequent check calls no longer
        # see a release as in-flight.
        _run_push(
            ["git", "push", "origin", "--delete", branch_name],
            cwd=repo_path,
            env=env,
        )
        return _run(["git", "rev-parse", "HEAD"], cwd=repo_path, env=env).strip()

    def _abandon_release(
        self,
        repo_path: Path,
        version: str,
        env: dict[str, str],
        *,
        delete_tag: bool = True,
    ) -> str:
        """Delete the in-flight release branch, and by default its version tag.

        Cancels a release that was cut but never finalised.  After abandonment
        ``check`` sees no in-flight branch and offers the next version, allowing
        a corrected release to be cut from the same commits.  That version is
        never this one: a deleted tag is first recorded as
        ``abandoned/<version>``, which ``check`` counts and ``create`` refuses.

        *delete_tag* is ``False`` when superseding a release that already
        reached production — its tag is the only marker of what is running
        there, so it must outlive the branch.

        Deleting a ref is best-effort: a ``CalledProcessError`` from the push
        is silenced so the operation is idempotent — abandoning an
        already-abandoned release (or one where the branch/tag was already
        deleted) is safe.

        This is the primitive.  An abandon an operator asked for goes through
        :meth:`_abandon_requested_release`, which decides what may be deleted.

        :raises RuntimeError: If the tag was meant to go and is still on the
            remote afterwards.  The branch is then left alone, because the
            alternative state cannot be retried out of.
        """
        branch_name = f"releases/{version}"
        _run(["git", "fetch", "origin", "--tags"], cwd=repo_path, env=env)
        # Tag first, and the branch only once the tag is confirmed gone.
        # Deleting a ref is best-effort so that an already-absent one is not an
        # error, which on its own would let a *failed* tag deletion be followed
        # by a successful branch deletion -- leaving exactly the
        # branch-gone-with-tag-present state _abandon_requested_release
        # refuses, which no retry could ever clear.  Stopping here instead
        # leaves both refs in place, so the release is still in flight and the
        # abandon can simply be run again.
        if delete_tag:
            # Before anything is deleted, so a failed push leaves the release
            # in flight and the abandon retryable.
            _record_abandoned_version(repo_path, version, env=env)
            _delete_remote_ref(repo_path, f"refs/tags/{version}", env=env)
            if _remote_tag_exists(repo_path, version, env=env):
                msg = (
                    f"Could not delete the {version} tag from the remote, so "
                    f"{branch_name} has been left in place. With the branch "
                    "gone and the tag still there, every retry of this abandon "
                    "would be refused."
                )
                raise RuntimeError(msg)
        _delete_remote_ref(repo_path, branch_name, env=env)
        return _run(
            ["git", "rev-parse", f"origin/{self.branch}"],
            cwd=repo_path,
            env=env,
        ).strip()

    def _abandon_requested_release(
        self,
        repo_path: Path,
        version: str,
        *,
        env: dict[str, str],
        require_request: bool = False,
    ) -> tuple[str, str]:
        """Abandon *version* on request, guarding what that is allowed to delete.

        Returns ``(tracked_branch_sha, abandoned_tag)``, where *abandoned_tag*
        is the put metadata value: ``kept``, ``deleted``, or
        ``already-abandoned`` when an earlier abandon did the work and this one
        changed nothing.

        An abandon job cannot bind only a release that is in flight.
        ol-infrastructure's ``abandon-<app>-release`` gets this resource with
        no ``passed``, so it takes whichever version is latest, and every
        ``put`` publishes one.  The version handed to this action may therefore
        not be the release the operator has in mind, and the tag is the only
        thing tying what production runs back to a commit.

        So the tag is only ever deleted for a release that is in flight and
        that never shipped, which is the same distinction
        :meth:`_supersede_in_flight_release` draws before it deletes anything.
        A release whose production deploy succeeded and whose ``action=finish``
        then failed is still in flight, and keeps its tag.

        A version with neither its branch nor its tag on the remote is either
        one this resource already abandoned, which leaves an
        ``abandoned/<version>`` tag, or one that was never cut.  The first is a
        no-op, so a retried abandon stays green.  The second is refused: it is
        what an abandon job binds when ``check`` has moved past the in-flight
        release to the next version, and passing it quietly let the release
        the operator meant to cancel, and its gate issue, survive a build
        that reported success.  Pass the ``in_flight`` file as
        ``version_file`` to name the release that is actually in flight.

        Even the ``in_flight`` file can name a release the operator never
        meant: one cut between the request and this build's check, e.g. by a
        supersede.  With *require_request*, the version must also be named by
        an ``abandon-request/<version>`` tag, which whoever asked for the
        abandon pushes before triggering the job.  Nothing is deleted without
        one, and the request is deleted only once the release branch is
        confirmed gone, so a re-run of a failed build still finds it.  A
        re-run of a finished abandon deletes nothing and needs no request:
        the first run consumed it, and the re-run has to reach the issue put
        again.

        :raises RuntimeError: If *version* is empty, if *require_request* is
            set and no request names *version*, if nothing is in flight for
            *version* while its tag is still on the remote, or if *version*
            was never cut.  There is no release to cancel, so the request was
            made against the wrong version.
        """
        if not version:
            msg = (
                "Refusing to abandon: the version file is empty, so no release "
                "is in flight and there is nothing to cancel."
            )
            raise RuntimeError(msg)
        return self._abandon_unless_guarded(
            repo_path, version, env=env, require_request=require_request
        )

    def _abandon_unless_guarded(
        self,
        repo_path: Path,
        version: str,
        *,
        env: dict[str, str],
        require_request: bool,
    ) -> tuple[str, str]:
        """Apply :meth:`_abandon_requested_release`'s guards, then abandon.

        The no-op and the refusals that need no request come first, so a
        finished abandon stays a no-op without one; the request is checked
        only on the path that deletes refs.
        """
        _run(["git", "fetch", "origin", "--tags"], cwd=repo_path, env=env)
        branch_name = f"releases/{version}"
        request = f"{ABANDON_REQUEST_TAG_PREFIX}{version}"
        in_flight = _remote_branch_exists(repo_path, branch_name, env=env)
        tagged = _remote_tag_exists(repo_path, version, env=env)
        if not in_flight and not tagged:
            tombstone = f"{ABANDONED_TAG_PREFIX}{version}"
            if _remote_tag_exists(repo_path, tombstone, env=env):
                print(  # noqa: T201
                    f"[release] {version} was already abandoned ({tombstone}); "
                    "nothing to do",
                    file=sys.stderr,
                )
                if require_request:
                    # A request the first run failed to delete, if any.
                    _consume_abandon_request(repo_path, request, env=env)
                head_sha = _run(
                    ["git", "rev-parse", f"origin/{self.branch}"],
                    cwd=repo_path,
                    env=env,
                ).strip()
                return head_sha, "already-abandoned"
            msg = (
                f"Refusing to abandon {version!r}: it was never cut. Neither "
                f"{branch_name} nor the {version} tag is on the remote, and "
                f"there is no {tombstone} tag from an earlier abandon. This is "
                "most likely the next version check offers rather than the "
                "release in flight; abandon the version in the `in_flight` "
                "file instead."
            )
            raise RuntimeError(msg)
        if not in_flight and tagged:
            msg = (
                f"Refusing to abandon {version!r}: it is not in flight. "
                f"{branch_name} is gone from the remote while the {version} "
                "tag is still there, so there is no release to cancel -- most "
                "likely this release was finished, and its tag is the only "
                "thing tying what production runs back to a commit."
            )
            raise RuntimeError(msg)
        if require_request and not _remote_tag_exists(repo_path, request, env=env):
            msg = (
                f"Refusing to abandon {version!r}: no {request} tag asks for "
                "it. Either the abandon was requested for a different release, "
                "for example one this release superseded, or nobody requested "
                "it. `/doof abandon` requests the release it sees in flight."
            )
            raise RuntimeError(msg)
        if require_request and not tagged:
            # A partial cut: _record_abandoned_version writes no tombstone for
            # an untagged version, so check would offer this number again and
            # a request that outlived this abandon would bind the new cut.
            # Retiring the number makes a surviving request inert and keeps a
            # re-run of this abandon a no-op.
            _record_abandoned_partial_cut(repo_path, version, env=env)
        tag_kept = self._reached_production(version)
        head_sha = self._abandon_release(
            repo_path, version, env=env, delete_tag=not tag_kept
        )
        # _abandon_release deletes the branch best-effort.  A deletion the
        # remote rejected must fail the put: the release is still in flight,
        # and the issue put that follows would otherwise close its gate issue.
        _assert_refs_deleted(repo_path, branch=branch_name, tag=None, env=env)
        if require_request:
            _consume_abandon_request(repo_path, request, env=env)
        return head_sha, "kept" if tag_kept else "deleted"

    def _clear_partial_cut(
        self, repo_path: Path, version: str, *, env: dict[str, str]
    ) -> None:
        """Delete a ``releases/<version>`` branch left behind by a failed cut.

        ``_create_release`` pushes the branch *before* the tag, so a failed tag
        push leaves the branch present with no tag.  That state looks like an
        in-flight release of the very version being cut, but it is not a
        completed one: the genuine retrigger path is guarded by ``version in
        prior_tags`` further down and never reaches this method.

        Left alone, the stale branch holds the previous attempt's release
        commit, so this run's push of a freshly built branch is rejected as a
        non-fast-forward and every retry fails identically.  Deleting it lets
        the cut start clean.  The tag is untouched — there isn't one, which is
        precisely what identifies this state.

        A pending ``abandon-request/<version>`` wins over the retried cut.
        Someone asked to cancel this version while the partial branch was in
        flight; re-cutting the same version number here would hand that
        request a release nobody asked to abandon.  The cut is refused
        instead.  The queued abandon then deletes the partial branch, records
        ``abandoned/<version>`` so the number is never offered again, and
        consumes the request.

        :raises RuntimeError: If an abandon request names *version*.
        """
        if version in _get_release_tags(repo_path, env=env):
            return
        branch_name = f"releases/{version}"
        request = f"{ABANDON_REQUEST_TAG_PREFIX}{version}"
        if _remote_tag_exists(repo_path, request, env=env):
            msg = (
                f"Refusing to re-cut {version!r}: {branch_name} is a partial cut "
                f"and {request} asks for it to be abandoned. Let the abandon "
                "run, which retires this number, then cut the next version. "
                "If the request is stale, delete the tag and re-run this cut."
            )
            raise RuntimeError(msg)
        print(  # noqa: T201
            f"[release] {branch_name} exists with no {version} tag — clearing a "
            "partially-created release before re-cutting it",
            file=sys.stderr,
        )
        _run_push(
            ["git", "push", "origin", "--delete", branch_name],
            cwd=repo_path,
            env=env,
        )
        _assert_refs_deleted(repo_path, branch=branch_name, tag=None, env=env)

    def _reached_production(self, version: str) -> bool:
        """Return True if *version* has a successful production deployment.

        Distinguishes the two ways a release can still be in flight, which
        look identical in git: one that was cut and never shipped (safe to
        discard entirely) and one that shipped but whose ``action=finish``
        never completed (its tag marks live code and must be kept).

        Errs toward ``True`` — treat the release as shipped — whenever the
        answer cannot be established, including when the resource has no
        GitHub credentials or repository configured.  Keeping a tag that
        turns out to be unnecessary is recoverable; deleting the only
        reference to what production is running is not.
        """
        return self._production_state(version) is not False

    def _production_state(self, version: str) -> bool | None:
        """Return whether *version* has a successful production deployment.

        ``None`` when the answer cannot be established: no GitHub credentials
        or ``repository`` configured, or the API call failed.  Callers choose
        which way to err -- superseding keeps the tag, a hotfix refuses.
        """
        token = self.github_token
        if not (token and self.repository):
            return None
        try:
            deployments = (
                Github(auth=Auth.Token(token))
                .get_repo(self.repository)
                .get_deployments(ref=version, environment=self.production_environment)
            )
            return any(
                status.state == "success"
                for deployment in deployments
                for status in deployment.get_statuses()
            )
        except Exception:
            print(  # noqa: T201
                f"[release] could not confirm whether {version} reached "
                f"{self.production_environment}",
                file=sys.stderr,
            )
            return None

    def _production_version(self) -> str:
        """Return the release production is running, or ``""`` when unknown.

        See :meth:`_production_status`, which this wraps.
        """
        return self._production_status()[0]

    def _production_status(self) -> tuple[str, str]:
        """Return ``(version, state)`` for what production is running.

        ``state`` says why ``version`` is empty, which the version alone cannot:

        - ``known``    ``version`` is the release production is running.
        - ``none``     the deployment history was read in full and production
                       has never had a successful deployment.
        - ``unknown``  it could not be established.

        The version is the ref of the ``production_environment`` deployment
        whose success was reported most recently, among the newest
        ``_PRODUCTION_SCAN_LIMIT`` deployments.  Ordered by when the deploy
        succeeded, not by version or by when it started: re-running an older
        production build rolls production back, and two overlapping deploys
        leave production on whichever finished last.  A deployment that never
        succeeded (a failed or still-running deploy) changed nothing.

        This will not guess.  The state is
        ``unknown`` when there are no credentials or ``repository``, the API
        call fails, nothing in a *truncated* window succeeded, the latest
        success has since been superseded by a non-success status on the same
        deployment, two different refs share the latest success timestamp, or
        the latest success's ref is not a release version (something other than
        a release deployed production).  It is ``none`` only when the whole
        history fits in the window and holds no success.

        The window is by creation order, so a deploy that started before the
        newest ``_PRODUCTION_SCAN_LIMIT`` and finished after all of them is
        missed.  That takes that many Production deploys starting while one
        runs; Production deploys are not meant to overlap at all.
        """
        token = self.github_token
        if not (token and self.repository):
            return "", "unknown"
        # (success time, ref, latest status of that deployment) per success.
        successes: list[tuple[datetime, str, str]] = []
        truncated = False
        try:
            deployments = (
                Github(auth=Auth.Token(token))
                .get_repo(self.repository)
                .get_deployments(environment=self.production_environment)
            )
            # Newest first, so the window is the most recent deploys.
            for index, deployment in enumerate(deployments):
                if index == _PRODUCTION_SCAN_LIMIT:
                    truncated = True
                    break
                statuses = list(deployment.get_statuses())
                succeeded = [s.created_at for s in statuses if s.state == "success"]
                if succeeded:
                    current = max(statuses, key=lambda s: s.created_at).state
                    successes.append((max(succeeded), deployment.ref, current))
        except Exception:
            print(  # noqa: T201
                f"[release] could not determine what {self.production_environment}"
                " is running",
                file=sys.stderr,
            )
            return "", "unknown"
        if not successes:
            return "", "unknown" if truncated else "none"
        latest = max(when for when, _, _ in successes)
        winners = {(ref, current) for when, ref, current in successes if when == latest}
        if len(winners) != 1:
            return "", "unknown"
        ((ref, current),) = winners
        if current != "success" or not VERSION_PATTERN.match(ref):
            return "", "unknown"
        return ref, "known"

    def _collect_commits_range(
        self, repo_path: Path, since_ref: str, until_ref: str, env: dict[str, str]
    ) -> list[dict[str, Any]]:
        """Return enriched commit list between two refs.

        First-parent only; see :func:`_first_parent_commits`.  Commits
        *since_ref* already carries as a hotfix are left out; see
        :func:`_already_picked`.
        """
        range_spec = f"{since_ref}..{until_ref}" if since_ref else until_ref
        commits = _first_parent_commits(
            repo_path,
            range_spec,
            env=env,
            exclude=_already_picked(repo_path, since_ref, until_ref, env=env),
        )

        token = self.github_token
        if token and self.repository:
            commits = _enrich_with_github(commits, token, self.repository)

        return commits

    def _stage_changelog(
        self,
        repo_path: Path,
        version: str,
        commits: list[dict[str, Any]],
        env: dict[str, str],
    ) -> None:
        """Write / update the changelog file and stage it for the release commit."""
        entry = _build_changelog_entry(version, commits)

        if self.changelog_style == "cumulative":
            changelog_path = repo_path / self.changelog_file
            _update_cumulative_changelog(changelog_path, entry)
            _run(["git", "add", str(changelog_path)], cwd=repo_path, env=env)
        else:
            # per_release: write releases/RELEASE_<version>.md
            releases_dir = repo_path / self.changelog_dir
            releases_dir.mkdir(parents=True, exist_ok=True)
            release_file = releases_dir / f"RELEASE_{version}.md"
            release_file.write_text(entry)
            _run(["git", "add", str(release_file)], cwd=repo_path, env=env)


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


@contextmanager
def _git_ssh_env(private_key: str | None) -> Iterator[dict[str, str]]:
    """Yield an env dict with GIT_SSH_COMMAND set for the given private key.

    When private_key is None, yields a copy of the current environment
    unchanged so callers can unconditionally use the env dict.
    """
    base_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if not private_key:
        yield base_env
        return

    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write(private_key)
        key_file = f.name

    Path(key_file).chmod(0o600)
    try:
        env = {
            **base_env,
            "GIT_SSH_COMMAND": f"ssh -i {key_file} -o StrictHostKeyChecking=accept-new",
        }
        yield env
    finally:
        Path(key_file).unlink(missing_ok=True)


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    redact: str | None = None,
) -> str:
    """Run a subprocess command and return stdout as a string.

    Raises subprocess.CalledProcessError on non-zero exit, with stderr
    included in the error message.

    *redact* — if provided, this value is replaced with ``***`` in the
    CalledProcessError's cmd, stdout, and stderr so that secrets embedded in
    the command line (e.g. a token in an HTTPS remote URL) do not leak via
    exception messages or tracebacks.
    """
    result = subprocess.run(  # noqa: S603
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        stdout = result.stdout
        stderr = result.stderr
        error_cmd = cmd
        if redact:
            stdout = stdout.replace(redact, "***")
            stderr = stderr.replace(redact, "***")
            error_cmd = [arg.replace(redact, "***") for arg in cmd]
        if stderr:
            print(f"[git stderr] {stderr.rstrip()}", file=sys.stderr)  # noqa: T201
        if stdout:
            print(f"[git stdout] {stdout.rstrip()}", file=sys.stderr)  # noqa: T201
        raise subprocess.CalledProcessError(
            result.returncode, error_cmd, stdout, stderr
        )
    return result.stdout


def _run_push(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run a ``git push``, retrying when GitHub itself fails it.

    A release's pushes are not cheap to lose: a cut that dies between the
    branch and the tag push leaves a stranded ``releases/<version>`` branch
    and a release nobody sees until someone re-runs it.  GitHub sometimes
    rejects a push with ``remote: fatal error in commit_refs_rules`` or a 5xx,
    so a push whose stderr says the *remote* failed is tried again, up to
    ``_PUSH_ATTEMPTS`` times in all.  Any other failure (a 403, a rejected
    non-fast-forward) is raised at once, as is the last attempt's.

    Repeating a push is safe: one the remote did apply before it reported the
    error comes back as up to date, and a ref delete that already happened
    fails with "unable to delete", which is not retried.
    """
    for attempt in range(1, _PUSH_ATTEMPTS + 1):
        try:
            return _run(cmd, cwd=cwd, env=env)
        except subprocess.CalledProcessError as exc:
            if attempt == _PUSH_ATTEMPTS or not _TRANSIENT_PUSH_ERROR.search(
                str(exc.stderr or "")
            ):
                raise
            print(  # noqa: T201
                f"[release] push failed on the remote (attempt {attempt} of "
                f"{_PUSH_ATTEMPTS}); retrying in {_PUSH_RETRY_DELAY}s",
                file=sys.stderr,
            )
            time.sleep(_PUSH_RETRY_DELAY)
    raise AssertionError  # pragma: no cover - the loop returns or raises


def _clone(
    uri: str,
    target: Path,
    *,
    env: dict[str, str],
    depth: int = _DEFAULT_CLONE_DEPTH,
    access_token: str | None = None,
) -> None:
    """Shallow-clone uri into target, fetching all tags.

    *depth* defaults to ``_DEFAULT_CLONE_DEPTH``.  Pass ``depth=0`` for a
    full clone, which is more reliable when the previous release tag is older
    than the shallow history.

    *access_token* is embedded in the clone URL when *uri* is HTTPS, so that
    private repositories can be read without an SSH key.  It is redacted from
    any error output.
    """
    depth_args = [f"--depth={depth}"] if depth > 0 else []
    _run(
        [
            "git",
            "clone",
            *depth_args,
            "--no-single-branch",
            _authed_uri(uri, access_token),
            str(target),
        ],
        env=env,
        redact=access_token,
    )
    tag_depth_args = [f"--depth={depth}"] if depth > 0 else []
    _run(["git", "fetch", "--tags", *tag_depth_args], cwd=target, env=env)


def _get_release_tags(repo_path: Path, *, env: dict[str, str]) -> list[str]:
    """Return all YYYY.MM.DD.N tags in the repository, sorted oldest-first."""
    output = _run(["git", "tag", "--list"], cwd=repo_path, env=env)
    tags = [t.strip() for t in output.splitlines() if VERSION_PATTERN.match(t.strip())]
    return sorted(tags, key=_parse_version_tuple)


def _get_semver_tags(repo_path: Path, *, env: dict[str, str]) -> list[str]:
    """Return all vX.Y.Z or X.Y.Z tags in the repository, sorted oldest-first."""
    output = _run(["git", "tag", "--list"], cwd=repo_path, env=env)
    tags = [t.strip() for t in output.splitlines() if SEMVER_PATTERN.match(t.strip())]
    return sorted(tags, key=_parse_semver_tuple)


def _get_abandoned_versions(repo_path: Path, *, env: dict[str, str]) -> list[str]:
    """Return the versions recorded by ``abandoned/<version>`` tags."""
    output = _run(
        ["git", "tag", "--list", f"{ABANDONED_TAG_PREFIX}*"], cwd=repo_path, env=env
    )
    versions = []
    for name in output.splitlines():
        if not name.strip().startswith(ABANDONED_TAG_PREFIX):
            continue
        version = name.strip()[len(ABANDONED_TAG_PREFIX) :]
        if VERSION_PATTERN.match(version):
            versions.append(version)
    return versions


def _record_abandoned_version(
    repo_path: Path, version: str, *, env: dict[str, str]
) -> None:
    """Push ``abandoned/<version>`` at the commit the *version* tag names.

    Does nothing when the version was never tagged on the remote (a cut that
    failed before its tag was pushed built no image, so its number is safe to
    cut again) or is already recorded, which keeps a retried abandon
    idempotent.  A failed push raises, before the caller deletes anything.
    """
    tombstone = f"{ABANDONED_TAG_PREFIX}{version}"
    if _remote_tag_exists(repo_path, tombstone, env=env):
        return
    if not _remote_tag_exists(repo_path, version, env=env):
        return
    commit = _run(
        ["git", "rev-parse", f"refs/tags/{version}^{{commit}}"], cwd=repo_path, env=env
    ).strip()
    _run(
        ["git", "push", "origin", f"{commit}:refs/tags/{tombstone}"],
        cwd=repo_path,
        env=env,
    )


def _record_abandoned_partial_cut(
    repo_path: Path, version: str, *, env: dict[str, str]
) -> None:
    """Push ``abandoned/<version>`` at the head of an untagged ``releases/<version>``.

    Used for a requested abandon of a partial cut, whose number
    :func:`_record_abandoned_version` would leave free.  Does nothing when
    already recorded.  A failed push raises, before anything is deleted.
    """
    tombstone = f"{ABANDONED_TAG_PREFIX}{version}"
    if _remote_tag_exists(repo_path, tombstone, env=env):
        return
    _run(
        ["git", "fetch", "origin", f"refs/heads/releases/{version}"],
        cwd=repo_path,
        env=env,
    )
    commit = _run(
        ["git", "rev-parse", "FETCH_HEAD^{commit}"], cwd=repo_path, env=env
    ).strip()
    _run(
        ["git", "push", "origin", f"{commit}:refs/tags/{tombstone}"],
        cwd=repo_path,
        env=env,
    )


def _refuse_abandoned_version(
    repo_path: Path, version: str, *, env: dict[str, str]
) -> None:
    """Raise if *version* was abandoned.

    ``check`` never offers an abandoned version, but ``create`` binds the
    version Concourse resolved when the build was scheduled, so a re-run of an
    old build can still carry one.  Cutting it again would push a new image
    under the abandoned release's tag.
    """
    if _remote_tag_exists(repo_path, f"{ABANDONED_TAG_PREFIX}{version}", env=env):
        msg = (
            f"Refusing to cut {version!r}: it was abandoned "
            f"({ABANDONED_TAG_PREFIX}{version}), and re-using its number would "
            "re-use its image tag. Re-run the build against a current check."
        )
        raise RuntimeError(msg)


def _get_in_flight_release_version(
    repo_path: Path, *, env: dict[str, str]
) -> str | None:
    """Return the version string of the in-flight release branch, or None.

    A release is in-flight while its ``releases/YYYY.M.D.N`` branch exists on
    the remote — created by ``action=create`` and removed by ``action=finish``
    or ``action=abandon``.

    Asks the remote via ``git ls-remote`` rather than reading local
    ``origin/releases/*`` tracking refs.  Those refs only exist if the
    checkout's fetch refspec happens to cover release branches, which is true
    for ``check``'s own ``--no-single-branch`` clone but *not* for the
    workspace checkout an ``out`` step is handed by the ``git`` resource — the
    same trap ``_finish_release`` documents.  Querying the remote gives the
    same answer in both contexts.
    """
    output = _run(
        ["git", "ls-remote", "--heads", "origin", "refs/heads/releases/*"],
        cwd=repo_path,
        env=env,
    )
    prefix = "refs/heads/releases/"
    versions = []
    for line in output.splitlines():
        ref = line.strip().partition("\t")[2]
        if not ref.startswith(prefix):
            continue
        version = ref[len(prefix) :]
        if VERSION_PATTERN.match(version):
            versions.append(version)
    if not versions:
        return None
    return sorted(versions, key=_parse_version_tuple)[-1]


def _shallow_commits(repo_path: Path, *, env: dict[str, str]) -> set[str]:
    """Return the commits at the clone's boundary, whose parents it lacks."""
    shallow = Path(
        _run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "shallow"],
            cwd=repo_path,
            env=env,
        ).strip()
    )
    return set(shallow.read_text().split()) if shallow.exists() else set()


def _picks_on_base(
    repo_path: Path, tag_sha: str, base_tag: str, *, env: dict[str, str]
) -> list[str] | None:
    """Return what the run of cherry-picks ending at *tag_sha* picked, oldest first.

    Empty unless *tag_sha* ends a run of at most :data:`MAX_HOTFIX_COMMITS`
    ``cherry-pick -x`` commits that starts on what *base_tag*'s release was
    built from: its ``Release <base>`` commit, or the tag itself.  ``None``
    where the clone's boundary hides what is needed to tell.
    """
    try:
        base_sha = (
            _run(["git", "rev-list", "-n1", base_tag], cwd=repo_path, env=env).strip()
            if VERSION_PATTERN.match(base_tag)
            else ""
        )
    except subprocess.CalledProcessError:
        base_sha = ""
    if not base_sha:
        return []
    shallow = _shallow_commits(repo_path, env=env)
    picks: list[str] = []
    current = tag_sha
    for _ in range(MAX_HOTFIX_COMMITS):
        message = _run(
            ["git", "log", "-1", "--format=%B", current], cwd=repo_path, env=env
        )
        picked = CHERRY_PICK_TRAILER.findall(message)
        if not picked:
            return []
        picks.append(picked[-1])
        try:
            # The parent, its own parents, and its subject.
            shas, _, subject = (
                _run(
                    ["git", "log", "-1", "--format=%H %P%x09%s", f"{current}^"],
                    cwd=repo_path,
                    env=env,
                )
                .strip()
                .partition("\t")
            )
        except subprocess.CalledProcessError:
            # Its parent is past the clone, or it is the repository's first
            # commit and not provably a hotfix.
            return None if current in shallow else []
        parent, *grandparents = shas.split() or [""]
        if parent != base_sha and parent in shallow:
            # The clone shows no parents of it, so it cannot be told from the
            # base's Release commit, nor walked past.
            return None
        if parent == base_sha or (
            grandparents[:1] == [base_sha] and subject == f"Release {base_tag}"
        ):
            return picks[::-1]
        current = parent
    # More picks than a hotfix may carry, and still not on the base.
    return []


def _refuse_shipped_commits(
    repo_path: Path,
    commit_shas: list[str],
    base_sha: str,
    base_tag: str,
    *,
    env: dict[str, str],
) -> None:
    """Refuse a hotfix with any commit production already runs.

    The whole request is refused, not just those commits: dropping them
    silently would cut a hotfix that is not the one asked for.

    :raises RuntimeError: If any of *commit_shas* is in *base_sha*'s history.
    """
    shipped = [
        sha for sha in commit_shas if _is_ancestor(repo_path, sha, base_sha, env=env)
    ]
    if not shipped:
        return
    msg = (
        f"{', '.join(shipped)} {'is' if len(shipped) == 1 else 'are'} "
        f"already in production ({base_tag}); "
        + (
            "there is nothing to hotfix."
            if len(shipped) == len(commit_shas)
            else "drop them from the request."
        )
    )
    raise RuntimeError(msg)


def _pending_hotfix_requests(repo_path: Path, *, env: dict[str, str]) -> list[str]:
    """Return the commit SHAs of every pending hotfix request, in pick order.

    Together they are one hotfix: the release bot pushes one tag per commit of
    a fix, and ``action=create`` spends them all.  Empty when none is pending.

    Tags under ``hotfix/`` whose name is not a full SHA are ignored:
    ``action=create`` deletes a request by that name, so it could never
    consume one of those and check would offer it forever.
    """
    output = _run(
        [
            "git",
            "for-each-ref",
            "--format=%(refname:strip=2)",
            f"refs/tags/{HOTFIX_TAG_PREFIX}",
        ],
        cwd=repo_path,
        env=env,
    )
    requested = []
    for name in output.splitlines():
        match = HOTFIX_REQUEST_PATTERN.match(name.strip())
        if match:
            requested.append(match.group(1))
    return _order_by_ancestry(repo_path, requested, env=env)


def _resolve_hotfix_commits(
    repo_path: Path, commit_hash: str, *, env: dict[str, str]
) -> list[str]:
    """Return the full SHA of every commit in *commit_hash*, or refuse them all.

    *commit_hash* is whitespace-separated.  A commit named twice, or by two
    names for the same commit, counts once.

    :raises RuntimeError: If nothing was named, or any commit cannot be found.
        Every one that cannot is named, so a request is fixed in one go.
    """
    resolved: list[str] = []
    missing: list[str] = []
    for ref in dict.fromkeys(commit_hash.split()):
        try:
            sha = _resolve_commit(repo_path, ref, env=env)
        except subprocess.CalledProcessError:
            missing.append(ref)
            continue
        if sha not in resolved:
            resolved.append(sha)
    if missing:
        msg = f"Cannot find commit {', '.join(missing)} to hotfix."
        raise RuntimeError(msg)
    if not resolved:
        msg = "A hotfix needs at least one commit."
        raise RuntimeError(msg)
    return resolved


def _order_by_ancestry(
    repo_path: Path, shas: list[str], *, env: dict[str, str]
) -> list[str]:
    """Return *shas* with every commit after the ones it is built on.

    That is the order the commits landed on the tracked branch, so each pick
    finds the lines it changes the way its author left them.  Commits with no
    ancestry between them are ordered by SHA, so the same set always yields the
    same order: check offers it as a Concourse version, and a version that
    changed between checks would be a new version every time.

    Ancestry is read from this clone, so two commits that are only related
    beyond its depth read as unrelated.
    """
    remaining = sorted(set(shas))
    built_on = {
        sha: {
            other
            for other in remaining
            if other != sha and _is_ancestor(repo_path, other, sha, env=env)
        }
        for sha in remaining
    }
    ordered: list[str] = []
    while remaining:
        # A commit has an ancestor among those still waiting only while that
        # ancestor has not been placed, and ancestry cannot loop, so there is
        # always one to place.
        sha = next(s for s in remaining if not built_on[s].intersection(remaining))
        ordered.append(sha)
        remaining.remove(sha)
    return ordered


def _hotfix_commit_info(
    repo_path: Path, shas: list[str], *, env: dict[str, str]
) -> tuple[int, str]:
    """Return (commit_count, comma-separated unique author emails) for *shas*.

    Each commit is read on its own, as ``<sha>^!``: a range over several would
    hide a commit whose parent is also asked for.
    """
    count = 0
    authors: set[str] = set()
    for sha in shas:
        commit_count, emails = _commit_info(repo_path, f"{sha}^!", env=env)
        count += commit_count
        authors.update(email for email in emails.split(",") if email)
    return count, ",".join(sorted(authors))


def _consume_hotfix_requests(
    repo_path: Path, commit_shas: list[str], *, env: dict[str, str]
) -> None:
    """Delete the ``hotfix/<sha>`` request tag of every commit from the remote.

    The requests are spent whether or not the cut then succeeds.  Left behind,
    a refused or failed request would make every later check offer this hotfix
    again instead of a normal release.  Each delete is best-effort, because
    there may be no request at all (a pipeline passing ``commit_hash``
    directly), so the remote is re-read afterwards.  Every delete is tried
    before that, so one request that survives, e.g. behind a protected-tag
    rule, does not leave the others in place too; any survivor stops the cut.

    :raises RuntimeError: If any request tag is still on the remote.
    """
    tags = [f"{HOTFIX_TAG_PREFIX}{sha}" for sha in commit_shas]
    for tag in tags:
        _delete_remote_ref(repo_path, f"refs/tags/{tag}", env=env)
    survivors = [
        f"refs/tags/{tag}"
        for tag in tags
        if _remote_tag_exists(repo_path, tag, env=env)
    ]
    if survivors:
        names = ", ".join(survivors)
        msg = (
            f"Could not delete the hotfix request {names} from the remote. "
            "Refusing to continue: left in place, every later check would "
            "offer this hotfix again."
        )
        raise RuntimeError(msg)


def _consume_abandon_request(
    repo_path: Path, request: str, *, env: dict[str, str]
) -> None:
    """Delete the *request* tag once the version it names is abandoned.

    Best-effort once the release refs are gone: the version now has an
    ``abandoned/<version>`` tombstone (a partial cut gets one from
    ``_record_abandoned_partial_cut``), so ``check`` never offers it again
    and ``create`` refuses it, and a request that survives can never bind a
    release.
    """
    _delete_remote_ref(repo_path, f"refs/tags/{request}", env=env)
    if _remote_tag_exists(repo_path, request, env=env):
        print(  # noqa: T201
            f"[release] warning: could not delete {request} from the "
            "remote; it names a version that is now abandoned",
            file=sys.stderr,
        )


def _remote_branch_exists(
    repo_path: Path, branch_name: str, *, env: dict[str, str]
) -> bool:
    """Return True if *branch_name* exists on the ``origin`` remote."""
    ref = f"refs/heads/{branch_name}"
    output = _run(
        ["git", "ls-remote", "--heads", "origin", ref],
        cwd=repo_path,
        env=env,
    )
    return _lists_ref(output, ref)


def _delete_remote_ref(repo_path: Path, ref: str, *, env: dict[str, str]) -> None:
    """Delete *ref* from ``origin``, tolerating one that is already gone."""
    with suppress(subprocess.CalledProcessError):
        _run(
            ["git", "push", "origin", "--delete", ref],
            cwd=repo_path,
            env=env,
        )


def _remote_tag_exists(repo_path: Path, tag: str, *, env: dict[str, str]) -> bool:
    """Return True if *tag* exists on the ``origin`` remote.

    Asks the remote rather than the local tag list, which ``git fetch --tags``
    adds to but never prunes: a tag deleted on the remote lingers in the
    workspace checkout indefinitely.
    """
    ref = f"refs/tags/{tag}"
    output = _run(
        ["git", "ls-remote", "--tags", "origin", ref],
        cwd=repo_path,
        env=env,
    )
    return _lists_ref(output, ref)


def _lists_ref(ls_remote_output: str, ref: str) -> bool:
    """Return whether ``git ls-remote`` output lists exactly *ref*.

    ``ls-remote`` matches a pattern against the end of each ref name, so
    asking for ``refs/tags/abandon-request/V`` also lists
    ``refs/tags/x/refs/tags/abandon-request/V``, a tag anyone who can push
    could create to pass a check that only looked for non-empty output.

    Records are split on LF only and the ref field is compared verbatim:
    ``str.splitlines`` and ``str.strip`` also act on Unicode separators and
    whitespace that git allows inside a ref name, which would let a crafted
    name yield a field equal to *ref*.
    """
    return any(line.partition("\t")[2] == ref for line in ls_remote_output.split("\n"))


def _resolve_commit(repo_path: Path, commit_hash: str, *, env: dict[str, str]) -> str:
    """Return the full SHA of *commit_hash*, fetching it if the checkout lacks it.

    An ``out`` step's checkout comes from the ``git`` resource and carries only
    the tracked branch, so a fix that lives on any other branch has to be
    fetched by SHA.
    """
    spec = f"{commit_hash}^{{commit}}"
    try:
        return _run(
            ["git", "rev-parse", "--verify", "--quiet", spec], cwd=repo_path, env=env
        ).strip()
    except subprocess.CalledProcessError:
        _run(["git", "fetch", "origin", commit_hash], cwd=repo_path, env=env)
        return _run(
            ["git", "rev-parse", "--verify", spec], cwd=repo_path, env=env
        ).strip()


def _is_ancestor(
    repo_path: Path, ancestor: str, descendant: str, *, env: dict[str, str]
) -> bool:
    """Return True if *ancestor* is reachable from *descendant*."""
    try:
        _run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=repo_path,
            env=env,
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise
    return True


def _cherry_pick(
    repo_path: Path,
    commit_sha: str,
    *,
    onto: str,
    env: dict[str, str],
    position: tuple[int, int] = (1, 1),
) -> str:
    """Cherry-pick *commit_sha* onto HEAD with ``-x`` and return the new HEAD.

    A merge commit is picked against its first parent: the diff the merge
    brought into the branch it landed on.

    *position* is ``(index, total)`` of this pick in a hotfix of several
    commits, counting from 1.  A pick that comes out empty is refused like one
    that conflicts, never skipped: a skipped commit would leave the request
    and what was cut disagreeing about what the hotfix contains.

    :raises RuntimeError: If the pick does not apply on top of *onto* and the
        picks before it.
    """
    parents = _run(
        ["git", "rev-list", "--parents", "-n1", commit_sha], cwd=repo_path, env=env
    ).split()
    mainline = ["-m", "1"] if len(parents) > 2 else []  # noqa: PLR2004
    try:
        _run(
            ["git", "cherry-pick", "-x", *mainline, commit_sha],
            cwd=repo_path,
            env=env,
        )
    except subprocess.CalledProcessError as exc:
        # A conflict leaves unmerged paths; a pick with nothing left to apply
        # leaves none.
        conflicted = _run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=repo_path,
            env=env,
        ).strip()
        with suppress(subprocess.CalledProcessError):
            _run(["git", "cherry-pick", "--abort"], cwd=repo_path, env=env)
        index, total = position
        applied_to = (
            "what production runs"
            if index == 1
            else f"what production runs plus the {index - 1} commit(s) picked before it"
        )
        if total == 1:
            msg = (
                f"Cherry-picking {commit_sha} onto {onto} failed. It does not apply "
                "to what production runs; release it normally instead."
            )
        elif conflicted:
            msg = (
                f"Cherry-picking {commit_sha} (commit {index} of {total}) onto "
                f"{onto} failed: it conflicts with {applied_to}. Commits are picked in "
                "the order they landed on the branch, so it may depend on a "
                "commit that is not in the request; add that commit, or release "
                "normally instead."
            )
        else:
            msg = (
                f"Cherry-picking {commit_sha} (commit {index} of {total}) onto "
                f"{onto} changed nothing: {applied_to} already has its change. "
                "Drop it from the request."
            )
        raise RuntimeError(msg) from exc
    return _run(["git", "rev-parse", "HEAD"], cwd=repo_path, env=env).strip()


def _assert_refs_deleted(
    repo_path: Path,
    *,
    branch: str | None,
    tag: str | None,
    env: dict[str, str],
) -> None:
    """Raise unless the named refs are absent from the remote.

    Ref deletion is best-effort — ``_abandon_release`` suppresses
    ``CalledProcessError`` so that abandoning an already-abandoned release
    stays idempotent.  That same suppression hides a genuine failure, e.g. a
    protected ref or a transient remote error.  Callers that go on to cut a
    replacement release must not report success in that case: the surviving
    branch would be rediscovered as in-flight by a later ``check``, which is
    the failure mode this resource exists to prevent.

    :raises RuntimeError: If any named ref still exists on the remote.
    """
    survivors = []
    if branch and _remote_branch_exists(repo_path, branch, env=env):
        survivors.append(f"refs/heads/{branch}")
    if tag and _remote_tag_exists(repo_path, tag, env=env):
        survivors.append(f"refs/tags/{tag}")
    if survivors:
        msg = (
            f"Failed to delete {', '.join(survivors)} from the remote. Refusing "
            "to continue: leaving these in place would let a later check "
            "rediscover a release that was meant to be superseded or abandoned."
        )
        raise RuntimeError(msg)


def _is_release_machinery(subject: str) -> bool:
    """Return True if *subject* is a commit this resource authored for a release."""
    return bool(RELEASE_MACHINERY_PATTERN.match(subject.strip()))


def _parse_semver_tuple(tag: str) -> tuple[int, int, int]:
    """Parse a vX.Y.Z or X.Y.Z tag into a sortable integer tuple."""
    m = SEMVER_PATTERN.match(tag)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return (0, 0, 0)


def _commit_info(
    repo_path: Path,
    range_spec: str,
    *,
    env: dict[str, str],
    exclude: frozenset[str] = frozenset(),
) -> tuple[int, str]:
    """Return (commit_count, comma-separated unique author emails) for a rev range.

    Release-machinery commits are excluded, so a completed release does not
    read as unreleased work, and so are the commits in *exclude*.  ``%s`` is
    placed last and split off last, so a subject containing a literal ``|``
    stays intact.
    """
    output = _run(
        ["git", "log", "--format=%H|%ae|%s", range_spec], cwd=repo_path, env=env
    )
    emails = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        sha, _, rest = line.partition("|")
        email, _, subject = rest.partition("|")
        if _is_release_machinery(subject) or sha.strip() in exclude:
            continue
        emails.append(email.strip())
    return len(emails), ",".join(sorted(set(emails)))


def _commit_info_range(
    repo_path: Path, since_ref: str, until_ref: str, *, env: dict[str, str]
) -> tuple[int, str]:
    """Return (commit_count, comma-separated unique author emails) for a range.

    Commits *since_ref* already carries as a hotfix are not counted; see
    :func:`_already_picked`.
    """
    range_spec = f"{since_ref}..{until_ref}" if since_ref else until_ref
    return _commit_info(
        repo_path,
        range_spec,
        env=env,
        exclude=_already_picked(repo_path, since_ref, until_ref, env=env),
    )


def _already_picked(
    repo_path: Path, since_ref: str, until_ref: str, *, env: dict[str, str]
) -> frozenset[str]:
    """Return the commits *since_ref* already carries as cherry-picks.

    A hotfix ships a ``cherry-pick -x`` copy of each commit it carries, not the
    commit itself, so the original stays outside the hotfix tag's ancestry and
    ``since_ref..until_ref`` lists it again: the release after a hotfix
    would put the fix in its changelog and checklist a second time and
    mention its author again.  Its change has already shipped, so it is not
    unreleased work.

    The copies are found by their ``(cherry picked from commit <sha>)``
    lines, in the commits reachable from *since_ref* but not from the oldest
    commit of the range's first-parent line.  No copy of a commit in the range
    can be an ancestor of that oldest commit, which is an ancestor of every
    other commit on that line, since a copy is made after the commit it
    copies.  So limiting the search to those commits misses no copy, and the
    search stays small, typically the picks of the hotfixes since that
    commit.  A trailer naming a commit outside the range changes nothing.

    A merge on the range's first-parent line whose merged branch was picked
    commit by commit counts as picked too.  That is a PR merged without
    squashing whose own commits were hotfixed: the release lists such a PR as
    its merge commit alone, so leaving the merge in would put an empty item
    for the shipped PR in the next release and mention its author again.  A
    merge that brought in any unpicked commit stays.
    """
    if not since_ref:
        return frozenset()
    line = _run(
        ["git", "rev-list", "--first-parent", f"{since_ref}..{until_ref}"],
        cwd=repo_path,
        env=env,
    ).split()
    if not line:
        return frozenset()
    messages = _run(
        ["git", "log", "--format=%B", since_ref, "--not", line[-1]],
        cwd=repo_path,
        env=env,
    )
    picked = set(CHERRY_PICK_TRAILER.findall(messages))
    # A picked merge commit (cherry-pick -m 1) shipped the branch it merged
    # too, which the commit count reads past the first-parent line.  Only
    # merges on the range's line are expanded; the clone has those.
    for sha in sorted(picked & set(line)):
        parents = _run(
            ["git", "rev-list", "--parents", "-n1", sha], cwd=repo_path, env=env
        ).split()[1:]
        if len(parents) > 1:
            picked.update(
                _run(
                    ["git", "rev-list", f"{parents[0]}..{sha}"],
                    cwd=repo_path,
                    env=env,
                ).split()
            )
    if not picked:
        return frozenset()
    merges = _run(
        [
            "git",
            "rev-list",
            "--first-parent",
            "--merges",
            "--parents",
            f"{since_ref}..{until_ref}",
        ],
        cwd=repo_path,
        env=env,
    ).splitlines()
    if not merges:
        return frozenset(picked)
    # On a shallow clone, a branch reaching past the boundary shows only its
    # visible commits, so the merge could drop out for a picked part of it.
    # The boundary commits are the visible ends of such a branch: keep any merge
    # that brought one in.
    boundary = _shallow_boundary(repo_path, env=env)
    for entry in merges:
        sha, *parents = entry.split()
        if sha in picked:
            continue
        # What the merge brought in, less what since_ref already shipped.
        merged = set(
            _run(
                ["git", "rev-list", sha, f"^{parents[0]}", f"^{since_ref}"],
                cwd=repo_path,
                env=env,
            ).split()
        ) - {sha}
        if merged and merged <= picked and not merged & boundary:
            picked.add(sha)
    return frozenset(picked)


def _shallow_boundary(repo_path: Path, *, env: dict[str, str]) -> frozenset[str]:
    """Return the commits a shallow clone stops at, or nothing for a full one."""
    git_dir = _run(["git", "rev-parse", "--git-dir"], cwd=repo_path, env=env).strip()
    shallow = (repo_path / git_dir) / "shallow"
    if not shallow.is_file():
        return frozenset()
    return frozenset(shallow.read_text().split())


def _commit_info_all(
    repo_path: Path, until_ref: str, *, env: dict[str, str]
) -> tuple[int, str]:
    """Return (commit_count, comma-separated unique author emails) for all commits."""
    return _commit_info(repo_path, until_ref, env=env)


def _configure_git_identity(
    repo_path: Path, name: str, email: str, *, env: dict[str, str]
) -> None:
    _run(["git", "config", "user.name", name], cwd=repo_path, env=env)
    _run(["git", "config", "user.email", email], cwd=repo_path, env=env)


def _authed_uri(uri: str, access_token: str | None) -> str:
    """Return *uri* with *access_token* embedded as HTTP basic-auth credentials.

    Uses the ``x-access-token`` username, which GitHub documents for both
    personal access tokens and GitHub App installation access tokens.

    Any credentials already present in the URL are stripped before the new ones
    are written, so this is safe to apply to an already-authenticated URL.

    Returned unchanged when there is no token, or when *uri* is not HTTPS (SSH
    remotes authenticate via the private key passed through ``_git_ssh_env``).
    """
    if not access_token or not uri.startswith("https://"):
        return uri

    from urllib.parse import urlparse

    parsed = urlparse(uri)
    host = parsed.hostname or "github.com"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return parsed._replace(netloc=f"x-access-token:{access_token}@{host}").geturl()


def _configure_https_auth(
    repo_path: Path, access_token: str, *, env: dict[str, str]
) -> None:
    """Configure git HTTPS authentication by rewriting the remote URL.

    Embeds the token directly in the remote URL rather than relying on
    ``http.extraheader``, which can be silently overridden by system or global
    git credential helpers present in the container.

    Only applied when the remote URL is HTTPS; SSH remotes are authenticated
    via the private key passed through ``_git_ssh_env``.
    """
    current_url = _run(
        ["git", "remote", "get-url", "origin"], cwd=repo_path, env=env
    ).strip()
    authed_url = _authed_uri(current_url, access_token)
    if authed_url == current_url:
        # An SSH remote (auth comes from the _git_ssh_env private key), or a
        # remote already carrying these credentials.
        return
    _run(
        ["git", "remote", "set-url", "origin", authed_url],
        cwd=repo_path,
        env=env,
        redact=access_token,
    )


# ---------------------------------------------------------------------------
# Commit log parsing
# ---------------------------------------------------------------------------


def _first_parent_of(repo_path: Path, sha: str, *, env: dict[str, str]) -> str:
    """Return *sha*'s first parent, or an empty string when it has none."""
    try:
        return _run(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}^1"],
            cwd=repo_path,
            env=env,
        ).strip()
    except subprocess.CalledProcessError:
        return ""


def _merge_in_progress(repo_path: Path, *, env: dict[str, str]) -> bool:
    """Return whether a ``--no-commit`` merge is waiting to be committed."""
    try:
        _run(
            ["git", "rev-parse", "--quiet", "--verify", "MERGE_HEAD"],
            cwd=repo_path,
            env=env,
        )
    except subprocess.CalledProcessError:
        return False
    return True


def _drop_what_the_release_commit_consumed(
    repo_path: Path, branch_ref: str, version: str, *, env: dict[str, str]
) -> None:
    """Delete, in the merge being made, the files the release commit deleted.

    A version bump can consume files, as scriv's collect deletes the changelog
    fragments it writes into CHANGELOG.md.  For a normal release the merge
    deletes them on the tracked branch too, since the branch was cut from it.
    A hotfix is cut from production instead: its cherry-picks add the
    fragments and its ``Release <version>`` commit deletes them, so relative
    to the merge base they never existed on the release branch and the merge
    keeps the tracked branch's copies.  The next release would then collect
    them again and list the fix twice.  So each file the release commit
    deleted is deleted here too, if the merge still has it with the mode and
    contents the release commit deleted.  A file edited since on the tracked
    branch, even only its mode, is someone's later work and is kept.

    Does nothing unless *branch_ref*'s tip is the ``Release <version>``
    commit.
    """
    subject = _run(
        ["git", "log", "-1", "--format=%s", branch_ref], cwd=repo_path, env=env
    ).strip()
    if subject != f"Release {version}":
        return
    deleted = _run(
        [
            "git",
            "diff-tree",
            "-r",
            "-z",
            "--diff-filter=D",
            f"{branch_ref}^",
            branch_ref,
        ],
        cwd=repo_path,
        env=env,
    ).split("\0")
    # -z output alternates ":<modes> <old blob> <new blob> D" and the path.
    for meta, path in zip(deleted[0::2], deleted[1::2], strict=False):
        if not path:
            continue
        old_mode, _, old_blob, *_ = meta[1:].split()
        # :(literal) so a name holding *, ? or [ matches only itself.
        literal = f":(literal){path}"
        staged = _run(
            ["git", "ls-files", "--stage", "-z", "--", literal],
            cwd=repo_path,
            env=env,
        ).split("\0")
        # Entries read "<mode> <blob> <stage>\t<path>".  Only a cleanly merged
        # (stage 0) entry for this exact path, with the mode and blob the
        # release commit deleted, is what it consumed.  A mode change, a
        # symlink holding the same text, or files under a directory now at
        # that path are later work and are kept.
        if f"{old_mode} {old_blob} 0\t{path}" in staged:
            _run(["git", "rm", "-q", "--", literal], cwd=repo_path, env=env)


def _first_parent_commits(
    repo_path: Path,
    range_spec: str,
    *,
    env: dict[str, str],
    exclude: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Return the commits on *range_spec*'s first-parent line, unenriched.

    A PR merged with a merge commit is listed as that merge commit alone. The
    commits it merged are left out: _enrich_with_github resolves each of them
    to the same PR, so each would be another identical checklist item.

    A merge commit is authored by whoever merged it, which need not be whoever
    wrote the change, and the checklist asks its author to sign off. So it is
    credited to the author of its second parent, the tip of the merged branch.

    Commits in *exclude* are left out too.
    """
    output = _run(
        ["git", "log", "--first-parent", "--format=%H|%ae|%an|%s", range_spec],
        cwd=repo_path,
        env=env,
    )
    commits = [c for c in _parse_commit_log(output) if c["sha"] not in exclude]
    _credit_merged_branches(repo_path, range_spec, commits, env=env)
    return commits


def _credit_merged_branches(
    repo_path: Path,
    range_spec: str,
    commits: list[dict[str, Any]],
    *,
    env: dict[str, str],
) -> None:
    """Credit each merge commit in *commits* to the author of its second parent.

    Two git calls however many merges there are: one lists the merges and
    their parents, one reads every second parent's author.
    """
    second_parents = {}
    for line in _run(
        ["git", "log", "--first-parent", "--merges", "--format=%H %P", range_spec],
        cwd=repo_path,
        env=env,
    ).splitlines():
        sha, *parents = line.split()
        # A shallow clone's boundary commit has no parents listed, so it is
        # not a merge here and keeps whoever merged it.
        if len(parents) > 1:
            second_parents[sha] = parents[1]
    if not second_parents:
        return
    try:
        output = _run(
            [
                "git",
                "log",
                "--no-walk=unsorted",
                "--format=%H|%ae|%an",
                *sorted(set(second_parents.values())),
            ],
            cwd=repo_path,
            env=env,
        )
    except subprocess.CalledProcessError:
        # Attribution is a courtesy; an unreadable parent must not fail the step.
        print(  # noqa: T201
            "Could not read merged branch authors; crediting merges to whoever "
            "merged them",
            file=sys.stderr,
        )
        return
    authors = {}
    for line in output.splitlines():
        sha, _, rest = line.partition("|")
        email, _, name = rest.partition("|")
        if email.strip():
            authors[sha.strip()] = (email.strip(), name.strip() or email.strip())
    for commit in commits:
        author = authors.get(second_parents.get(commit["sha"], ""))
        if author:
            commit["author"], commit["author_name"] = author


def _parse_commit_log(output: str) -> list[dict[str, Any]]:
    """Parse ``git log --format=%H|%ae|%an|%s`` output into commit dicts.

    Release-machinery commits are dropped so the checklist and changelog for
    a release never contain the previous release's bookkeeping commits.

    ``author`` is the commit author's email (used as the checklist line's
    "by <author>" identity, matched against ``auto_check_authors`` by the
    github-issues resource); ``author_name`` is their git-configured display
    name, used only for grouping the checklist by author. maxsplit=3 keeps
    the commit subject intact even if it happens to contain a literal "|".
    """
    commits: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("|", 3)
        if len(parts) < 4:  # noqa: PLR2004
            continue
        sha, author_email, author_name, message = parts
        if _is_release_machinery(message.strip()):
            continue
        commits.append(
            {
                "sha": sha.strip(),
                "author": author_email.strip(),
                "author_name": author_name.strip() or author_email.strip(),
                "message": message.strip(),
                "pr_number": None,
                "pr_title": None,
            }
        )
    return commits


# ---------------------------------------------------------------------------
# GitHub API enrichment
# ---------------------------------------------------------------------------


def _enrich_with_github(
    commits: list[dict[str, Any]],
    access_token: str,
    repository: str,
    *,
    max_commits: int = 50,
) -> list[dict[str, Any]]:
    """Query the GitHub API to fill in pr_number and pr_title for each commit.

    Only the first *max_commits* entries are queried to avoid exhausting the
    GitHub API rate limit on repositories with many commits since the last
    release.  Commits beyond the cap retain ``pr_number=None``.
    """
    gh = Github(auth=Auth.Token(access_token))
    repo = gh.get_repo(repository)
    identities: dict[str, dict[str, str]] = {}
    for commit in commits[:max_commits]:
        try:
            pulls = list(repo.get_commit(commit["sha"]).get_pulls())
            if pulls:
                pr = pulls[0]
                commit["pr_number"] = pr.number
                commit["pr_title"] = pr.title
                try:
                    owners = _fix_owners(repo, pr, identities)
                except Exception as exc:
                    # The fix then stays under its commit author, as before.
                    owners = []
                    print(  # noqa: T201
                        f"Could not read the owners of #{pr.number}: {exc}",
                        file=sys.stderr,
                    )
                if owners:
                    commit["owners"] = owners
        except Exception:  # noqa: S110
            pass
    return commits


# Copied from the release bot's security fix owners job (ol-infrastructure,
# src/ol_infrastructure/applications/release_bot/security_fix_owners.py).
_ASSIGNED_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequest {
      timelineItems(itemTypes: [ASSIGNED_EVENT], last: 100) {
        nodes {
          ... on AssignedEvent {
            assignee { ... on User { login } ... on Bot { login } }
          }
        }
      }
    }
  }
}
"""


def _is_renovate_fix(pr: Any) -> bool:
    """Return whether *pr* is a Renovate security fix or lock file refresh.

    The same PRs the release bot's security fix owners job assigns
    (hq#14414). Renovate's semantic commit prefix lowercases the title, so
    "[SECURITY]" can arrive as "[security]".
    """
    title = (pr.title or "").lower()
    return pr.user.login == "renovate[bot]" and (
        "[security]" in title or "lock file maintenance" in title
    )


def _fix_owners(
    repo: Any, pr: Any, identities: dict[str, dict[str, str]]
) -> list[dict[str, str]]:
    """Return a Renovate fix's assignees, primary first, as checklist identities.

    Empty for any other PR, or one nobody is assigned to, which then stays
    under its commit author as before (hq#14415).
    """
    if not _is_renovate_fix(pr):
        return []
    current = {user.login for user in pr.assignees}
    if not current:
        return []
    # GitHub lists assignees in no particular order. The owners job assigns
    # the primary first, so the assignment history gives the order; someone
    # unassigned and assigned again takes the place of their latest assignment.
    # GraphQL, as the owners job reads it: REST's issue events drop the oldest
    # events on a Renovate PR that has been rebased hundreds of times.
    _, data = pr.requester.graphql_query(_ASSIGNED_QUERY, {"id": pr.node_id})
    nodes = ((data["data"]["node"] or {}).get("timelineItems") or {}).get("nodes")
    latest: dict[str, int] = {}
    for n, item in enumerate(nodes or []):
        login = (item.get("assignee") or {}).get("login")
        if login in current:
            latest[login] = n
    order = sorted(
        current,
        key=lambda login: (login not in latest, latest.get(login, 0), login),
    )
    return [_identity(repo, login, identities) for login in order]


def _identity(
    repo: Any, login: str, identities: dict[str, dict[str, str]]
) -> dict[str, str]:
    """Return *login*'s email and name from their newest commit in *repo*.

    The release bot turns a checklist email into a Slack mention, so an owner
    is named the way their own commits already are.
    """
    if login not in identities:
        identity = {"email": login, "name": login}
        # shortcut: an owner with no commits in the repo (a team fallback) is
        # named by login, which the bot resolves only through
        # SLACK_USER_OVERRIDES; look the login up some other way if that bites.
        for commit in repo.get_commits(author=login).get_page(0)[:1]:
            author = commit.commit.author
            if author and author.email:
                identity = {"email": author.email, "name": author.name or login}
        identities[login] = identity
    return identities[login]


# ---------------------------------------------------------------------------
# Version computation
# ---------------------------------------------------------------------------


def _parse_version_tuple(tag: str) -> tuple[int, int, int, int]:
    """Parse a YYYY.MM.DD.N tag into a sortable integer tuple."""
    m = VERSION_PATTERN.match(tag)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    return (0, 0, 0, 0)


def _compute_next_version(existing_tags: list[str]) -> str:
    """Compute the next YYYY.M.D.N version string.

    Increments the patch counter N for today's date.  Resets to 1 when the
    date component changes.  Month and day are not zero-padded to comply with
    PEP 440 (required by uv and other modern Python tooling).
    """
    today = datetime.now(tz=UTC).date()
    prefix = f"{today.year}.{today.month}.{today.day}"
    max_n = 0
    for tag in existing_tags:
        m = VERSION_PATTERN.match(tag)
        if m and (int(m.group(1)), int(m.group(2)), int(m.group(3))) == (
            today.year,
            today.month,
            today.day,
        ):
            max_n = max(max_n, int(m.group(4)))
    return f"{prefix}.{max_n + 1}"


# ---------------------------------------------------------------------------
# Changelog / checklist generation
# ---------------------------------------------------------------------------


def _checklist_item_line(commit: dict[str, Any]) -> str:
    """Render one commit as a single checklist item line."""
    sha_short = commit["sha"][:7]
    author = commit["author"]
    if owners := commit.get("owners"):
        # Comma-separated, no spaces: the release bot reads everything after
        # the last " by " as the authors to remind.
        author = ",".join(owner["email"] for owner in owners)
    if commit.get("pr_number"):
        title = commit.get("pr_title") or commit["message"]
        return f"- [ ] **{title}** (#{commit['pr_number']}) by {author}"
    return f"- [ ] `{sha_short}` {commit['message']} by {author}"


def _build_checklist(version: str, commits: list[dict[str, Any]]) -> str:
    """Build a GitHub Issue body with a markdown task checklist grouped by author.

    Grouping (mirroring the deprecated release-script bot's PR format) makes
    it easy for each person to find and check off just their own commits.
    Author order follows first appearance in *commits* (newest-first, same
    as the flat list this replaces), not alphabetical, so the most recent
    contributor's section reads first.
    """
    lines = [
        f"## Release {version}",
        "",
    ]
    by_author: dict[str, list[dict[str, Any]]] = {}
    for commit in commits:
        if owners := commit.get("owners"):
            # A Renovate fix goes under its primary owner, not renovate[bot].
            author_name = owners[0]["name"]
        else:
            author_name = commit.get("author_name") or commit["author"]
        by_author.setdefault(author_name, []).append(commit)

    for author_name, author_commits in by_author.items():
        lines.append(f"### {author_name}")
        lines.append("")
        lines.extend(_checklist_item_line(c) for c in author_commits)
        lines.append("")

    lines += [
        "---",
        "*This release was automatically generated by the Concourse release pipeline.*",
        "*Closing this issue will trigger the production deployment.*",
    ]
    return "\n".join(lines)


def _build_changelog_entry(version: str, commits: list[dict[str, Any]]) -> str:
    """Build a single Keep a Changelog entry for the given version."""
    today_str = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    lines = [
        f"## [{version}] - {today_str}",
        "",
        "### Changes",
        "",
    ]
    for commit in commits:
        sha_short = commit["sha"][:7]
        author = commit["author"]
        if commit.get("pr_number"):
            title = commit.get("pr_title") or commit["message"]
            lines.append(f"- **{title}** (#{commit['pr_number']}) by {author}")
        else:
            lines.append(f"- `{sha_short}` {commit['message']} by {author}")

    lines.append("")
    return "\n".join(lines)


def _update_cumulative_changelog(changelog_path: Path, entry: str) -> None:
    """Prepend entry to the cumulative changelog file.

    Creates the file with a standard header if it does not yet exist.
    The entry is inserted after the header block and before any existing entries.
    """
    if changelog_path.exists():
        existing = changelog_path.read_text()
        # Insert the new entry after the header and before the first existing
        # ## version entry, with one blank line on each side. *entry* ends with
        # a newline, so one more makes the blank line after it. Check for a
        # version header at the very start of the file too, since
        # find("\n## ") would return -1 for headerless changelogs that begin
        # directly with a version entry.
        if existing.lstrip().startswith("## "):
            new_content = entry + "\n" + existing.lstrip()
        else:
            header_end = existing.find("\n## ")
            if header_end == -1:
                # No existing version entries — append after header
                new_content = existing.rstrip("\n") + "\n\n" + entry
            else:
                # header_end is the newline before "## ", so the header keeps
                # its own trailing newlines unless they are stripped first.
                new_content = (
                    existing[:header_end].rstrip()
                    + "\n\n"
                    + entry
                    + existing[header_end:]
                )
    else:
        new_content = CHANGELOG_HEADER + "\n" + entry

    changelog_path.write_text(new_content)
