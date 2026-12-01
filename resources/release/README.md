# concourse-release-resource

A Concourse CI resource type for git release orchestration, built with [concoursetools](https://concoursetools.readthedocs.io/).

Handles the full release lifecycle:
- **check** — detects unreleased commits and computes the next `YYYY.MM.DD.N` version
- **in** — generates commit checklist, changelog entry, and structured commit data
- **out** — creates the release branch/tag and changelog file, or merges the release branch back to the target branch

Part of the [release management modernisation](https://github.com/mitodl/hq/issues/7185) epic.
Tracks [ol-concourse#13](https://github.com/mitodl/ol-concourse/issues/13).

## Source Configuration

```yaml
resource_types:
  - name: release
    type: registry-image
    source:
      repository: mitodl/concourse-release-resource
      tag: latest

resources:
  - name: app-release
    type: release
    check_every: 1h             # checked when a fresh history needs repair;
                                # see "The latest cuts are re-emitted"
    webhook_token: ((release.webhook_token))   # optional; the release bot
                                               # checks over the API instead
    source:
      uri: git@github.com:mitodl/my-app.git
      branch: main              # default: main
      private_key: ((github.private_key))
      access_token: ((github.token))   # optional; enables PR enrichment
      # ...or GitHub App auth instead of access_token (preferred — no token
      # expiry to track).  Use an https:// uri so that git pushes authenticate
      # with the minted installation token and private_key is not needed:
      # auth_method: app
      # app_id: ((github.release_bot_app_id))
      # app_installation_id: ((github.release_bot_app_installation_id))
      # private_ssh_key: ((github.release_bot_app_pem))
      repository: mitodl/my-app        # optional; required for PR enrichment
      git_user_name: Concourse CI
      git_user_email: concourse@mit.edu
      # Changelog options (omit to disable changelog management):
      changelog_style: cumulative      # "cumulative" or "per_release"
      changelog_file: CHANGELOG.md    # cumulative mode filename (default: CHANGELOG.md)
      changelog_dir: releases          # per_release mode directory (default: releases)
```

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `uri` | Yes | — | Git repository URI (SSH or HTTPS) |
| `branch` | No | `main` | Branch to track for new commits |
| `private_key` | No | — | SSH private key for git transport; not needed when `uri` is HTTPS |
| `auth_method` | No | `token` | `token` or `app` — see [Authentication](#authentication) |
| `access_token` | No | — | GitHub token; enables PR enrichment and authenticates HTTPS git operations |
| `app_id` | With `auth_method: app` | — | GitHub App ID |
| `app_installation_id` | With `auth_method: app` | — | ID of the App's installation on the target organization |
| `private_ssh_key` | With `auth_method: app` | — | The GitHub App's PEM private key (distinct from `private_key`) |
| `repository` | No | — | `owner/repo`; required for PR enrichment |
| `git_user_name` | No | `Concourse CI` | Git committer name for release commits |
| `git_user_email` | No | `concourse@example.com` | Git committer email |
| `changelog_style` | No | `null` | `"cumulative"` or `"per_release"`; omit to disable |
| `changelog_file` | No | `CHANGELOG.md` | Changelog filename (cumulative mode) |
| `changelog_dir` | No | `releases` | Directory for per-release files |
| `production_environment` | No | `Production` | GitHub Deployment environment consulted to decide whether a superseded release already shipped |

## `check` — Detect unreleased commits

Clones the repository and compares HEAD of `branch` to the latest `YYYY.MM.DD.N` tag.

- If HEAD is ahead of the latest tag, emits the **next version** (`YYYY.MM.DD.N`).
- If HEAD is already tagged, emits the existing version (no new commits).
- If no tags exist, emits `YYYY.MM.DD.1` for today's date.

The next version's `N` counts past every version ever cut today, including
abandoned ones (see [`action: abandon`](#action-abandon)), so a version number
is never offered twice.

The version object carries lightweight metadata for use by the Slack release bot's
`/release-notes` command without triggering the full pipeline:

```json
{
  "version": "2026.4.14.1",
  "head_sha": "<full SHA of HEAD at check time>",
  "since": "2026.4.10.2",
  "commit_count": "7",
  "authors": "alice@example.com,bob@example.com",
  "in_flight": ""
}
```

`head_sha` binds subsequent `in` and `out` steps to the exact commit evaluated
during `check`, preventing race conditions if new commits land between steps.

### Release-machinery commits are not releasable work

The version tag is planted on the **pre-bump** HEAD, and `action: finish` then
lands two more commits on the tracked branch — `Release <version>` and
`Merge releases/<version>`. So `<latest tag>..origin/<branch>` is never empty
once a release completes. Both are excluded from `commit_count`, `authors`,
`commits.json`, `checklist.md`, and the changelog, so a finished release does
not immediately propose its own bookkeeping as the next release's contents.

### Commits a hotfix shipped are not releasable work

A hotfix ships a `cherry-pick -x` copy of each commit it carries, so the
original commit on the tracked branch is not an ancestor of the hotfix tag and
`<hotfix tag>..origin/<branch>` still lists it. A commit is left out of
`commit_count`, `authors`, `commits.json`, `checklist.md` and the changelog
when a `(cherry picked from commit <sha>)` line naming it is in the history of
`since`. So the release after a hotfix lists only the work the hotfix did not
ship, and does not ask the fix's author to check it off again. When the hotfix
carried everything unreleased, check offers no new release.

### In-flight releases are reported, not obeyed

`in_flight` names a release that was cut but never **finished** — a
`releases/YYYY.MM.DD.N` branch still present on the remote. It is also written
to the `in_flight` file by `in`, and set as `get`/`put` metadata.

It is **not** a deployment status. A release whose production deploy succeeded
and whose `action: finish` then failed is still in flight by this definition —
that case is precisely what this field exists to surface, and what decides
whether superseding it keeps its tag.

`check` **always advances** to the true next version regardless. It used to
pin to the in-flight version until the release finished or was abandoned,
which meant a single failed `action: finish` froze the resource indefinitely:
no new version and no new commits reported, with no signal that anything was
wrong. Superseding an in-flight release is `action: create`'s job.

Detection queries the remote with `git ls-remote` rather than reading local
`origin/releases/*` tracking refs, because an `out` step's workspace checkout
comes from the `git` resource and only tracks the configured branch.

### The latest cuts are re-emitted, so a rebuilt image does not strand deploys

The next version is always the **last** element `check` returns. Ahead of it,
`check` returns the versions `action: create` emitted when it cut the three
newest release tags, oldest first. Each one is rebuilt field for field from the
tags:

- `head_sha` is the tag's commit.
- `since` is the tag before it, or the semver fallback.
- `in_flight` is the tag itself.
- `commit_count` is `"0"`, and `authors` is empty.
- For a hotfix, `hotfix` is the commits named by the `cherry-pick -x` trailers, oldest first, separated by whitespace.

Concourse keeps a resource's versions per resource config, and a custom type's
config includes the type's image version. After this image is rebuilt, the
next check of each pipeline's release resource, or put to it, starts a fresh,
empty version history. Deploy jobs take this resource with `passed:` the build
job, and Concourse matches that by version digest against the current history.
Without the re-emitted cuts they couldn't run again until a new release was
cut, not even for an infrastructure-only change.

Re-emitting the build job's outputs byte for byte puts them back. It covers
more than the newest tag because that cut's build may have failed after the
cut. The deploy jobs then fall back to the release before it, as they would
have without a fresh history. Ordinarily these versions are already in the
history from the build job's own puts, and re-emitting them only reorders them
beneath the next version, which stays the newest.
An abandoned release's tag is deleted, so it is never re-emitted.

The repair depends on `ReleaseVersion`'s fields. A new field changes every
digest, so it has to be rebuildable from the tags too.

A put can also start a fresh history, and nothing checks a `check_every: never`
resource afterwards. Give the resource a real `check_every`. Concourse only
checks a resource that doesn't trigger a job (except through `passed:`) when
its history has never been checked, is empty, or failed its last check. So
the interval only paces retries of a failing check.

> **Depth note**: The resource uses a shallow clone (`--depth=200`). For repositories
> where the previous release tag is more than 200 commits back, consider a full clone.

## `in` — Fetch release metadata

Clones the repository and generates release artefacts from `version.since..version.head_sha`.

### Output files

| File | Description |
|------|-------------|
| `version` | Plain version string, e.g. `2026.4.14.1` |
| `in_flight` | Version of a release cut but not yet finished, or empty (may already be in production — see below) |
| `hotfix` | Commit SHAs of the pending hotfix requests in pick order, separated by whitespace, or empty (see [hotfix](#action-create-with-commit_hash-hotfix)) |
| `production_version` | The release production is running, or empty when unknown (see below) |
| `production_state` | Why `production_version` is empty, or `known`: `known`, `none` or `unknown` (see below) |
| `commits.json` | Structured list of `{sha, author, author_name, pr_number, pr_title, message}` -- `author` is the commit email (matched against `auto_check_authors` by the `github-issues` resource), `author_name` is the git-configured display name |
| `checklist.md` | GitHub Issue body with a markdown task list grouped by author (`### <author_name>` headings, newest contributor first); use as `body_file` in `github-issues` resource |
| `changelog_entry.md` | Single [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) entry for this version |

`commits.json`, `checklist.md` and the changelog follow the tracked branch's
first-parent line: a PR merged with a merge commit is one entry, its merge
commit. The commits it merged are not listed separately, since each would
resolve to the same PR. The entry is credited to the author of the merged
branch's tip rather than to whoever merged it. `commit_count` and `authors`
still count every commit, since they are part of the version identity.

`production_version` is the release most recently deployed to production: the
ref of the `production_environment` GitHub Deployment whose `success` status is
latest, among the newest 20 deployments. Ordering by when a deploy succeeded,
rather than by version or by when it started, makes a rollback read as the
older release and leaves overlapping deploys on whichever finished last. A
deployment that never succeeded changed nothing and is skipped.

It is empty, rather than a guess, when the resource has no credentials or
`repository`, the API call fails, nothing in the window succeeded, the winning
deployment has a later non-success status (`inactive`, `failure`, `error`), two
different refs share the latest success timestamp, or the latest success is not
a release version (something other than a release deployed production).

The window is by creation order, so a deploy that started before the newest 20
and finished after all of them is missed. That needs 20 Production deploys to
start while one is still running.

Compare it with `version` to tell an unpromoted release (they differ) from a
re-run of what is already live (they match).

`production_state` tells an empty `production_version` that means "never
deployed" from one that means "could not tell":

| Value | Meaning |
|---|---|
| `known` | `production_version` is the release production is running |
| `none` | The whole deployment history was read and production has never had a successful deployment |
| `unknown` | Not established: no credentials or `repository`, an API failure, a window truncated before any success, a tied or withdrawn latest success, or a non-release ref |

A caller deciding what to deploy should treat `unknown` as a reason to stop and
`none` as a first release.

### Fetching production state that is current

Concourse caches a `get`'s output by resource, version and params, and neither
file depends on the version, so a repeated `get` of the same version returns
the `production_version` it first wrote, even after production has moved. A
`get` that needs it current passes `cache_bust` with a value that differs on
every build; the resource ignores it, and it changes the cache key so `in` runs
again:

```yaml
- get: app-release-fresh
  resource: app-release
  params:
    cache_bust: ((.:cache_bust))
```

## `out` — Create or finish a release

### `action: create`

Requires a checked-out git repository (from `get: app-source`) with version files
already updated by `bump_version_task`.

1. **Supersedes any older in-flight release** — deletes its `releases/` branch
   from the remote and reports it as `superseded` in the put metadata.
   Whether its *tag* is deleted depends on whether that release ever shipped:

   | In-flight release | Branch | Tag | `superseded_tag` |
   |---|---|---|---|
   | Never reached production | deleted | deleted | `deleted` |
   | Reached production, `finish` failed | deleted | **kept** | `kept` |

   The two are indistinguishable in git, so the resource asks the GitHub
   Deployments API for a successful deployment of that version to
   `production_environment` (default `Production`). A shipped release's tag is
   the only thing tying what production runs back to a commit, so it must
   outlive its branch — and it is then the correct `since` boundary for the new
   release, whose predecessor really is live. When the answer cannot be
   established (no credentials, no `repository`, or an API failure) the tag is
   **kept**: an unnecessary tag is recoverable, a deleted one is not.
2. Records the pre-bumpver HEAD SHA (this becomes the release tag, marking the code cut for RC).
3. Creates `releases/YYYY.MM.DD.N` branch.
4. Stages version-bump changes and optional changelog update in a single `"Release YYYY.MM.DD.N"` commit.
5. Pushes the branch.
6. Creates and pushes the `YYYY.MM.DD.N` tag on the pre-bumpver HEAD.

A superseded release whose tag is deleted is recorded the same way an
abandoned one is (see [`action: abandon`](#action-abandon)).

`create` refuses a version that was abandoned or superseded. `check` never
offers one, but a re-run of an old build can still carry it, and cutting it
again would push a new image under the abandoned release's tag.

Only an **older** release is ever superseded. `create` binds the version
Concourse resolved when the build was scheduled, so a delayed or concurrent
build can carry a version older than the release now in flight; that is
refused rather than allowed to replace a newer cut with an older one.

If any superseded ref survives deletion (a protected ref, a transient remote
failure — both silenced by the best-effort deletion in `abandon`), `create`
**fails** rather than reporting a supersede. Continuing would leave a branch
for a later `check` to rediscover as in-flight, which is the failure this
resource exists to prevent.

Re-running `create` for the version that is *already* in flight does not delete
the refs it is re-creating — **provided that cut completed**. The branch is
pushed before the tag, so a failed tag push leaves `releases/X` present with no
`X` tag. That is a partially-created release, not a retrigger: the stale branch
carries the previous attempt's release commit, so the next push is rejected as
a non-fast-forward and every retry fails identically. That branch is deleted
before re-cutting. A cut with **both** branch and tag present is a true
retrigger and is left completely alone.

The pushes in `create`, `finish` and the partial-cut cleanup are retried (three
attempts, 5 s apart) when git's error shows GitHub's servers failed, such as
`remote: fatal error in commit_refs_rules` or an HTTP 5xx, so one such error no
longer strands the release between its branch and its tag. A refusal (a 403, a
non-fast-forward) is never retried and fails at once.

### `action: create` with `commit_hash` (hotfix)

A hotfix is requested by pushing a `hotfix/<full commit SHA>` tag to the
repository for each commit of the fix; the release bot's `/doof hotfix` does
this. Every pending request is one hotfix. `check` emits the next version with
`hotfix` set to their SHAs, separated by whitespace, in the order they are
picked (below), `head_sha` set to the last of them, and `since` set to the
latest release. A single commit reads exactly as it always did. `in` writes the
same value to a `hotfix` file (empty otherwise) and lists only those commits,
newest first, in `commits.json`, `checklist.md` and `changelog_entry.md`. A
pipeline turns this into a hotfix cut by passing the file's content as
`commit_hash`, which is empty, and so a normal release, when no request is
pending:

```yaml
- load_var: hotfix
  file: app-release/hotfix
- put: app-release
  params:
    action: create
    repo_dir: app-source
    version_file: app-release/version
    commit_hash: ((.:hotfix))
```

`commit_hash` is one or more commit SHAs separated by whitespace, at most 10.
The pipeline does not change with the number of commits.

`create` deletes every request tag once all the commits are found, whether or
not the cut then succeeds, so a refused or failed request cannot turn later
releases into hotfixes. A failed cut therefore needs all of its commits
requested again. Tags under `hotfix/` whose name is not a full SHA are ignored.

A hotfix is **production plus the requested commits**, not the tracked branch
plus them. The tracked branch almost always holds unreleased work, and the fix
is usually already merged there, so cherry-picking onto its HEAD would either
ship everything unreleased or fail on an empty cherry-pick.

1. **Refuses unless every commit is found.** All of them are resolved before
   any request is deleted or any pick starts, and every one that cannot be found
   is named, so a typo in one cannot leave the others half done.
2. **Refuses if any other release is in flight.** Finish or abandon it first.
   A normal `create` supersedes an in-flight release; a hotfix does not, because
   the in-flight release is usually the one being worked around.
3. Takes the latest release tag as the base and **refuses unless GitHub
   confirms** a successful `production_environment` deployment of it. Unlike
   supersede, an unanswerable check is a refusal, not a guess.
4. Branches `releases/YYYY.MM.DD.N` from that release's `Release <version>`
   commit (the tag plus its version bump, which is what the production image
   was built from), falling back to the tag itself when that commit is not on
   the tracked branch.
5. **Refuses the whole request if any commit is already contained in
   production**, naming them. It does not drop them and cut the rest.
6. Cherry-picks each commit with `-x`, using `-m 1` for a merge commit, **in
   ancestry order** whatever order they were given in: a later commit of a fix
   often changes lines an earlier one did, and does not apply without it.
   Commits with no ancestry between them are picked in SHA order, so the same
   request is always the same hotfix. Ancestry is read from the checkout, so two
   commits related only beyond its `clone_depth` read as unrelated.
7. A pick that conflicts is refused, and so is one that comes out empty, which
   means production plus the picks before it already has its change. Neither is
   skipped, because a skipped commit would leave the request and what was cut
   disagreeing about what the hotfix contains. The message names the commit and
   its place in the order. With a single commit it is the same message as ever.
8. Tags the last cherry-picked commit, applies the `bump_version_task` changes
   on top as the `Release YYYY.MM.DD.N` commit, and pushes branch and tag.

`since` is the production release, so the release notes list only the hotfix.
`finish` merges the branch back as usual, and the next release leaves out the
commits the hotfix carried (see
[above](#commits-a-hotfix-shipped-are-not-releasable-work)). The put metadata carries `hotfix`.

A retriggered hotfix whose tag already exists is left alone if the commits
below the tag record exactly the requested commits in their `cherry picked
from` trailers, and fails otherwise: a request for only some of the commits, or
for more, is not the hotfix that was cut.

The version bump is computed against the tracked branch's files and applied to
production's. That is clean whenever the version files are only changed by
releases; if they diverged, `create` fails instead of guessing.

### `action: finish`

Merges `releases/YYYY.MM.DD.N` back into the configured `branch` (no fast-forward),
then deletes the release branch from the remote.
Run as the final step of the `deploy-production` job after production deployment is verified.

The merge also deletes each file the `Release <version>` commit deleted, when
the tracked branch still has it unchanged. A version bump can consume files,
as scriv's collect deletes the changelog fragments it writes into the
changelog. A normal release's merge deletes them anyway, but a hotfix is cut
from production, so without this the tracked branch keeps the hotfix's
fragments and the next release collects them again. A file edited on the
tracked branch since is kept.

**Idempotent**: if the release branch is already gone the release has been
finished (or abandoned), so this returns the current tip of the tracked branch
instead of failing. Callers should therefore **not** wrap this put in a `try` —
an error raised here means a real, unfinished release.

The version it returns has `head_sha` at the merge commit and `since` at that
commit's first parent. Concourse runs `in` on it straight after the put, and
the release notes it writes are never read, so the range is kept to the merge
commit instead of the newest 50 commits, each looked up on GitHub (about 80
seconds on xpro). `in` still clones and reads Production's deploy status. The
parent has to be in the `in` clone, so `clone_depth` must be at least 2; the
default is 200.

### `action: abandon`

Cancels a release that was cut but never finished: deletes the
`releases/YYYY.MM.DD.N` branch and the version tag from the remote, so the next
`check` sees nothing in flight and offers the next version.

That next version is never the abandoned one. Before deleting the version tag,
`abandon` pushes an `abandoned/YYYY.MM.DD.N` tag at the same commit, and `check`
counts those when it computes `N`. Re-using the number would re-use the
abandoned build's image tag, so a deploy by that tag would change nothing and
leave the abandoned build running. The record also says what was abandoned and
from which commit. It does not match the version pattern, so nothing re-emits
it. A version that was never tagged (a cut that failed before its tag was
pushed) built no image and is not recorded. The record is pushed first, and a
failed push fails the put with both refs in place, so the abandon can be run
again.

An abandon job cannot bind only a release that is in flight. A `put` publishes
a version of this resource, and a job that gets it with no `passed` takes
whichever version is latest, so what this action is handed may not be the
release the operator has in mind. In particular, once the tracked branch has
commits past the release in flight, the newest version is the *next* release,
which `check` offers with `in_flight` naming the real one. So an abandon job
should pass the `in` step's `in_flight` file as `version_file`, not `version`:

```yaml
- put: app-release
  params:
    action: abandon
    repo_dir: app-source
    version_file: app-release/in_flight
    require_request: true
```

Even `in_flight` can name a release nobody asked to cancel. A job takes no
parameters, so whoever triggers it sees one release in flight, and a release
cut before the build's own `check` (for example by a supersede) is what the
build then finds. With `require_request: true`, `abandon` also refuses a
version that no `abandon-request/<version>` tag names, before it changes
anything. The requester pushes that tag (the release bot's `/doof abandon`
pushes it at the head of `releases/<version>`) and then triggers the job. The
put deletes the request once the version is abandoned and its branch is
confirmed gone from the remote, including when it was already abandoned, and
keeps it when it fails, so a re-run of the failed build still finds it. A
branch deletion the remote rejects fails the put rather than letting the issue
put close the gate issue of a release still in flight. A version that is already abandoned (the no-op row below) needs
no request, because that abandon deletes nothing. So a re-run of a build whose
release put consumed the request, and whose issue put then failed, still gets
as far as the issue put. A manual trigger with no request is refused. Only a tag
named exactly `refs/tags/abandon-request/<version>` counts. The tag matches
neither the version pattern nor `abandoned/`, so `check` ignores it.

Two `create` paths respect a pending request. A supersede deletes the request
for the release it cancels, since no later build binds that version. A retried
cut that finds a partial cut of its own version (branch pushed, tag not) is
refused while an `abandon-request/<version>` names that version, instead of
re-cutting the number the queued abandon would then cancel. A requested
abandon of such a partial cut records `abandoned/<version>` at the branch head
(an unrequested one still leaves an untagged number free), so the number is
retired and a request that outlives the abandon can never bind a later cut.

The guards below are about the tag, which is the only thing tying what
production runs back to a commit, and about failing loudly when there is
nothing to cancel:

| `releases/<version>` | `<version>` tag | What that is | Result |
|---|---|---|---|
| present | present | in flight | branch deleted; tag deleted only if the release never reached production |
| present | absent | a partially-created cut (the branch is pushed before the tag) | branch deleted |
| absent | present | nothing to cancel, most likely a release that was finished | **refused** |
| absent | absent, with an `abandoned/<version>` tag | already abandoned | no-op |
| absent | absent, no `abandoned/<version>` tag | never cut, most likely the next version `check` offers | **refused** |

An empty version (an empty `in_flight` file: nothing in flight) is refused too.
Before the never-cut row was refused, binding the next version deleted nothing
and succeeded, and the release in flight, with its gate issue, outlived an
abandon that reported success. A partially-created cut is not recorded, so
abandoning one a second time is refused as never cut.

"Reached production" is the same `production_environment` deployment lookup
`create` uses when superseding, and errs the same way: an answer that cannot be
established keeps the tag. A release whose production deploy succeeded and
whose `action: finish` then failed is still in flight, so it is the branch-and-
tag-present row, and it keeps its tag. The put metadata reports `abandoned_tag`
as `kept` or `deleted`, or `already-abandoned` when an earlier abandon did the
work and this one changed nothing.

The tag is deleted before the branch, and the branch only once the tag is
confirmed gone. Deleting a ref tolerates one that is already absent, so that
abandoning an already-abandoned release stays a no-op; on its own that would
also let a *failed* tag deletion be followed by a successful branch deletion,
leaving the refused row above with no way to retry out of it. A tag still on
the remote after its deletion fails the put instead, with both refs in place,
so the abandon can simply be run again.

### Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `action` | Yes | `"create"`, `"finish"`, or `"abandon"` |
| `repo_dir` | Yes | Name of the workspace directory containing the checked-out repo |
| `version_file` | Yes | Path to the `version` file (relative to workspace root), e.g. `release/version` |
| `commit_hash` | No | Commit SHAs to cherry-pick onto production, separated by whitespace, at most 10 (`create` only; hotfix support) |
| `require_request` | No | Refuse to abandon a version no `abandon-request/<version>` tag names, and delete that tag once the version is abandoned (`abandon` only; default `false`) |

### The create job must not trigger on this resource

A `put` publishes a version of the resource, and Concourse schedules on a
version it has not seen before whether that version came from a check or from a
put. A create job that also carries `get: app-release` with `trigger: true` is
therefore re-triggered by its own `action: create` put, by the production job's
`action: finish` put, and by `action: abandon`, each time carrying the version
that was just released:

- `create`: the cut no-ops, since the tag already points at the commit being
  released, but the job still rebuilds and re-pushes the image. A digest that
  differs from the first build carries the release back through the deploy
  chain.
- `finish`: fails, because the release branch has been merged back and the
  commit a re-cut would tag is now the merge commit (`Tag X already exists at
  <sha>, which does not match the commit being released`).
- `abandon`: deletes the branch and the tag, so the re-cut finds no tag,
  succeeds, and resurrects the release that was just abandoned.

Start the create job by triggering the job itself (the Slack release bot checks
the resource over the API and then posts to the job's `builds` endpoint) and
leave the `get` untriggered, as below. If a release has to start from a version
appearing instead, the watched resource needs a real `check_every` or a webhook,
and the puts have to go elsewhere: a second resource whose `source` differs from
the watched one, so a cluster running with global resources enabled does not
give the two a shared version stream.

### Example pipeline

```yaml
# create-release job (triggered by the Slack release bot after it checks
# app-release; see the section above for why the get is not a trigger)
plan:
  - get: app-release          # in: writes version, checklist.md, changelog_entry.md
  - get: app-source
  - task: bump-version        # bump_version_task() from pipeline_lib
  - put: app-release
    params:
      action: create
      repo_dir: app-source
      version_file: app-release/version

  - put: release-gate         # github-issues resource
    params:
      issue_title_template: "Release {version} — my-app"
      body_file: app-release/checklist.md

# deploy-production job (triggered by release-gate issue close)
plan:
  - get: release-gate
    trigger: true
  - [deploy steps]
  - put: app-release
    params:
      action: finish
      repo_dir: app-source
      version_file: app-release/version
```

## Changelog management

When `changelog_style` is set the `out action: create` step writes or updates a
changelog file and includes it in the `"Release YYYY.MM.DD.N"` commit.

### `changelog_style: cumulative`

Prepends a new [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) entry to
`changelog_file` (default `CHANGELOG.md`).  Creates the file with the standard
header if it does not yet exist.

### `changelog_style: per_release`

Writes a standalone `RELEASE_<version>.md` file to `changelog_dir` (default `releases/`).

## Authentication

| Method | Source fields |
|--------|--------------|
| Token | `access_token` |
| GitHub App | `auth_method: app`, `app_id`, `app_installation_id`, `private_ssh_key` |

Prefer GitHub App auth. The resource mints an installation access token per run,
so there is no PAT expiry to monitor — an expired fine-grained PAT fails a
release pipeline with an opaque `401 Bad credentials`. Grant the App
`contents: write` (release branches and tags) and `pull_requests: read` (PR
enrichment) on the target repositories.

Two distinct keys are involved, and the naming is easy to trip over:

- `private_key` — an **SSH** key, used only for git transport when `uri` is an
  `ssh://` / `git@` URL.
- `private_ssh_key` — the **GitHub App's** PEM private key, used to sign the JWT
  that mints installation tokens. Named for consistency with the
  `github-issues` resource.

The token (static or App-minted) is embedded into the git remote URL as
`https://x-access-token:TOKEN@host/...` for clone, push, and tag operations, so
with an `https://` *uri* App auth alone is sufficient and no SSH key is needed.
With a `git@` *uri*, git transport still requires `private_key`.

The `release`, `github-issues`, and `github-deployments` resources are all meant
to authenticate as the *same* GitHub App, so that a release workflow has one
registration to manage and one private key to rotate. The `ol_concourse.lib`
DSL wrappers (`release_resource`, `github_issues`, `github_deployment`) accept
`app_id`/`app_installation_id`/`private_ssh_key` as explicit parameters --
there is no library-wide default, so each pipeline passes its own credential
references for those three fields.

## Docker Image

```
mitodl/concourse-release-resource:latest
```

## License

BSD-3-Clause — Copyright MIT Open Learning
