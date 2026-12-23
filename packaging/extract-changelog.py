#!/usr/bin/env python3
"""Build structured GitHub Release notes from CHANGELOG.md with clean git fallback."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

_HEADING_RE = re.compile(r"^##\s+\[?v?([^\]\s]+)\]?(?:\s+-\s+.*)?$")
_NOISE_SUBJECT_RE = re.compile(
    r"^(?:Release v|Bump version|Merge |Temp workflow|Refresh .*screenshot|Fix .*unit test)",
    re.IGNORECASE,
)


def extract_changelog_section(changelog_text: str, version: str) -> Optional[str]:
    """Extracts the Markdown body for a specific version heading from CHANGELOG.md."""
    target = version.strip().lstrip("vV")
    lines = changelog_text.splitlines()
    collecting = False
    collected: list[str] = []

    for line in lines:
        m = _HEADING_RE.match(line.strip())
        if m:
            if collecting:
                break
            heading_ver = m.group(1).strip().lstrip("vV")
            if heading_ver.lower() == target.lower():
                collecting = True
            continue
        if collecting:
            # Stop before bottom reference-style markdown link block
            if re.match(r"^\[[^\]]+\]:\s+https?://", line.strip()):
                break
            collected.append(line)

    body = "\n".join(collected).strip()
    return body or None


def _run_git(args: list[str]) -> str:
    try:
        res = subprocess.run(
            ["git", *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()
    except Exception:
        return ""


def find_previous_tag(current_tag: str, include_prereleases: bool) -> Optional[str]:
    """Finds the most recent prior version tag before current_tag."""
    raw = _run_git(["-c", "versionsort.suffix=-", "tag", "-l", "--sort=-v:refname", "v*"])
    if not raw:
        return None
    tags = [t.strip() for t in raw.splitlines() if t.strip()]
    seen_current = False
    for tag in tags:
        if tag == current_tag:
            seen_current = True
            continue
        if not seen_current and current_tag in tags:
            continue
        if not include_prereleases and "-" in tag:
            continue
        return tag
    return None


def fallback_commit_bullets(prev_tag: Optional[str], current_ref: str) -> str:
    """Builds a concise bulleted list of non-chore commits when CHANGELOG.md lacks the tag."""
    rev_range = f"{prev_tag}..{current_ref}" if prev_tag else current_ref
    raw = _run_git(["log", "--no-merges", "--pretty=format:%s (%h)", rev_range])
    bullets: list[str] = []
    for line in raw.splitlines():
        subj = line.strip()
        if not subj or _NOISE_SUBJECT_RE.match(subj):
            continue
        bullets.append(f"- {subj}")
    if not bullets:
        return "### Changes\n- Maintenance and stability improvements."
    return "### Changes\n" + "\n".join(bullets)


def build_release_notes(
    tag: str,
    changelog_path: Path,
    repo: str = "BarYamin/bookoo-lm-pi",
    channel: str = "stable",
    prev_tag: Optional[str] = None,
) -> str:
    version = tag.strip().lstrip("vV")
    is_beta = channel == "beta" or "-" in version
    changelog_text = changelog_path.read_text(encoding="utf-8") if changelog_path.exists() else ""

    body = extract_changelog_section(changelog_text, version)
    if not body and is_beta:
        unreleased = extract_changelog_section(changelog_text, "Unreleased")
        if unreleased:
            body = unreleased

    resolved_prev = prev_tag if prev_tag is not None else find_previous_tag(tag, include_prereleases=is_beta)
    if not body:
        body = fallback_commit_bullets(resolved_prev, tag if _run_git(["rev-parse", "--verify", tag]) else "HEAD")

    parts: list[str] = []
    if is_beta:
        parts.append(
            "> **Beta (Experimental) Release:** Available automatically on Pis set to the **Beta** "
            "channel in **System → Software Update (OTA)**. Stable users remain on the latest stable release."
        )
    parts.append(body)

    if is_beta:
        install_cmd = (
            f"curl -fsSL https://raw.githubusercontent.com/{repo}/main/install-deb.sh "
            "| sudo CHANNEL=beta bash"
        )
    else:
        install_cmd = (
            f"curl -fsSL https://raw.githubusercontent.com/{repo}/main/install-deb.sh | sudo bash"
        )

    parts.append(
        "### Install / Upgrade\n"
        "- **Existing Pi:** Open `http://bookoo-bridge.local` → **System** → **Check Latest** → **Pull & Install**.\n"
        "- **Fresh install / CLI:**\n"
        f"  ```bash\n  {install_cmd}\n  ```"
    )

    if resolved_prev:
        parts.append(f"**Full Changelog:** https://github.com/{repo}/compare/{resolved_prev}...{tag}")

    return "\n\n".join(p.strip() for p in parts if p.strip()) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Extract structured release notes for a GitHub Release.")
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v1.5.28 or v1.5.29-beta.1)")
    parser.add_argument("--changelog", default="CHANGELOG.md", help="Path to CHANGELOG.md")
    parser.add_argument("--repo", default="BarYamin/bookoo-lm-pi", help="GitHub owner/repo")
    parser.add_argument("--channel", default="stable", choices=("stable", "beta"))
    args = parser.parse_args(argv)

    notes = build_release_notes(
        tag=args.tag,
        changelog_path=Path(args.changelog),
        repo=args.repo,
        channel=args.channel,
    )
    sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
