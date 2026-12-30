#!/usr/bin/env python3
"""Build a merged Ludusavi manifest: primary manifest + hvmzx extra paths.

The primary manifest remains the source of truth for game titles and existing
entry data. The hvmzx `non-steam-manifest.yml` is used as an additions overlay:
its `files` entries are appended to matching primary entries without
overwriting any path or metadata that the primary manifest already defines.

The script is intentionally standard-library + PyYAML only so it is easy to run
both locally and in GitHub Actions.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PRIMARY_URL = (
    "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/"
    "refs/heads/data/data/manifest.yaml"
)
DEFAULT_ADDITIONS_URL = (
    "https://raw.githubusercontent.com/hvmzx/ludusavi-manifests/"
    "refs/heads/main/non-steam-manifest.yml"
)
USER_AGENT = "ludusavi-augmented-manifest/1.0"

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


class ManifestError(RuntimeError):
    """Raised when a downloaded or generated manifest is not usable."""


@dataclass
class MergeStats:
    primary_titles: int = 0
    addition_titles: int = 0
    matched_titles: int = 0
    overlay_paths_seen: int = 0
    paths_added: int = 0
    overlapping_paths: int = 0
    metadata_conflicts: int = 0
    overlay_only_titles: list[str] = field(default_factory=list)
    primary_without_overlay: list[str] = field(default_factory=list)


@dataclass
class GameChange:
    title: str
    added_paths: list[str]
    removed_paths: list[str]
    changed_path_metadata: list[str]
    changed_fields: list[str]


@dataclass
class ManifestDiff:
    added_games: list[str]
    removed_games: list[str]
    modified_games: list[GameChange]

    @property
    def changed(self) -> bool:
        return bool(self.added_games or self.removed_games or self.modified_games)


def _validate_entry_files(entry: dict[str, Any], *, source: str, title: str) -> None:
    if "files" not in entry or entry["files"] is None:
        return
    files = entry["files"]
    if not isinstance(files, dict):
        raise ManifestError(f"{source}: entry {title!r} has a non-mapping 'files' field")
    for path, metadata in files.items():
        if not isinstance(path, str) or not path:
            raise ManifestError(f"{source}: entry {title!r} has an empty or non-string file path")
        if metadata is not None and not isinstance(metadata, dict):
            raise ManifestError(
                f"{source}: entry {title!r} path {path!r} has non-mapping metadata"
            )


def validate_manifest(manifest: Any, *, source: str, allow_template_key: bool = False) -> None:
    """Validate the subset of Ludusavi manifest structure we depend on."""
    if not isinstance(manifest, dict) or not manifest:
        raise ManifestError(f"{source}: top-level YAML value must be a non-empty mapping")
    for title, entry in manifest.items():
        if not isinstance(title, str) or (not title and not allow_template_key):
            raise ManifestError(f"{source}: invalid or empty game title {title!r}")
        if title == "" and allow_template_key:
            if not isinstance(entry, dict):
                raise ManifestError(f"{source}: template entry must be a mapping")
            _validate_entry_files(entry, source=source, title=title)
            continue
        if not isinstance(entry, dict):
            raise ManifestError(f"{source}: entry {title!r} must be a mapping")
        _validate_entry_files(entry, source=source, title=title)


def parse_manifest_bytes(data: bytes, *, source: str, allow_template_key: bool = False) -> dict[str, Any]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ManifestError(f"{source}: not valid UTF-8: {exc}") from exc
    try:
        parsed = yaml.load(text, Loader=YAML_LOADER)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{source}: invalid YAML: {exc}") from exc
    validate_manifest(parsed, source=source, allow_template_key=allow_template_key)
    return parsed


def merge_manifests(
    primary: dict[str, Any], additions: dict[str, Any]
) -> tuple[dict[str, Any], MergeStats]:
    """Return a merged copy of *primary* with *additions*' files added.

    Rules:
    - Only titles already present in the primary manifest are modified.
    - A title without a ``files`` mapping gets one.
    - New paths and metadata are appended from the overlay.
    - If the primary already defines the same path, primary metadata wins and
      nothing is overwritten. Conflicts are counted for the report.
    - The overlay's empty-string template key (used by hvmzx as a YAML anchor)
      is not emitted as a game.
    """
    validate_manifest(primary, source="primary manifest")
    validate_manifest(additions, source="additions manifest", allow_template_key=True)

    merged = copy.deepcopy(primary)
    stats = MergeStats(primary_titles=len(merged))
    overlay_titles = {title: entry for title, entry in additions.items() if title != ""}
    stats.addition_titles = len(overlay_titles)

    for title, overlay_entry in overlay_titles.items():
        if title not in merged:
            stats.overlay_only_titles.append(title)
            continue

        extra_files = overlay_entry.get("files") or {}
        if not extra_files:
            continue

        entry = merged[title]
        if entry.get("files") is None:
            entry["files"] = {}
        files = entry["files"]
        if not isinstance(files, dict):
            raise ManifestError(f"primary manifest: entry {title!r} has a non-mapping 'files' field")

        stats.matched_titles += 1
        for path, metadata in extra_files.items():
            stats.overlay_paths_seen += 1
            if path in files:
                stats.overlapping_paths += 1
                if files[path] != metadata:
                    stats.metadata_conflicts += 1
                continue
            files[path] = copy.deepcopy({} if metadata is None else metadata)
            stats.paths_added += 1

    stats.primary_without_overlay = [title for title in merged if title not in overlay_titles]
    return merged, stats


def dump_manifest(manifest: dict[str, Any]) -> str:
    """Serialize deterministically, preserving title/path insertion order."""
    text = yaml.dump(
        manifest,
        Dumper=YAML_DUMPER,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        explicit_start=True,
        width=4096,
    )
    if not text.endswith("\n"):
        text += "\n"
    return text


def diff_manifests(previous: dict[str, Any], current: dict[str, Any]) -> ManifestDiff:
    added_games = [title for title in current if title not in previous]
    removed_games = [title for title in previous if title not in current]
    modified: list[GameChange] = []

    for title, current_entry in current.items():
        if title not in previous:
            continue
        previous_entry = previous[title]
        if previous_entry == current_entry:
            continue

        previous_files = previous_entry.get("files") or {}
        current_files = current_entry.get("files") or {}
        added_paths = [path for path in current_files if path not in previous_files]
        removed_paths = [path for path in previous_files if path not in current_files]
        changed_metadata = [
            path
            for path in current_files
            if path in previous_files and current_files[path] != previous_files[path]
        ]
        other_keys = (set(previous_entry) | set(current_entry)) - {"files"}
        changed_fields = sorted(
            key for key in other_keys if previous_entry.get(key) != current_entry.get(key)
        )
        modified.append(
            GameChange(
                title=title,
                added_paths=added_paths,
                removed_paths=removed_paths,
                changed_path_metadata=changed_metadata,
                changed_fields=changed_fields,
            )
        )

    return ManifestDiff(added_games=added_games, removed_games=removed_games, modified_games=modified)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_bytes(
    url: str,
    *,
    attempts: int = 4,
    timeout: float = 90.0,
    backoff: float = 2.0,
    sleep=time.sleep,
) -> bytes:
    """Download *url* with retries for transient network/HTTP failures."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read()
            if not data:
                raise ManifestError(f"Empty response from {url}")
            return data
        except urllib.error.HTTPError as exc:
            last_error = exc
            code = exc.code
            exc.close()
            if code not in (408, 425, 429, 500, 502, 503, 504) or attempt == attempts:
                raise ManifestError(f"HTTP {code} fetching {url}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == attempts:
                raise ManifestError(f"Network error fetching {url}: {exc}") from exc
        if attempt < attempts:
            sleep(backoff * (2 ** (attempt - 1)))
    raise ManifestError(f"Failed to fetch {url}: {last_error}")


def _safe_code(value: str, *, limit: int = 180) -> str:
    cleaned = value.replace("\r", " ").replace("\n", " ").replace("`", "'")
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return f"`{cleaned}`"


def _name_list(title: str, names: list[str], limit: int) -> list[str]:
    if not names:
        return []
    shown = names[:limit]
    lines = [f"### {title} ({len(names):,})", ""]
    lines.extend(f"- {_safe_code(name)}" for name in shown)
    if len(names) > limit:
        lines.append(f"- …and {len(names) - limit:,} more")
    lines.append("")
    return lines


def render_pr_body(
    *,
    stats: MergeStats,
    diff: ManifestDiff | None,
    generated_at: str,
    primary_url: str,
    additions_url: str,
    primary_sha256: str,
    additions_sha256: str,
    primary_bytes: int,
    additions_bytes: int,
    output_sha256: str,
) -> str:
    """Create a human-reviewable PR body that does not depend on the huge diff."""
    lines: list[str] = [
        "## Automated Ludusavi manifest update",
        "",
        "This PR regenerates `manifest.yaml` from the primary Ludusavi manifest and the "
        "extra paths published by `hvmzx/ludusavi-manifests`. It is opened automatically "
        "for review and is never auto-merged.",
        "",
        "### Generated manifest",
        "",
        f"- Games: **{stats.primary_titles:,}**",
        f"- Addition entries: **{stats.addition_titles:,}**",
        f"- Matched titles: **{stats.matched_titles:,}**",
        f"- Extra paths added in this merge: **{stats.paths_added:,}**",
        f"- Existing paths preserved from primary: **{stats.overlapping_paths:,}** "
        f"(metadata conflicts: {stats.metadata_conflicts:,})",
        f"- Overlay-only titles skipped (not in primary): **{len(stats.overlay_only_titles):,}**",
        f"- Primary titles with no overlay entry: **{len(stats.primary_without_overlay):,}**",
        f"- Output SHA-256: {_safe_code(output_sha256, limit=80)}",
        f"- Generated at: {generated_at}",
        "",
        "### Sources",
        "",
        f"- Primary: {primary_url}  ",
        f"  SHA-256 {_safe_code(primary_sha256, limit=80)} · {primary_bytes:,} bytes",
        f"- Additional paths: {additions_url}  ",
        f"  SHA-256 {_safe_code(additions_sha256, limit=80)} · {additions_bytes:,} bytes",
        "",
        "### Changes since the manifest on `main`",
        "",
    ]

    if diff is None:
        lines.append("- Initial baseline generation; there was no previous manifest to compare.")
    elif not diff.changed:
        lines.append("- No semantic differences from the previous manifest.")
    else:
        lines.extend(
            [
                f"- Added games: **{len(diff.added_games):,}**",
                f"- Removed games: **{len(diff.removed_games):,}**",
                f"- Modified games: **{len(diff.modified_games):,}**",
                "",
            ]
        )
        lines.extend(_name_list("Added games", diff.added_games, 40))
        lines.extend(_name_list("Removed games", diff.removed_games, 40))

        if diff.modified_games:
            lines.extend(["### Modified games", ""])
            shown = diff.modified_games[:30]
            for change in shown:
                summary = (
                    f"+{len(change.added_paths):,} path(s), "
                    f"-{len(change.removed_paths):,} path(s), "
                    f"~{len(change.changed_path_metadata):,} metadata change(s)"
                )
                if change.changed_fields:
                    summary += ", other fields: " + ", ".join(
                        _safe_code(field, limit=60) for field in change.changed_fields
                    )
                lines.append(f"- {_safe_code(change.title)} — {summary}")
                for path in change.added_paths[:6]:
                    lines.append(f"  - added {_safe_code(path)}")
                if len(change.added_paths) > 6:
                    lines.append(f"  - …and {len(change.added_paths) - 6:,} more added path(s)")
                for path in change.removed_paths[:3]:
                    lines.append(f"  - removed {_safe_code(path)}")
                if len(change.removed_paths) > 3:
                    lines.append(f"  - …and {len(change.removed_paths) - 3:,} more removed path(s)")
            if len(diff.modified_games) > len(shown):
                lines.append(
                    f"- …and {len(diff.modified_games) - len(shown):,} more modified games"
                )
            lines.append("")

    if stats.overlay_only_titles:
        lines.extend(_name_list("Overlay-only titles skipped", stats.overlay_only_titles, 20))

    if lines and lines[-1] != "":
        lines.append("")
    lines.extend(
        [
            "### Review notes",
            "",
            "- Existing primary paths and metadata are never overwritten by the overlay.",
            "- Only titles already present in the primary manifest are changed.",
            "- `manifest.yaml` is a full merged manifest; merging this PR publishes it at the "
            "repository's raw URL for Ludusavi.",
            "- GitHub may collapse the generated manifest diff because of its size; the semantic "
            "summary above is generated from the exact before/after objects.",
            "",
            "_Generated by `.github/workflows/weekly-manifest.yml`._",
            "",
        ]
    )
    return "\n".join(lines)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def build(
    *,
    primary_url: str,
    additions_url: str,
    output: Path,
    summary: Path,
    generated_at: str | None = None,
) -> tuple[MergeStats, ManifestDiff | None, dict[str, Any]]:
    primary_raw = fetch_bytes(primary_url)
    additions_raw = fetch_bytes(additions_url)
    primary = parse_manifest_bytes(primary_raw, source="primary manifest")
    additions = parse_manifest_bytes(
        additions_raw, source="additions manifest", allow_template_key=True
    )

    merged, stats = merge_manifests(primary, additions)
    validate_manifest(merged, source="merged manifest")
    output_text = dump_manifest(merged)
    output_raw = output_text.encode("utf-8")
    output_sha = sha256_hex(output_raw)

    previous = None
    if output.exists():
        previous = parse_manifest_bytes(output.read_bytes(), source="previous manifest")
    diff = diff_manifests(previous, merged) if previous is not None else None
    del previous, primary, additions

    # Guard against emitter bugs by reparsing exactly what will be committed.
    reparsed = parse_manifest_bytes(output_raw, source="generated manifest round-trip")
    if reparsed != merged:
        raise ManifestError("Generated manifest did not survive a YAML round-trip unchanged.")
    del reparsed

    timestamp = generated_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    body = render_pr_body(
        stats=stats,
        diff=diff,
        generated_at=timestamp,
        primary_url=primary_url,
        additions_url=additions_url,
        primary_sha256=sha256_hex(primary_raw),
        additions_sha256=sha256_hex(additions_raw),
        primary_bytes=len(primary_raw),
        additions_bytes=len(additions_raw),
        output_sha256=output_sha,
    )

    atomic_write_text(output, output_text)
    atomic_write_text(summary, body)

    info = {
        "output_sha256": output_sha,
        "output_bytes": len(output_raw),
        "paths_added": stats.paths_added,
        "overlapping_paths": stats.overlapping_paths,
        "metadata_conflicts": stats.metadata_conflicts,
        "games": stats.primary_titles,
        "matched_titles": stats.matched_titles,
        "changed": True if diff is None else diff.changed,
        "added_games": len(diff.added_games) if diff else None,
        "removed_games": len(diff.removed_games) if diff else None,
        "modified_games": len(diff.modified_games) if diff else None,
    }
    return stats, diff, info


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--primary-url", default=os.environ.get("PRIMARY_MANIFEST_URL", DEFAULT_PRIMARY_URL))
    parser.add_argument(
        "--additions-url", default=os.environ.get("ADDITIONS_MANIFEST_URL", DEFAULT_ADDITIONS_URL)
    )
    parser.add_argument("--output", type=Path, default=Path("manifest.yaml"))
    parser.add_argument("--summary", type=Path, default=Path("build/pr-body.md"))
    parser.add_argument(
        "--generated-at",
        default=None,
        help="Override the timestamp shown in the PR body (useful for reproducible local runs).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        stats, diff, info = build(
            primary_url=args.primary_url,
            additions_url=args.additions_url,
            output=args.output,
            summary=args.summary,
            generated_at=args.generated_at,
        )
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Games: {stats.primary_titles:,}")
    print(f"Matched hvmzx titles: {stats.matched_titles:,}")
    print(f"Extra paths added: {stats.paths_added:,} (existing primary paths kept: {stats.overlapping_paths:,})")
    print(f"Overlay-only titles skipped: {len(stats.overlay_only_titles)}")
    print(f"Output: {args.output} ({info['output_bytes']:,} bytes, sha256 {info['output_sha256']})")
    if diff is None:
        print("Previous manifest: none (baseline generation)")
    else:
        print(
            "Changes vs previous manifest: "
            f"+{len(diff.added_games)} games, -{len(diff.removed_games)} games, "
            f"~{len(diff.modified_games)} modified"
        )
    print(f"Review summary: {args.summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
