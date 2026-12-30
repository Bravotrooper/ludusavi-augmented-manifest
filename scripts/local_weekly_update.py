#!/usr/bin/env python3
"""Local fallback weekly updater for the same review-PR flow as GitHub Actions.

The scheduled GitHub Actions workflow remains the primary automation. This
script exists so the same PR can still be refreshed from this PC while the
repository's GitHub Actions jobs are queued/unassigned by GitHub. It:

1. builds the current merged manifest with main as the comparison base,
2. commits/pushes automation/weekly-manifest only when needed,
3. creates or updates the review PR with the generated summary,
4. never merges anything.

It uses the machine's stored Git credential (via `git credential fill`) and
the existing `origin` remote; the token is never printed or written to disk.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV = dict(os.environ)
GIT_ENV.setdefault("GIT_TERMINAL_PROMPT", "0")


def log(message: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{stamp}] {message}", flush=True)


def run(
    args: list[str],
    *,
    cwd: Path = ROOT,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        input=input_text,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=GIT_ENV,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(args)}\n"
            f"STDOUT: {proc.stdout[-2000:]}\nSTDERR: {proc.stderr[-2000:]}"
        )
    return proc


def git(*args: str, cwd: Path = ROOT, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], cwd=cwd, check=check)


def get_token() -> str:
    env_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if env_token:
        return env_token
    proc = run(["git", "credential", "fill"], input_text="protocol=https\nhost=github.com\n\n")
    for line in proc.stdout.splitlines():
        if line.startswith("password="):
            token = line.split("=", 1)[1].strip()
            if token:
                return token
    raise RuntimeError("No stored GitHub credential was available from `git credential fill`.")


def api(repo: str, token: str, method: str, path: str, data: dict | None = None):
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        data=None if data is None else json.dumps(data).encode("utf-8"),
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "ludusavi-augmented-manifest-local-fallback",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            body = response.read()
            return json.loads(body.decode("utf-8")) if body else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:2000]
        raise RuntimeError(f"GitHub API {method} {path} failed: HTTP {exc.code}: {detail}") from exc


def remove_worktree(path: Path) -> None:
    if path.exists():
        git("worktree", "remove", "--force", str(path), check=False)
        if path.exists():
            shutil.rmtree(path)
    git("worktree", "prune", check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="Bravotrooper/ludusavi-augmented-manifest")
    parser.add_argument("--base", default="main")
    parser.add_argument("--branch", default="automation/weekly-manifest")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "build" / "local-weekly-worktrees")
    args = parser.parse_args(argv)

    owner = args.repo.split("/", 1)[0]
    token = get_token()
    work_dir = args.work_dir if args.work_dir.is_absolute() else ROOT / args.work_dir
    build_wt = work_dir / "build"
    pr_wt = work_dir / "pr"

    log(f"Local fallback run for {args.repo} ({args.base} <- {args.branch})")
    git("fetch", "origin", args.base)
    open_prs = api(
        args.repo,
        token,
        "GET",
        f"/pulls?state=open&head={owner}:{args.branch}&base={args.base}",
    )
    pr = open_prs[0] if open_prs else None
    remote_branch = git("ls-remote", "--heads", "origin", args.branch, check=False).stdout.strip()
    branch_exists = bool(remote_branch)
    if branch_exists:
        git("fetch", "origin", args.branch)
    if pr is not None:
        log(f"Found open review PR #{pr['number']}: {pr['html_url']}")
    else:
        log("No open review PR for the automation branch.")

    remove_worktree(build_wt)
    remove_worktree(pr_wt)
    try:
        work_dir.mkdir(parents=True, exist_ok=True)

        # Build in a clean checkout of main so the generated body is always
        # relative to the actual review base.
        git("worktree", "add", "--detach", str(build_wt), f"origin/{args.base}")
        build_proc = run(
            [
                sys.executable,
                str(build_wt / "scripts" / "build_manifest.py"),
                "--output",
                str(build_wt / "manifest.yaml"),
                "--summary",
                str(build_wt / "build" / "pr-body.md"),
            ],
            cwd=build_wt,
            check=False,
        )
        if build_proc.stdout.strip():
            log(build_proc.stdout.strip())
        if build_proc.stderr.strip():
            log("build stderr:\n" + build_proc.stderr.strip())
        if build_proc.returncode != 0:
            raise RuntimeError(f"build_manifest.py failed with exit code {build_proc.returncode}")

        manifest_bytes = (build_wt / "manifest.yaml").read_bytes()
        body = (build_wt / "build" / "pr-body.md").read_text(encoding="utf-8")
        differs_from_main = (
            "Initial baseline generation" in body
            or "No semantic differences from the previous manifest." not in body
        )

        if not differs_from_main and pr is None:
            log("No manifest changes versus main; no PR needed.")
            return 0

        # Prepare the automation branch. If an open PR exists, build on top of
        # its current tip (fast-forward push). Otherwise start from main and
        # replace any stale branch left by a closed PR.
        start_ref = f"origin/{args.branch}" if branch_exists and pr is not None else f"origin/{args.base}"
        git("worktree", "add", "--detach", str(pr_wt), start_ref)
        (pr_wt / "manifest.yaml").write_bytes(manifest_bytes)
        git("add", "manifest.yaml", cwd=pr_wt)
        staged = git("diff", "--cached", "--quiet", cwd=pr_wt, check=False)
        changed = staged.returncode != 0
        pushed_sha = None

        if changed:
            git(
                "-c",
                "user.name=Ludusavi Manifest Bot",
                "-c",
                "user.email=actions@users.noreply.github.com",
                "commit",
                "-m",
                "chore: update merged Ludusavi manifest",
                cwd=pr_wt,
            )
            refspec = f"HEAD:refs/heads/{args.branch}"
            push_args = ["push", "origin", refspec]
            if pr is None:
                push_args.insert(1, "--force")
            push_proc = git(*push_args, cwd=pr_wt, check=False)
            if push_proc.returncode != 0:
                raise RuntimeError(f"git push failed: {push_proc.stderr[-1500:]}")
            pushed_sha = git("rev-parse", "HEAD", cwd=pr_wt).stdout.strip()
            log(f"Pushed {pushed_sha[:10]} to {args.branch}.")
        else:
            log("Automation branch already contains this manifest; no new commit needed.")

        if pr is not None:
            updated = api(args.repo, token, "PATCH", f"/pulls/{pr['number']}", {"body": body})
            log(f"Updated review PR #{updated['number']}: {updated['html_url']}")
            log(f"PR body updated; branch changed in this run: {changed}")
        else:
            created = api(
                args.repo,
                token,
                "POST",
                "/pulls",
                {
                    "title": "Weekly Ludusavi manifest update",
                    "head": args.branch,
                    "base": args.base,
                    "body": body,
                    "draft": False,
                },
            )
            try:
                api(
                    args.repo,
                    token,
                    "POST",
                    f"/issues/{created['number']}/labels",
                    {"labels": ["automated", "manifest"]},
                )
            except Exception as exc:  # labels are optional; do not hide the PR
                log(f"Warning: could not add labels: {exc}")
            log(f"Created review PR #{created['number']}: {created['html_url']}")
        return 0
    finally:
        remove_worktree(build_wt)
        remove_worktree(pr_wt)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1)
