# FalkorDB/.github

Organization-wide defaults and shared automation for every repository in the
[FalkorDB](https://github.com/FalkorDB) GitHub organization.

> Looking for FalkorDB itself? Head to [FalkorDB/FalkorDB](https://github.com/FalkorDB/FalkorDB),
> the [docs](https://docs.falkordb.com), or [www.falkordb.com](https://www.falkordb.com).

## What's in this repository

| Path | Purpose |
| ---- | ------- |
| [`profile/README.md`](profile/README.md) | The page shown on the [organization profile](https://github.com/FalkorDB). |
| [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) | Default Code of Conduct ([Contributor Covenant 2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/)). |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Default contribution guidelines: licensing, issues vs. Discussions, PR flow. |
| [`SECURITY.md`](SECURITY.md) | Default security policy and vulnerability reporting process. |
| [`.github/workflows/report-scheduled-failure.yml`](.github/workflows/report-scheduled-failure.yml) | Reusable workflow that reports failing nightly runs against `falkordb/falkordb:edge`. |
| [`.github/workflows/release-notes.yml`](.github/workflows/release-notes.yml) | Reusable workflow that rewrites a release's auto-generated notes into user-facing ones. Its scripts live in [`.github/scripts/release-notes/`](.github/scripts/release-notes). |
| [`.github/workflows/release-marketing.yml`](.github/workflows/release-marketing.yml) | Reviews public releases, sends noteworthy drafts to Google Chat, and optionally announces them on Discord and queues them in Buffer. Its scripts live in [`.github/scripts/release-marketing/`](.github/scripts/release-marketing). |

## Default community health files

GitHub uses the `CODE_OF_CONDUCT.md`, `CONTRIBUTING.md` and `SECURITY.md` in this
repository for any FalkorDB repository that doesn't have its own copy (in its root,
`docs/` or `.github/` folder). A repository's own file always takes precedence.

Because these files apply to every repository at once, keep them generic: anything
specific to one project belongs in that project's own repository.

## Reusable workflows

Call a shared workflow at `@main`:

```yaml
jobs:
  <job-id>:
    uses: FalkorDB/.github/.github/workflows/<name>.yml@main
```

That way a fix merged here reaches every project on its next run, with no change in
each repository. It also means every change here runs with the callers' secrets and
tokens, so it must go through a reviewed pull request, never a direct push.

Pinning a full commit SHA instead is still fine, for a repository that wants to take
changes on its own schedule. Dependabot's `github-actions` ecosystem keeps such pins
current where it is enabled; the client libraries call `report-scheduled-failure`
this way.

### `report-scheduled-failure`

A cron-triggered workflow has nobody watching it, so a failing nightly run can go
unnoticed. This workflow posts the failure to the drivers team's Google Chat, or,
if no webhook is configured, opens (and then comments on) a single tracking issue
labelled `nightly-edge-failure` in the calling repository.

Call it from the workflow that runs against `falkordb/falkordb:edge`:

```yaml
report-scheduled-failure:
  name: Report scheduled failure
  needs: [build]  # every job the run should be considered failed for
  if: ${{ always() && github.event_name == 'schedule' && contains(needs.*.result, 'failure') }}
  permissions:
    issues: write  # required: a called workflow can only downgrade permissions
  uses: FalkorDB/.github/.github/workflows/report-scheduled-failure.yml@main
  secrets:
    DRIVERS_GOOGLE_CHAT_WEBHOOK_URL: ${{ secrets.DRIVERS_GOOGLE_CHAT_WEBHOOK_URL }}
```

| Name | Kind | Required | Description |
| ---- | ---- | -------- | ----------- |
| `issue-title` | input | no | Title of the tracking issue. Defaults to `CI is failing against falkordb/falkordb:edge`; keep it stable per repository. |
| `DRIVERS_GOOGLE_CHAT_WEBHOOK_URL` | secret | no | Google Chat incoming webhook. When unset, the tracking-issue fallback is used. |

### `release-notes`

GitHub's auto-generated release notes list PR titles, most of which mean little to
users. When a release is published, this workflow rewrites them with Copilot CLI:

- It drops changes users don't notice, such as dependency bumps, CI and refactors.
- It writes one plain sentence per remaining change, under features, improvements,
  fixes, security and deployment.
- It keeps GitHub's original notes collapsed at the bottom.

Reruns start again from those originals, so running it twice never rewrites the
rewrite.

Call it from a workflow of its own, so the repository also gets a manual **Run
workflow** button for one tag, a range of tags, or a dry run that only prints the
result. The header of [`release-notes.yml`](.github/workflows/release-notes.yml) has
the full caller to copy, including those manual inputs; its core is:

```yaml
jobs:
  polish:
    permissions:
      contents: write       # edit the release
      pull-requests: read   # read the PRs it lists
      id-token: write       # find this workflow's commit, to run its scripts
      copilot-requests: write # run Copilot CLI
    uses: FalkorDB/.github/.github/workflows/release-notes.yml@main
    with:
      product: FalkorDB Python client
      product-description: the Python library for FalkorDB graph databases
      tag: ${{ inputs.tag }}
      from-tag: ${{ inputs.from_tag }}
      dry-run: ${{ inputs.dry_run || false }}
```

| Name | Kind | Required | Description |
| ---- | ---- | -------- | ----------- |
| `product` | input | yes | The product's name as the notes should call it. |
| `product-description` | input | no | One phrase on what the product is, for the model's context. |
| `whats-new` | input | no | Lead the notes with a short `## What's New` section. Only for a product that shows it to users after they upgrade, as FalkorDB Browser does. Defaults to `false`. |
| `tag` | input | no | Release tag to rewrite, or the newest one of a range. Empty on a release event. |
| `from-tag` | input | no | Oldest tag of a range; every published release from it through `tag` is rewritten. |
| `dry-run` | input | no | Print the new notes without updating the release. |
| `RELEASE_NOTES_COPILOT_MODEL` | variable | no | Copilot model to use; defaults to the Copilot CLI default. Set on the organization or the calling repository. |

Enable **Allow use of Copilot CLI billed to the organization** in the
organization's Copilot policies. The caller must grant `copilot-requests: write`.

A leftover `## Download` section between `<!-- release-downloads:start -->` and
`<!-- release-downloads:end -->` lines, from FalkorDB Browser's older notes, is never shown
to the model and is dropped.

Before relying on it, run it by hand with **dry-run** on to check the output.
The polisher rejects responses with multiple assistant messages or a missing
final completion marker; these checks catch some incomplete responses but do
not prove that the generated notes are complete or correct. PR descriptions
are capped and truncation is logged.

Release notes and release marketing share the pinned Copilot CLI dependency in
`.github/scripts/release-marketing/package-lock.json`; changing it affects both
workflows.

### `release-marketing`

Unlike the workflows above, this one is not called from other repositories: it runs
here on a schedule, every 30 minutes, and covers **every** public, active, non-fork
repository in the organization, including ones created later. Private repositories
are never reviewed, because this repository's Actions logs are public. Each release
published since the previous run (prereleases included) is reviewed from its notes.
A concrete new capability or substantial user-facing improvement gets a short
social-post draft and the release link in marketing's Google Chat space. Routine
maintenance, empty notes and releases without a supported feature claim produce no
message. For version tags with a nonzero patch component (such as `v1.2.3`),
the reviewer must identify a genuinely new capability and quote a complete
release-note line verbatim. It can be a list item under the **New features**
heading produced by the release-notes workflow, or a `feat:` or `feat(scope):`
line with or without a Markdown list marker. The gate rejects maintenance
wording such as fixes, dependency bumps, reliability or performance improvements,
documentation, refactors, and changes to existing defaults or configuration.
This conservative check can also skip feature entries containing those terms.
This applies to Google Chat, Discord and Buffer. Discord announcements and Buffer
scheduling are independently optional; with neither configured, marketing
decides what to publish.

Setup, once, on the organization or this repository:

1. Create an incoming webhook in the marketing Google Chat space and save its full
   URL as the Actions secret `MARKETING_GOOGLE_CHAT_WEBHOOK_URL`.
2. The review runs on GitHub Copilot (Copilot CLI, authenticated with the job's
   own token and billed to the organization), so no AI key is needed. In the
   organization's Copilot policies, keep **Allow use of Copilot CLI billed to the
   organization** enabled. Optionally set the variable
   `RELEASE_MARKETING_COPILOT_MODEL` to pin a model; otherwise Copilot's default
   is used.
3. Optional, to also announce on Discord: in the Discord server, open the
   announcements channel's **Settings > Integrations > Webhooks**, create a webhook
   and save its URL as the Actions secret `DISCORD_ANNOUNCEMENTS_WEBHOOK_URL`. These
   posts are public and are not reviewed by a person first. They never ping
   `@everyone`, roles or users. Drafts containing URLs, `www.` addresses, Markdown
   links or common-TLD domains (such as `example.com`) are rejected; this check is
   best effort, so unusual link forms may slip through. The webhook URL is validated before sending the
   Chat draft. Before posting, the workflow checkpoints a Discord-attempt marker.
   Explicit HTTP rejections (such as a 429 rate limit) are retried normally; the
   draft already sent to Chat is saved, so retries post only to Discord without
   calling Copilot or resending the Chat draft.
   Network failures, timeouts, and server errors can have ambiguous outcomes, so
   the run fails and does not automatically retry those releases; check the channel
   before recovering. If a runner is forcibly terminated before GitHub Actions
   saves its cache, the marker may be lost, so verify Discord before manually
   rerunning a release.
4. Optional, to queue posts in Buffer: create a [Buffer API key](https://publish.buffer.com/settings/api)
   and store it as the Actions secret `BUFFER_API_KEY`. Follow [Buffer's channel lookup
   guide](https://developers.buffer.com/guides/your-first-post.html) and set the Actions
   variable `BUFFER_CHANNEL_IDS` to a comma-separated list of channel IDs. Set both
   values or leave both unset. Use channels that accept text and a link within their
   length limits (drafts can be 450 characters before the link). For channels Buffer
   identifies as Bluesky, overlong posts are shortened to 300 graphemes, including
   the full release link and a prerelease label when applicable.

   After Chat and any configured Discord announcement succeed, each distinct Buffer
   channel gets the announcement and release link for its **next scheduled slot**, without
   human review. Explicit rejections retry only the affected channels. For uncertain
   outcomes, check the affected Buffer queue manually before reposting. Logs number
   channels in configuration order, starting at 1. As with Discord, losing the Actions
   cache can cause duplicates.

Run it by hand with **dry-run** (the default) to print drafts without sending
them; set **since** to review an earlier period. The releases already handled are
kept in this repository's Actions cache, so each is reviewed once; if that state is
lost, only the last hour is reviewed again rather than the whole backlog. A failed
review fails the run and is retried on every run for up to 24 hours; after that the
run logs a warning naming the release so it can be reviewed by hand.
Each run reviews at most four releases, keeping worst-case Copilot time below the
30-minute job limit; any backlog stays eligible for the next run. Progress is
atomically saved after each release.

GitHub disables scheduled workflows in a public repository after 60 days without
activity; re-enable it from the Actions tab if that happens.

## Contributing

Changes to this repository affect the whole organization, so please open a pull
request rather than pushing to `main`. See [CONTRIBUTING.md](CONTRIBUTING.md) for
the general process, and report security issues privately as described in
[SECURITY.md](SECURITY.md).

## Community

- [Discord](https://discord.gg/6M4QwDXn2w)
- [GitHub Discussions](https://github.com/orgs/FalkorDB/discussions)
- [FalkorDB Cloud](https://app.falkordb.cloud)
