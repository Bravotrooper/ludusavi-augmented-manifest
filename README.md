# Ludusavi Augmented Manifest

A weekly, review-gated merge of two public Ludusavi manifest sources:

- **Primary manifest** — [mtkennerly/ludusavi-manifest](https://github.com/mtkennerly/ludusavi-manifest), `data/manifest.yaml`.
- **Additional paths** — [hvmzx/ludusavi-manifests](https://github.com/hvmzx/ludusavi-manifests), `non-steam-manifest.yml`, which provides the non-Steam/Proton prefix paths that hvmzx generates for every primary title.

The output is a single full `manifest.yaml`: every primary entry keeps its titles, metadata, registry paths, install dirs, launch entries, and existing file paths, and gains the extra non-Steam file paths from hvmzx. No primary data is overwritten. A GitHub Actions workflow rebuilds it every week and opens a PR for review instead of committing to `main` directly.

Repository: <https://github.com/Bravotrooper/ludusavi-augmented-manifest>

## Using the manifest in Ludusavi

Once the current update PR has been merged, add the generated manifest as a secondary manifest. Keep the primary manifest enabled.

```yaml
manifest:
  enable: true
  secondary:
    - url: "https://raw.githubusercontent.com/Bravotrooper/ludusavi-augmented-manifest/main/manifest.yaml"
      enable: true
      integration: extend
    # Keep your other secondary manifests AFTER this entry.
    # - url: "https://raw.githubusercontent.com/DogancanYr/ludusavi-piracy-manifest/refs/heads/main/Piracy-manifest.yaml"
    #   enable: true
    #   integration: extend
    # - url: "https://raw.githubusercontent.com/BloodShed-Oni/ludusavi-extra-manifests/main/BS_ex-manifest.yaml"
    #   enable: true
    #   integration: extend
    # - url: "https://raw.githubusercontent.com/hblamo/ludusavi-emudeck-manifest/main/manifest.yml"
    #   enable: true
    #   integration: extend
```

Place this entry **first** in the secondary list and use `integration: extend`. The generated manifest is a full snapshot of the primary entries plus hvmzx paths, so later secondary manifests must load after it. If it is placed last, its primary-derived metadata can overwrite broader conditions added by existing secondaries (for example, BloodShed-Oni broadens two shared save paths from Steam-only to Windows), and `override` would also discard secondary-only paths on overlapping titles. With `extend` first, existing secondaries layer on top and all paths/metadata are retained. Restart Ludusavi or refresh its manifests after merging a PR.

Raw manifest URL after merge:

```text
https://raw.githubusercontent.com/Bravotrooper/ludusavi-augmented-manifest/main/manifest.yaml
```

## How weekly updates work

Workflow: [`.github/workflows/weekly-manifest.yml`](.github/workflows/weekly-manifest.yml)

- Runs on a schedule every **Monday at 05:23 UTC**, and can be started manually with `workflow_dispatch`.
- Installs dependencies, runs the unit tests, downloads both live upstream manifests, and builds `manifest.yaml`.
- Computes the content SHA-256 for both inputs and the merged output.
- Compares the new manifest with the one on `main` and writes a semantic summary: added/removed games, modified games, added/removed paths, metadata changes, and other changed fields.
- If the manifest changed, opens or updates a PR from `automation/weekly-manifest` to `main` using `peter-evans/create-pull-request`.
- **Never auto-merges.** A human reviews and merges the PR. Once merged, `main`'s raw URL serves the updated manifest.
- If nothing changed, the workflow exits successfully without opening or updating a PR.
- On a fresh repository with no committed `manifest.yaml` yet, the first manual or scheduled run treats the generated file as new and opens a PR that adds it.

The generated manifest is large (tens of thousands of games and over 200,000 extra file paths), so GitHub may collapse its file diff. The workflow's PR body and job summary contain a compact, exact semantic diff instead.

### Runner

The job targets the repository-level self-hosted runner `ludusavi-manifest-pc` with labels `self-hosted`, `windows`, `x64`, and `ludusavi-manifest`. It is a normal GitHub Actions runner installed on the owner's always-on Windows PC and started hidden at sign-in. GitHub-hosted runners were not being assigned to this repository's jobs (the jobs stayed queued with no runner), so the workflow uses the local runner to keep the weekly schedule functional.

The workflow only triggers on `schedule` and `workflow_dispatch`; it is not triggered by pull requests or untrusted branches. Runner files live outside the repository under the user's local AppData folder. If GitHub-hosted runners become available, switch `runs-on` to `ubuntu-latest` and use the bash versions of the change-detection/job-summary steps.

### Local fallback schedule

At setup time, GitHub was leaving **all** Actions jobs for this account queued without assigning a runner (GitHub-hosted and self-hosted, across repositories). To keep the weekly updates actually running, a current-user Windows Scheduled Task named `LudusaviAugmentedManifestWeekly` runs Mondays at 02:05 local time (after the 05:23 UTC GitHub schedule in both standard and daylight time). It calls:

```powershell
scripts\run-local-weekly.cmd
```

which runs `scripts/local_weekly_update.py` and appends output to `build/local-weekly.log`. The fallback performs the same flow: build from live sources against `main`, push `automation/weekly-manifest` only when the manifest differs, create or update the review PR with the generated summary, and never merge. It uses the machine's existing Git credential for GitHub and the repository `origin`; no token is stored in the repository. If the GitHub workflow starts working later, it and the fallback target the same branch/PR, so one run is a no-op after the other.

The scheduled task runs only while the user is signed in and the PC is on. The GitHub workflow remains active and will take over automatically when GitHub assigns Actions jobs normally.

## Merge rules

Implemented in [`scripts/build_manifest.py`](scripts/build_manifest.py):

1. The primary manifest is the source of truth for titles and all existing entry fields.
2. For every hvmzx title that also exists in the primary manifest, its `files` mapping is added to the primary entry.
3. If a primary entry has no `files` mapping, an empty one is created before adding paths.
4. Existing primary paths are never replaced. If hvmzx defines the same path, the primary metadata wins and the overlap/conflict is counted.
5. hvmzx's empty-string template key (`""`, used only as a YAML anchor in its standalone file) is not emitted.
6. Overlay-only titles that do not exist in the primary manifest are skipped and reported; they are not added as new titles.
7. Primary titles missing from the hvmzx file are kept unchanged and counted.
8. Output preserves primary title/path order and is serialized deterministically as UTF-8 YAML with `sort_keys=False`.

Each run also reparses the generated YAML and checks it is structurally identical to the in-memory merged object before writing files.

### Upstream credentials and push protection

The upstream primary manifest contains `launch.arguments` for some games that include third-party service credentials (for example, AWS GameLift keys in a game's Steam launch options). GitHub's push protection flags these strings. Because this repository is a generated mirror of public upstream data and must keep primary entries intact, secret scanning push protection is disabled for this repository, and an API push-protection bypass was recorded for the initial manifest branch. Do not reuse any credentials embedded in upstream manifest data.

## Defaults and overrides

Defaults in `scripts/build_manifest.py`:

```text
PRIMARY:   https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml
ADDITIONS: https://raw.githubusercontent.com/hvmzx/ludusavi-manifests/refs/heads/main/non-steam-manifest.yml
```

For local experiments, override them with CLI flags or environment variables:

```powershell
python scripts/build_manifest.py `
  --primary-url https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml `
  --additions-url https://raw.githubusercontent.com/hvmzx/ludusavi-manifests/refs/heads/main/non-steam-manifest.yml `
  --output manifest.yaml `
  --summary build/pr-body.md
```

Environment variable equivalents: `PRIMARY_MANIFEST_URL` and `ADDITIONS_MANIFEST_URL`.

## Local development

Requirements: Python 3.12+ and PyYAML (pinned in `requirements.txt`).

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python scripts/build_manifest.py --output manifest.yaml --summary build/pr-body.md
```

The first full build takes roughly 45–90 seconds locally because it parses and serializes a 50,000+ title YAML manifest. Later runs reparse the existing manifest to produce the review summary.

Artifacts written locally:

- `manifest.yaml` — generated full merged manifest (tracked).
- `build/pr-body.md` — review summary and source hashes (ignored; attached to PRs/workflow job summaries).
- `build/` and Python caches — ignored.

## Tests

`tests/test_build_manifest.py` covers:

- Adding overlay paths to entries that already have `files`, preserving primary metadata.
- Creating `files` for entries that had none without disturbing other fields.
- Primary and overlay inputs remaining unmutated.
- Overlap/metadata-conflict accounting and primary-wins behavior.
- Skipping the empty template key and overlay-only titles.
- Idempotent repeated merges.
- Deterministic YAML serialization and round-trip validity.
- Rejection of malformed manifests and unsafe types.
- Semantic diffs for added/removed games and added/removed/changed paths and fields.
- PR body generation, including source hashes and the initial-generation case.
- HTTP retry behavior for transient failures and no retry for 404 responses.
- End-to-end local build output from fetched fixture bytes.

## Review guide

For an open PR:

1. Read the PR body. It lists exact added/removed games, modified games, added/removed paths, and changed metadata/fields relative to the manifest currently on `main`.
2. Confirm the listed upstream changes make sense. Source SHA-256 values for both inputs and the output are included in the PR body.
3. If the diff UI is collapsed because of the file size, check out the PR branch locally and run the semantic diff or inspect the changed titles listed in the PR body.
4. Merge the PR to publish the manifest. The next scheduled run will build another PR only if something changes.

## Upstream credit

- [mtkennerly/ludusavi-manifest](https://github.com/mtkennerly/ludusavi-manifest) — primary Ludusavi save-data manifest.
- [hvmzx/ludusavi-manifests](https://github.com/hvmzx/ludusavi-manifests) — generated non-Steam/Template path additions. This repository consumes its published `non-steam-manifest.yml`; it does not modify the upstream repository.
