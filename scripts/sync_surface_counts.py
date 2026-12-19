#!/usr/bin/env python3
"""Sync surface counts (commands / MCP tools / languages) AND the release
version across every doc / template / registry surface that quotes them.

Two independent passes with two different sources of truth:

1. **Surface counts** — ``roam.surface_counts.collect_surface_counts()``.
2. **Release version** (W1501) — TWO sources, because version literals are
   not one class. ``identity`` literals (what this artifact calls itself:
   ``CITATION.cff``, ``codemeta.json``, the plugin manifest, generated doc
   headers) sync from ``pyproject.toml -> version``. ``install`` literals
   (what a reader or a machine is told to FETCH: ``roam-code==X``,
   ``Cranot/roam-code@vX``, the composite action's ``version`` input and
   default, ``server.json``'s package pin) sync from the last PUBLISHED
   release — the highest ``v*`` tag — because a version that is not published
   cannot be installed. Historical records are exempt by explicit registry;
   see ``_VERSION_PIN_EXEMPT`` and the class taxonomy below it.

For the count pass, this script reads the live counts and rewrites every
doc-surface that quotes them: server.json, the mcp-server-card family (below),
the Cloudflare-served landing-page HTML / llms.txt / docs pages, the
Claude Code skill, the in-repo CI integration doc, AND the **free-form
(non-marker) count phrases** in README.md / CLAUDE.md / AGENTS.md /
CONTRIBUTING.md (directory-tree comments, MCP-section prose, the
contributor reference table).

See also: ``dev/build_readme_counts.py``
    The two scripts are intentional cousins, not duplicates. This one
    (``sync_surface_counts.py``) handles **free-form prose surfaces**
    via regex substitution: the landing-page HTML pages, llms.txt,
    ``server.json``, ``skills/roam/SKILL.md``, ``competitor_site_data.py``,
    ``docs/ci-integration.md``, and the prose count phrases in
    README/CLAUDE/AGENTS/CONTRIBUTING that fall OUTSIDE the auto-count
    marker blocks. ``dev/build_readme_counts.py`` handles the
    **marker-protected Markdown blocks** (README, CLAUDE, AGENTS,
    llms-install) and the **two mcp-server-card.json files** (byte-
    identical, required by ``test_bundled_card_matches_public_card``).
    To keep the two scripts strictly non-overlapping, the README /
    CLAUDE / AGENTS entries here are flagged ``marker_aware=True`` — they
    substitute on a marker-MASKED copy so they can never rewrite a byte
    the cousin script owns. The mcp-server-card entries below are
    intentionally no-op (``repl=None``) — those cards are owned by
    ``build_readme_counts.py``; the entries are retained here only so
    reviewers can see the file is explicitly covered elsewhere.

CI runs both scripts back-to-back in the ``doc-hygiene`` job
(.github/workflows/roam-ci.yml). Either failing is a hard gate.

Usage:
    python scripts/sync_surface_counts.py            # dry-run (report only)
    python scripts/sync_surface_counts.py --write    # rewrite files in place

CI usage:
    python scripts/sync_surface_counts.py            # exit 1 if drift detected
    python scripts/sync_surface_counts.py --write    # rewrite + re-commit
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _live_counts() -> dict:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from roam.surface_counts import collect_surface_counts, command_module_counts

    surface = collect_surface_counts()
    return {
        "commands": int(surface["cli"]["command_names"]),
        "canonical": int(surface["cli"]["canonical_commands"]),
        "alias_names": int(surface["cli"]["alias_names"]),
        "specialised": int(surface["cli"]["command_names"]) - 5,  # 5-verb model
        "mcp_tools": int(surface["mcp"]["registered_tools"]),
        # Core-preset tool count from the live AST parser; never hardcode
        # this literal — it drifts the moment _CORE_TOOLS in mcp_server.py
        # changes (W933-class stale-literal hazard). See preset_counts in
        # roam.surface_counts.mcp_surface_counts.
        "mcp_core_tools": int(surface["mcp"]["preset_counts"]["core"]),
        "mcp_preset_counts": {str(name): int(count) for name, count in surface["mcp"]["preset_counts"].items()},
        # AGENTS.md states the ``src/roam/commands/`` census in two places —
        # a directory-tree comment and the plugin-scope note. Both were
        # hand-typed and had drifted to 274 modules / 272 backing / "281
        # commands" while the file's own auto-count headline said 285. Read
        # from the same AST/filesystem census so the three numbers in that
        # one sentence cannot disagree with each other or with the headline.
        **{f"module_{key}": value for key, value in command_module_counts().items()},
    }


def _live_languages() -> int:
    """Count of supported languages from the registry.

    Hard-fails on import error: this script is the source of truth for
    the language count quoted in README/llms-install/landing-page. A
    silent ``return 0`` would write ``0 languages`` into every doc
    surface — exactly the W933-class stale-literal hazard the sibling
    ``_live_counts`` deliberately avoids by letting errors propagate
    (see lines 58-64 above). Lineage rule (CLAUDE.md "Make fallback
    chains loud"): a sync tool with no producer must crash loudly so
    CI catches it, not silently mis-publish.
    """
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from roam.languages.registry import get_supported_languages

    return len(get_supported_languages())


# ---------------------------------------------------------------------------
# W1501 — release-version pins
# ---------------------------------------------------------------------------
#
# CONTRIBUTING has claimed since v11 that ``pyproject.toml -> version`` is the
# single source of truth and that "everything else syncs from it via
# scripts/sync_surface_counts.py". That was false for the VERSION: this script
# only ever synced surface COUNTS. Every release-pin literal — the PyPI pin in
# the shipped CI templates, the ``Cranot/roam-code@vX.Y.Z`` action refs, the
# composite action's own ``version`` input default, the MCP registry package
# pin in ``server.json`` — had to be remembered by hand, and a release that
# bumped only ``pyproject.toml`` would ship an action whose DEFAULT installs
# the PREVIOUS version. The claim survived because nothing ever failed on it.
#
# FOUR classes of occurrence exist, and the first two have OPPOSITE truth
# conditions. Conflating them is what made public ``main`` ship install
# instructions for a version that did not exist:
#
#   identity    — a literal that DESCRIBES this artifact (``CITATION.cff``,
#                 ``codemeta.json``, the plugin manifest version, the
#                 generated ``docs/COMMANDS.md`` header). Must equal
#                 ``pyproject.toml -> version``. Correct the moment the bump
#                 lands, because the tree at that commit really is that
#                 version.
#   install     — a literal that INSTRUCTS a reader or a machine to FETCH
#                 something (``roam-code==X``, ``roam-code[mcp]==X``,
#                 ``Cranot/roam-code@vX``, the composite action's ``version``
#                 input and its default, the roam-guard templates'
#                 ``actual == 'X'`` post-install assertion, ``server.json``'s
#                 ``packages[].version``). Must equal the last PUBLISHED
#                 release — never the declared one. A version that has not
#                 been published cannot be installed, so syncing this class
#                 at BUMP time guarantees every install instruction on main
#                 is a lie for the whole bump-to-release window.
#   historical  — records what was measured / built / shipped at a past
#                 version. Rewriting one falsifies a record, which is strictly
#                 worse than a stale string. See ``_VERSION_PIN_EXEMPT``.
#   lagging     — cannot legally equal EITHER source yet. Also
#                 ``_VERSION_PIN_EXEMPT``.
#
# ``install`` pins therefore move when the RELEASE moves, not when the bump
# lands: ``_published_version()`` reads the highest ``v*`` tag in this
# repository and hard-fails rather than guessing. Whether the version those
# pins name can actually be fetched is a separate question this script does
# not answer — ``scripts/check_install_targets.py`` is the gate for that, and
# it fails closed when it cannot reach the tag list.
#
# The patterns are SHAPE-anchored, not value-anchored: they match
# ``roam-code==<v>`` / ``Cranot/roam-code@v<v>`` and friends rather than the
# current literal. That is what lets a new file be covered the day it lands
# instead of the day someone remembers to register it — and it is why prose
# that merely names a version ("measured against the shipped 13.10.0 binary")
# is never touched: it carries no pin shape.

# Named group so ONE pattern list serves both the rewriter here and the
# scanner in ``scripts/check_install_targets.py``. Two lists would be two
# things to keep in agreement, and the gate that checks install targets exist
# must read exactly the sites this script rewrites — not a copy of them.
# No single pattern below may use this twice (duplicate group name).
# A declared pre-release (PEP 440 ``14.3.0rc1``, ``1.0a2``, ``2.0.0.dev1``) is one
# version: read only up to ``X.Y.Z``, it looked like drift after a correct write.
# Every reader of a written version uses this one shape, so a pre-release cannot
# pass one check and fail another.
VERSION_PATTERN = r"\d+\.\d+(?:\.\d+)?(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?"
_PIN_VERSION = rf"(?P<ver>{VERSION_PATTERN})"
# Everything an action ref carries after its version (``@v14.1.0-r1`` -> ``-r1``).
# Only the action pattern has this group, and the scanner reads its presence to
# know that a site names a GitHub ref rather than only a version.
#
# The WHOLE token is consumed, not just a well-formed ``-rN``. A ref resolves by
# exact name, so ``@v14.1.0-r1junk`` has to be seen as the tag ``v14.1.0-r1junk``
# (which does not exist) and never as ``v14.1.0-r1`` followed by text the scanner
# ignores: matching a prefix let a malformed ref pass both the rewriter and the
# existence gate. A dot belongs to the token only when more of it follows, so
# the full stop that ends a sentence is left alone.
_PIN_REF_SUFFIX = r"(?P<rev>[\w+-]*(?:\.[\w+-]+)*)"

# path (repo-relative, posix) -> why this file's pin shape must NOT be synced.
# A stale key is itself drift: ``tests/test_w1501_release_version_pins.py``
# fails if any path here has stopped existing.
_VERSION_PIN_EXEMPT: dict[str, str] = {
    # NOTE: ``.github/workflows/roam.yml`` used to be exempt here, on the
    # grounds that this repo consumes its OWN published action and so "cannot
    # be the version being cut". That was the correct OBSERVATION filed as the
    # wrong FIX: the same is true of every install pin in the tree, and
    # exempting the one file that got it right left the ~50 that got it wrong
    # force-synced forward. It is no longer exempt — under the ``install``
    # class it is now correct by construction, and it is the shape the rest of
    # the tree follows rather than the exception to it.
    #
    # Historical: a dated sample deliverable generated from a real run at
    # 12.25. Re-stamping it would claim the sample was produced by a version
    # that never saw it.
    "templates/audit-report/sample-redacted.md": (
        "dated sample audit (2026-05-05) recording a real run at roam-code "
        "12.25 — a recorded measurement, not a live install instruction"
    ),
    # Fixture: this module's negative control is a set of DELIBERATELY stale
    # pins. Syncing them would silently convert the proof that the gate fails
    # into a tautology that can only pass — the precise failure mode the whole
    # module exists to rule out. Any future module that builds synthetic pin
    # fixtures belongs here for the same reason.
    "tests/test_w1501_release_version_pins.py": (
        "negative-control fixtures are intentionally stale pins; syncing them "
        "would disarm the proof that this gate can fail"
    ),
    "tests/test_w1502_install_targets_exist.py": (
        "negative-control fixtures pin a DELIBERATELY unreleased version; "
        "syncing them to the published release would make the install-target "
        "gate's failure case unreachable, i.e. green by construction"
    ),
    # Historical: release notes quote the pins and tags of their own day,
    # including ones that were wrong. The 14.2.2 pin bump rewrote the 14.2.1
    # entry's quote of the missing 14.1.0 "-r1" action tag into the new tag,
    # so the entry claimed that the just-published tag does not exist.
    "CHANGELOG.md": ("release notes record the versions and tags of their own release; rewriting them changes history"),
    "templates/distribution/landing-page/changelog.html": (
        "rendered from CHANGELOG.md by build_changelog_html.py; the same "
        "history, so it keeps the versions CHANGELOG.md keeps"
    ),
}


def _pyproject_version() -> str:
    """The one true version. Hard-fails rather than guessing."""
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if m is None:
        raise SystemExit("pyproject.toml has no [project] version — cannot sync release pins")
    return m.group(1)


# A final release is ``vX.Y[.Z]``. ``-rN`` marks the SAME release published
# again under a new ref, which is what remains when a tag had to be replaced:
# the version is unchanged (PyPI still serves ``X.Y.Z``) and the ref an action
# pin resolves against is ``vX.Y.Z-rN``. Reading only the plain form made this
# module see no release newer than the last plain tag and demand every install
# pin move backwards to it. ``-rc1`` is NOT this shape and stays a pre-release.
# N counts from 1 in plain digits: ``-r0`` and ``-r01`` are not re-publications.
_RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)(?:\.(\d+))?(?:-r([1-9][0-9]*))?$")


def release_key(tag: str) -> tuple[int, int, int, int]:
    """Sort key ``(major, minor, patch, republication)`` of a release tag.

    The version dominates; among tags of one version the highest
    re-publication is the current ref, and a plain tag counts as zero.
    """
    m = _RELEASE_TAG.fullmatch(tag)
    if m is None:
        raise ValueError(f"not a final-release tag: {tag!r}")
    major, minor, patch, republication = (int(part or 0) for part in m.groups())
    return major, minor, patch, republication


def release_version(tag: str) -> str:
    """The version a release tag publishes: ``v14.1.0-r1`` -> ``14.1.0``."""
    if _RELEASE_TAG.fullmatch(tag) is None:
        raise ValueError(f"not a final-release tag: {tag!r}")
    return tag[1:].partition("-r")[0]


def release_tags() -> list[str]:
    """Every final-release ``vX.Y[.Z]`` or ``vX.Y[.Z]-rN`` tag in this repository.

    Hard-fails when git cannot answer. An unreachable tag list rendered as
    "no tags, assume pyproject" is precisely the defect this whole module
    exists to close: it would turn the install class silently back into the
    declared version, i.e. back into shipping a pin for a release that does
    not exist. UNKNOWN refuses; it never defaults.
    """
    import subprocess

    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "tag", "--list", "v*"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            "release-pin sweep needs `git tag --list` to learn which release is "
            "PUBLISHED; the install-pin class cannot be resolved without it. "
            f"git exited {proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    out = proc.stdout.decode("utf-8", "surrogateescape")
    return [t for t in (line.strip() for line in out.splitlines()) if _RELEASE_TAG.fullmatch(t)]


WITHHELD_RELEASE_TAGS: dict[str, str] = {
    "v14.2.0": (
        "tagged and pushed on 2026-11-20, but its PyPI deployment was rejected on "
        "2026-11-22 because `roam attest` cleared a detected breaking change; "
        "PyPI never served 14.2.0, and 14.2.2 replaces it"
    ),
    "v14.2.1": (
        "tagged and pushed on 2026-11-23 before the commit's CI run on main had finished; "
        "that run then read the tag as published and failed the install-pin tests, so the "
        "publish workflow refused it. PyPI never served 14.2.1, and 14.2.2 replaces it"
    ),
}
"""Release tags whose publication was stopped, each with its reason.

The tag exists on the remote, so the GitHub half of an install instruction
would resolve, but the package was never uploaded: ``roam-code==X`` cannot be
installed. ``_published_version()`` skips these, so the install class never
moves to a version no consumer can fetch. An entry names one exact tag; a
later re-publication (``-rN``) or release is not affected."""


_PUBLISHED_SOURCE = ""
"""How ``_published_version()`` answered. Read by the report so a degraded
answer is disclosed rather than passed off as a verified one."""


class PublishedRelease(str):
    """The published version, carrying the tag it is published under.

    A release is fetched from two places that name it differently: PyPI by
    its version (this string), GitHub by ``ref`` (``v14.1.0-r1``). The two are
    the same text plus a ``v`` only while the release was never re-published,
    so the ref travels with the version instead of being rebuilt from it at
    each call site — a rebuilt ref is right until the first re-publication
    and then names a tag that does not exist.
    """

    ref: str

    def __new__(cls, version: str, *, ref: str | None = None) -> PublishedRelease:
        self = super().__new__(cls, version)
        self.ref = f"v{version}" if ref is None else ref
        return self


def published_ref(published: str) -> str:
    """The tag ``published`` is fetched by; the plain tag for a bare version."""
    return published.ref if isinstance(published, PublishedRelease) else f"v{published}"


def _remote_release_tags() -> list[str] | None:
    """Final-release tags the REMOTE has, or ``None`` when it cannot answer.

    A tag that exists only in this working copy is published to nobody. That
    distinction has exactly one moment where it matters and it is the release:
    ``git tag v14.0.0`` used to make this module believe 14.0.0 was published,
    which made it demand every install pin move to a version no consumer could
    fetch -- and refuse the very ``git push origin v14.0.0`` that would have
    made the tag real. The sweep blocked the release it exists to protect.

    Network here is not a new dependency. This runs on the PRE-PUSH path, and a
    push already requires the remote; the same hook already hands
    ``--remote-url`` to two other scanners. ``ls-remote`` is measured at ~620ms
    against 169 refs. It is bounded by a timeout so it can never hang a push,
    and it returns None rather than raising so an offline caller degrades
    loudly instead of failing outright.
    """
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-remote", "--tags", "origin"],
            capture_output=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("utf-8", "surrogateescape")
    tags: list[str] = []
    for line in out.splitlines():
        _, _, ref = line.partition("refs/tags/")
        # Annotated tags are listed twice, the second with a ``^{}`` peel
        # suffix. Both name the same tag; keep one.
        ref = ref.strip().removesuffix("^{}")
        if ref and _RELEASE_TAG.fullmatch(ref):
            tags.append(ref)
    return tags


def _published_version() -> PublishedRelease:
    """The last PUBLISHED release — the highest final-release ``v*`` tag.

    This is the source of truth for the ``install`` pin class. The tag is used
    rather than PyPI deliberately: it is offline, deterministic, and it is the
    exact ref a ``Cranot/roam-code@vX`` pin resolves against. The residual is
    stated rather than implied — a tag can exist while the publish workflow
    failed, so the tag proves the GitHub half of an install instruction and
    only implies the PyPI half. ``scripts/check_install_targets.py --pypi``
    closes the other half when a network is available, and reports UNKNOWN
    (not OK) when it is not.
    """
    global _PUBLISHED_SOURCE

    tags = release_tags()
    if not tags:
        raise SystemExit(
            "no final-release `v*` tag exists in this repository, so the last "
            "PUBLISHED release is UNKNOWN and install pins cannot be resolved. "
            "Refusing rather than falling back to the declared version — that "
            "fallback is the defect this class split removes. If this is a "
            "shallow clone, fetch tags (`git fetch --tags`, or checkout with "
            "fetch-depth: 0)."
        )

    # A tag only this working copy has is published to nobody. Prefer the
    # remote's answer; fall back to the local list ONLY when the remote cannot
    # be reached, and say so, because an unverified answer reported as a
    # verified one is the class this module exists to refuse.
    remote = _remote_release_tags()
    if remote is None:
        _PUBLISHED_SOURCE = "local tags — remote unreachable, so PUBLISHED is UNVERIFIED"
    elif remote:
        _PUBLISHED_SOURCE = "remote tags"
        tags = remote
    else:
        raise SystemExit(
            "the remote has no final-release `v*` tag, so nothing is PUBLISHED "
            "and install pins cannot be resolved. A tag that exists only in "
            "this working copy is published to nobody. Refusing rather than "
            "treating a local tag as a release — that substitution is what "
            "makes this sweep demand pins for a version no consumer can fetch."
        )

    withheld = sorted(t for t in tags if t in WITHHELD_RELEASE_TAGS)
    if withheld:
        tags = [t for t in tags if t not in WITHHELD_RELEASE_TAGS]
        _PUBLISHED_SOURCE += f" (withheld {', '.join(withheld)}: never uploaded to PyPI)"
        if not tags:
            raise SystemExit(
                f"every release tag found is withheld ({', '.join(withheld)}), so nothing "
                "is PUBLISHED and install pins cannot be resolved. See "
                "WITHHELD_RELEASE_TAGS in scripts/sync_surface_counts.py."
            )

    ref = max(tags, key=release_key)
    return PublishedRelease(release_version(ref), ref=ref)


def _install_sweep_patterns(published: str, ref: str) -> list[tuple[re.Pattern, str]]:
    """INSTALL-class pin shapes swept across EVERY tracked text file.

    Every one of these tells a reader or a machine to FETCH something, so all
    of them take the last RELEASE and never the declared version. A release
    has two names: ``published`` is the version PyPI serves and
    ``ref`` is the tag GitHub resolves.
    """
    version = published
    return [
        # `pip install "roam-code==X"`, `roam-code[mcp]==X`.
        (re.compile(rf"(roam-code(?:\[[a-z0-9,._-]+\])?==){_PIN_VERSION}"), rf"\g<1>{version}"),
        # `uses: Cranot/roam-code@vX` — the published composite action. It
        # resolves against a TAG, so it takes the ref, and the pattern consumes
        # the whole existing token so a ref is replaced, never extended.
        (re.compile(rf"(Cranot/roam-code@)v{_PIN_VERSION}{_PIN_REF_SUFFIX}"), rf"\g<1>{ref}"),
        # The action's `version:` INPUT, anchored to a roam-code `uses:` line
        # within the same `with:` block. Anchoring is load-bearing: a bare
        # `^\s*version:` would also rewrite setup-uv's pinned `0.11.29` and
        # CircleCI's `version: 2.1`, neither of which is a roam version.
        (
            re.compile(rf"(Cranot/roam-code@[^\s\n]+\n(?:[^\n]*\n){{0,8}}?[ \t]*version:[ \t]*['\"]){_PIN_VERSION}"),
            rf"\g<1>{version}",
        ),
        # The post-install equality check the shipped roam-guard templates run
        # (`raise SystemExit(0 if actual == 'X' else 1)`). It must agree with
        # the pin above it or the template fails closed on every run.
        (re.compile(rf"(actual == ['\"]){_PIN_VERSION}"), rf"\g<1>{version}"),
    ]


def _install_structural_patterns(published: str) -> dict[str, list[tuple[re.Pattern, str]]]:
    """INSTALL-class sites with no reusable shape — anchored per file.

    Kept as its own registry rather than as a comment inside one merged dict,
    so the classification is DATA. ``scripts/check_install_targets.py`` reads
    exactly this registry plus ``_install_sweep_patterns`` to decide what
    counts as an install instruction. If the class lived only in a comment,
    the gate and the rewriter could disagree about which sites are install
    sites and nothing would say so.
    """
    return {
        # THE release-breaking one: the composite action's default install
        # target. Before the class split this was synced forward at bump time,
        # which shipped `pip install "roam-code==<unpublished>"` to every
        # consumer pinning `@main` — a hard install failure. It now names the
        # last published release, which is the only version the unguarded
        # `pip install` at the bottom of action.yml can resolve.
        "action.yml": [
            (
                re.compile(rf"(^  version:\n(?:^ {{4}}[^\n]*\n){{0,6}}?^    default: '){_PIN_VERSION}", re.M),
                rf"\g<1>{published}",
            ),
        ],
        # The MCP registry's PyPI package pin — the field that decides what a
        # registry client actually downloads. Its sibling, ``server.json``'s
        # top-level ``version``, is IDENTITY and lives in the other registry:
        # one file, both classes, which is why the split is per-pattern rather
        # than per-file.
        "server.json": [
            (
                re.compile(rf'("identifier": "roam-code",\s*\n\s*"version": "){_PIN_VERSION}'),
                rf"\g<1>{published}",
            ),
        ],
        # The documented default for the action input above; they must agree,
        # so it takes the same source. A reader who copies this table row into
        # their own `with:` block is issuing a fetch.
        "docs/ci-integration.md": [
            (re.compile(rf"(\| `version` \| `){_PIN_VERSION}"), rf"\g<1>{published}"),
        ],
    }


def _identity_structural_patterns(version: str) -> dict[str, list[tuple[re.Pattern, str]]]:
    """IDENTITY-class sites with no reusable shape — anchored per file.

    These surfaces state what this artifact IS, to a machine (registry and
    package metadata) or to a reader (generated doc headers). Each pattern is
    anchored on surrounding structure so it can only ever match the one
    intended field.
    """
    return {
        # Claude Code plugin marketplace manifest. ``version`` here is not
        # cosmetic: the docs make it the update trigger — "Setting this pins
        # the plugin to that version string, so users only receive updates
        # when you bump it." A stale literal therefore means every installed
        # plugin keeps serving the OLD manifest (including its mcpServers
        # block) no matter how many releases ship. It sat at 13.6.1 across
        # four releases because nothing swept it: the value carries no pin
        # shape, and the file is not in the count registry either. Same
        # anchored-JSON-key treatment as server.json below.
        ".claude-plugin/plugin.json": [
            (re.compile(rf'(^    "version": "){_PIN_VERSION}', re.M), rf"\g<1>{version}"),
        ],
        # IDENTITY. Citation metadata. Both state the version a citer would reference, so
        # a stale literal here mis-attributes published work to a release that
        # never contained the cited behaviour. Registered the day the files
        # landed rather than the day someone notices — the exact gap that let
        # plugin.json sit four releases behind.
        #
        # ``^version:`` cannot collide with CITATION.cff's ``cff-version:``
        # (that line does not start with ``version``), and the codemeta key is
        # anchored to its four-space indent like the two JSON manifests above.
        "CITATION.cff": [
            (re.compile(rf"(^version: ){_PIN_VERSION}", re.M), rf"\g<1>{version}"),
        ],
        "codemeta.json": [
            (re.compile(rf'(^    "version": "){_PIN_VERSION}', re.M), rf"\g<1>{version}"),
        ],
        # MCP registry, IDENTITY half only: what this server calls itself.
        # Its ``packages[].version`` sibling is INSTALL and lives in the other
        # registry. Syncing both forward at bump time told every registry
        # consumer to fetch a wheel that does not exist.
        "server.json": [
            (re.compile(rf'(^    "version": "){_PIN_VERSION}', re.M), rf"\g<1>{version}"),
        ],
        # Generated index header. `tests/test_commands_doc_synced.py`
        # deliberately canonicalizes this token away (the generator reads
        # INSTALLED metadata, which differs per dev environment), so nothing
        # pinned it to the repo's own version. Syncing it from pyproject here
        # makes it deterministic instead of environment-dependent.
        "docs/COMMANDS.md": [
            (re.compile(rf"(· roam v){_PIN_VERSION}"), rf"\g<1>{version}"),
        ],
        # Landing-page prose that states the CURRENT surface's version. The
        # existing sweep in tests/test_doc_consistency.py only recognises
        # `softwareVersion` and `current: vX`, so these two phrasings were
        # unguarded.
        "templates/distribution/landing-page/docs/agent-contract.html": [
            (re.compile(rf"(\(v){_PIN_VERSION}(?=\))"), rf"\g<1>{version}"),
        ],
        "templates/distribution/landing-page/docs/integration-tutorials.html": [
            (re.compile(rf"(Surface scale on v){_PIN_VERSION}"), rf"\g<1>{version}"),
        ],
        # The three landing-page fields that tests/test_doc_consistency.py
        # already FAILS on when they lag — they were gated but never
        # autofixed, so every release re-did them by hand. Same patterns the
        # scrapers in that module use, so gate and fixer cannot disagree.
        "templates/distribution/landing-page/index.html": [
            (re.compile(rf'("softwareVersion"\s*:\s*"v?){_PIN_VERSION}'), rf"\g<1>{version}"),
        ],
        "templates/distribution/landing-page/status.html": [
            (re.compile(rf"(current:\s*v){_PIN_VERSION}"), rf"\g<1>{version}"),
        ],
        "templates/distribution/landing-page/docs/canonical-demo.html": [
            (
                re.compile(rf'("name"\s*:\s*"roam"\s*,\s*"version"\s*:\s*"){_PIN_VERSION}'),
                rf"\g<1>{version}",
            ),
        ],
    }


def _tracked_files() -> list[str]:
    """Repo-relative posix paths of every tracked file.

    Hard-fails when git is unavailable. A silent fallback here would turn the
    coverage half of this gate into a no-op that still prints "in sync" — the
    same shape of unfalsifiable guarantee this whole function exists to close.
    """
    import subprocess

    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            "release-pin sweep needs `git ls-files` to enumerate tracked files; "
            f"git exited {proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return [p for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def _structural_pin_patterns(version: str, published: str) -> dict[str, list[tuple[re.Pattern, str]]]:
    """The two structural registries merged, per file.

    ``server.json`` carries one pattern from each, so the merge is by
    concatenation rather than by ``dict`` update — a plain update would drop
    one of them and the loss would be silent.
    """
    merged: dict[str, list[tuple[re.Pattern, str]]] = {}
    for registry in (_install_structural_patterns(published), _identity_structural_patterns(version)):
        for rel, patterns in registry.items():
            merged.setdefault(rel, []).extend(patterns)
    return merged


def shipped_install_surfaces() -> list[str]:
    """Tracked files this repository SHIPS for someone else to EXECUTE.

    Not every file that mentions an install is one of these. ``README.md``
    deliberately teaches ``pip install "roam-code[mcp]"`` — unpinned, latest,
    correct for a human trying the tool. A CI template is the opposite: it is
    handed to a consumer to run unattended, and an unpinned install there is a
    build whose behaviour changes without anyone editing it.

    The distinction matters to ``scripts/check_install_targets.py`` because a
    file in this set that carries NO pin is invisible to a pin scanner — there
    is no site to check, so the gate reports OK about a file it never
    evaluated. Enumerating the set is what makes "zero pins found here" a
    detectable state rather than an absent one.

    Path-scoped on purpose, and by directory rather than by name, so a new
    template is covered the day it lands rather than the day someone
    remembers to register it.
    """
    out: list[str] = []
    for rel in _tracked_files():
        if rel in _VERSION_PIN_EXEMPT:
            continue
        if rel.startswith("src/roam/templates/ci/") and not rel.endswith((".py", ".pyc")):
            out.append(rel)
        elif rel.startswith("templates/examples/roam-guard-pr.") and not rel.endswith(".README.md"):
            out.append(rel)
    return sorted(out)


def install_pin_scan() -> tuple[list[tuple[str, int, str]], dict[str, int]]:
    """``(sites, stats)`` with each site as ``(path, line, version)``.

    The version-only view of :func:`install_target_scan`, for callers that do
    not need to know which sites also name a GitHub ref.
    """
    sites, stats = install_target_scan()
    return [(rel, line, version) for rel, line, version, _ in sites], stats


def install_target_scan() -> tuple[list[tuple[str, int, str, str | None]], dict[str, int]]:
    """``(sites, stats)`` — the INSTALL-class pins AND what the sweep skipped.

    Each site is ``(path, line, version, ref)``. ``ref`` is the tag an action
    pin names (``v14.1.0-r1``) and ``None`` for every other shape: a package
    pin is resolved by PyPI from the version alone, an action pin by GitHub
    from the exact tag, and a re-published release is where those two diverge.

    ``sites`` is the answer; ``stats`` is the denominator. A gate that reports
    "44 pins, all fine" without saying how many files it declined to read is
    publishing a numerator alone, and every one of the skips below was a
    silent ``continue`` whose count nothing carried. ``unreadable`` in
    particular is a not-knowing path: a tracked file that will not open may
    hold an install instruction the sweep never saw, so the caller must be
    able to refuse on it rather than infer zero.

    A file whose bytes are not valid UTF-8 is decoded WITH REPLACEMENT rather
    than skipped. Skipping it hid any ASCII pin it carried; replacement keeps
    every ASCII byte — which is all a pin is made of — while the undecodable
    bytes become U+FFFD and match nothing.
    """
    # The patterns are independent of the version passed in; only the
    # replacement strings use it. The sentinel makes that explicit rather than
    # implying the argument is meaningful here.
    sentinel = "0.0.0"
    sweep = [pat for pat, _ in _install_sweep_patterns(sentinel, f"v{sentinel}")]
    structural = {rel: [pat for pat, _ in pats] for rel, pats in _install_structural_patterns(sentinel).items()}

    stats = {"tracked": 0, "exempt": 0, "no_pin_token": 0, "non_utf8": 0, "unreadable": 0, "scanned": 0}
    sites: list[tuple[str, int, str, str | None]] = []
    for rel in _tracked_files():
        stats["tracked"] += 1
        if rel in _VERSION_PIN_EXEMPT:
            stats["exempt"] += 1
            continue
        try:
            data = (REPO_ROOT / rel).read_bytes()
        except OSError:
            stats["unreadable"] += 1
            continue
        if b"roam" not in data:
            stats["no_pin_token"] += 1
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            stats["non_utf8"] += 1
            text = data.decode("utf-8", "replace")
        stats["scanned"] += 1
        for pat in sweep + structural.get(rel, []):
            names_ref = "rev" in pat.groupindex
            for m in pat.finditer(text):
                ref = f"v{m.group('ver')}{m.group('rev') or ''}" if names_ref else None
                sites.append((rel, text.count("\n", 0, m.end()) + 1, m.group("ver"), ref))
    return sites, stats


def install_pin_sites() -> list[tuple[str, int, str]]:
    """Every INSTALL-class pin in the tree, as ``(path, line, version)``.

    The one place that answers "what does this repository tell people to
    fetch?". It reads the same two registries the rewriter writes through, at
    a sentinel version, so the gate in ``scripts/check_install_targets.py``
    cannot drift out of agreement with what ``--write`` actually rewrites.

    Deliberately says nothing about whether those versions EXIST — that is the
    caller's question, and it is the one this repository had no gate for. Use
    :func:`install_pin_scan` when the skips matter too.
    """
    return install_pin_scan()[0]


def _trim_pin_context(match_text: str, limit: int = 64) -> str:
    """Collapse a (possibly multi-line) match to its version-bearing tail.

    The anchored patterns can span a `uses:` line plus a `with:` block; echoing
    the whole match buries the one thing the reader needs — which version is
    wrong. Keep the tail, which always ends at the version literal.
    """
    flat = " ".join(match_text.split())
    return flat if len(flat) <= limit else "..." + flat[-limit:]


def release_pin_drift(version: str, published: str, *, write: bool = False) -> list[str]:
    """Every release-version pin that disagrees with its class's source.

    ``version`` is the DECLARED version (``pyproject.toml``) and governs the
    ``identity`` class; ``published`` is the last RELEASED version and governs
    the ``install`` class. Both are required positionally on purpose: a
    defaulted ``published`` would silently restore the single-source
    behaviour that made main ship unresolvable install instructions, and it
    would do so at exactly the call site that forgot to pass it.

    Action pins take the TAG the release is published under, which
    ``published`` carries when it came from ``_published_version()`` (a
    :class:`PublishedRelease`); a bare version string means the plain
    ``v<published>`` tag.

    Returns one ``"<path>: '<before>' -> '<after>'"`` line per drifted site.
    With ``write=True`` the files are rewritten in place and the same list is
    returned (so the caller can report what it fixed).
    """
    sweep = _install_sweep_patterns(published, published_ref(published))
    structural = _structural_pin_patterns(version, published)
    drift: list[str] = []

    for rel in _tracked_files():
        if rel in _VERSION_PIN_EXEMPT:
            continue
        path = REPO_ROOT / rel
        try:
            data = path.read_bytes()
        except OSError:
            continue
        # Every pin shape contains "roam"; the structural sites all live in
        # files that do too. Cheap pre-filter so the sweep stays sub-second
        # over a few thousand tracked files.
        if b"roam" not in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            # The REWRITER must skip: it writes the file back, and writing a
            # replacement-decoded copy would destroy the undecodable bytes.
            # The SCANNER (``install_pin_scan``) deliberately does not skip,
            # so a pin hiding in such a file is still SEEN even though it is
            # not auto-fixable. That asymmetry is on purpose — detect, then
            # tell a human — and it is why the scanner counts ``non_utf8``.
            continue

        original = text
        for pat, repl in sweep + structural.get(rel, []):
            out: list[str] = []
            last = 0
            for m in pat.finditer(text):
                replaced = m.expand(repl)
                if replaced != m.group(0):
                    line_no = text.count("\n", 0, m.end()) + 1
                    drift.append(f"{rel}:{line_no}: {_trim_pin_context(m.group(0))} -> {_trim_pin_context(replaced)}")
                out.append(text[last : m.start()])
                out.append(replaced)
                last = m.end()
            out.append(text[last:])
            text = "".join(out)

        if write and text != original:
            path.write_text(text, encoding="utf-8", newline="")

    return drift


# Each entry is one of:
#   (path, [(pattern, replacement)...])              -- legacy whole-file path
#   (path, [(pattern, replacement)...], marker_aware) -- marker-masked path
# ``marker_aware=True`` runs substitution on a copy with the auto-count
# marker blocks masked out, so this script never rewrites bytes owned by
# the cousin ``dev/build_readme_counts.py``. Surfaces with no marker blocks
# use the 2-tuple legacy form. ``main()`` tolerates both.
REPLACEMENTS: list[tuple] = []


def _mcp_preset_description(preset_counts: dict[str, int]) -> str:
    """Render the server.json preset help from the complete runtime map."""
    parts = []
    for name, count in preset_counts.items():
        if name == "core":
            parts.append(f"core (default, {count} — lean prompt surface)")
        else:
            parts.append(f"{name} ({count})")
    return "Tool preset: " + ", ".join(parts)


def build_replacements(counts: dict, languages: int) -> None:
    """Build the (file, [(pattern, replacement)...], marker_aware) list."""
    REPLACEMENTS.clear()

    cmds = counts["commands"]
    canon = counts["canonical"]
    aliases = counts["alias_names"]
    mcp = counts["mcp_tools"]
    core = counts["mcp_core_tools"]
    preset_description = _mcp_preset_description(counts["mcp_preset_counts"])
    langs = languages

    # README.md — the auto-count MARKER blocks (headline / canonical-mention
    # / default-preset / tool-table) are owned by dev/build_readme_counts.py;
    # those entries below stay inert (repl=None). The FREE-FORM count phrases
    # OUTSIDE the markers — the MCP-section prose ("N tools, 10 resources"),
    # the directory-tree comments ("MCP server (N tools, ...)"), and the
    # "M canonical + K aliases" CLI annotation — had no guard at all and are
    # the surfaces this extension adds. marker_aware=True masks the cousin
    # script's territory so the two scripts cannot fight over bytes.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "README.md",
            [
                # --- Inert: owned by dev/build_readme_counts.py marker blocks.
                (re.compile(r"\*\d+ commands · \d+ MCP tools · \d+ languages"), None),
                (re.compile(r"\bother \d+ specialised commands\b"), None),
                (re.compile(r"\bremaining ~\d+ commands\b"), None),
                (re.compile(r"canonical surface is \*\*\d+ commands"), None),
                # --- Active: free-form prose OUTSIDE the marker blocks.
                (
                    re.compile(r"MCP inventory is \d+ \(\d+ in default core preset\)"),
                    f"MCP inventory is {mcp} ({core} in default core preset)",
                ),
                # "N tools, 10 resources, and 5 prompts are available in the full preset."
                (
                    re.compile(r"\b\d+ tools, (\d+ resources, and \d+ prompts are available)"),
                    rf"{mcp} tools, \1",
                ),
                # Directory-tree comment: "MCP server (N tools, 10 resources, 6 prompts)".
                (
                    re.compile(r"MCP server \(\d+ tools(, \d+ resources, \d+ prompts\))"),
                    rf"MCP server ({mcp} tools\1",
                ),
                # Directory-tree comment: "Click CLI (M canonical + K aliases)".
                (
                    re.compile(r"Click CLI \(\d+ canonical \+ \d+ aliases\)"),
                    f"Click CLI ({canon} canonical + {aliases} aliases)",
                ),
                # Free-form "N languages" prose: the pitch paragraph and the
                # pipeline diagram both quote the extractor-registry size.
                # Marker-aware masking skips the headline occurrence (owned by
                # the cousin script's readme-headline-counts block), so this
                # only touches the two unguarded sites. Injecting "26
                # languages" here passed the entire doc-hygiene job before.
                #
                # Both exclusions are load-bearing, and both were found by
                # running the thing rather than by reading it:
                #
                # ``(?<!Tier )`` — README says "Tier 2 languages" twice (the
                #   extractor QUALITY taxonomy, not a count). Without it the
                #   pattern matched "2 languages" there and would have written
                #   "Tier 28 languages": a count guard corrupting the prose it
                #   exists to keep honest.
                # ``(?!</sub>)`` — the hero headline's "28 languages</sub>"
                #   lives INSIDE the ``readme-headline-counts`` marker block,
                #   which build_readme_counts.py owns. Runtime masking already
                #   skips it, but ``test_count_drift_no_overlap`` enforces the
                #   stricter rule that a pattern must not even MATCH inside a
                #   co-owned block. Keeping the rest of the pattern general
                #   means a NEW unguarded "N languages" sentence is still
                #   caught — which is the whole point.
                (re.compile(r"(?<!Tier )\b\d+ languages\b(?!</sub>)"), f"{langs} languages"),
                # NOTE: the "are 90 of the N tools dead weight?" phrase in the
                # README MCP-tool table is NOT guarded here. It lives inside the
                # auto-count `readme-mcp-tool-list-table` marker block, sourced
                # verbatim from the `roam_session_metrics` docstring in
                # src/roam/mcp_server.py. Its `224` is stale vs the live 227,
                # but the fix belongs in mcp_server.py's docstring — the cousin
                # script regenerates the table from it. A pattern here could
                # only ever match inside the marker block (which marker-aware
                # masking skips), so it would be dead. Fix at the source.
            ],
            True,
        )
    )

    # CLAUDE.md — headline + authoritative blocks are marker-protected (owned
    # by build_readme_counts.py's claude-* blocks). The free-form architecture
    # prose ("N command names (M canonical + K aliases)", "57 tools in core
    # preset; up to N in full", "all N command names") had no guard.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "CLAUDE.md",
            [
                (
                    re.compile(r"\b\d+ command names \(\d+ canonical \+ \d+ aliases\)"),
                    f"{cmds} command names ({canon} canonical + {aliases} aliases)",
                ),
                (
                    re.compile(r"FastMCP server \(\d+ tools in core preset; up to \d+ in `full`\)"),
                    f"FastMCP server ({core} tools in core preset; up to {mcp} in `full`)",
                ),
                (
                    re.compile(r"\bfor all \d+ command names\b"),
                    f"for all {cmds} command names",
                ),
            ],
            True,
        )
    )

    # AGENTS.md — same shape as CLAUDE.md. Codex-headline + Codex-authoritative
    # blocks are marker-protected; the free-form prose below is not.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "AGENTS.md",
            [
                (
                    re.compile(r"\b\d+ command names \(\d+ canonical \+ \d+ aliases\)"),
                    f"{cmds} command names ({canon} canonical + {aliases} aliases)",
                ),
                (
                    re.compile(r"FastMCP server \(\d+ tools in core preset; \d+ in `full`\)"),
                    f"FastMCP server ({core} tools in core preset; {mcp} in `full`)",
                ),
                (
                    re.compile(r"\bfor all \d+ command names\b"),
                    f"for all {cmds} command names",
                ),
                # Directory-tree comment: the ``src/roam/commands/`` census.
                # Lives INSIDE a fenced code block, so it cannot carry the
                # cousin script's HTML auto-count markers — this regex is the
                # only mechanism that can make it answer to source. It stated
                # "274 command modules: 272 back the 281 default names" while
                # the file's own marker-protected headline said 285 commands;
                # nothing read either number, so nothing could notice.
                (
                    re.compile(r"# \d+ command modules: \d+ back the \d+ default names; \d+ are feature-gated"),
                    f"# {counts['module_modules']} command modules: "
                    f"{counts['module_backing_default_names']} back the {cmds} default names; "
                    f"{counts['module_feature_gated']} are feature-gated",
                ),
                # Plugin-scope note: 'do NOT count toward the "N commands"
                # headline'. The quoted figure must BE the headline figure.
                (
                    re.compile(r'toward the "\d+ commands" headline'),
                    f'toward the "{cmds} commands" headline',
                ),
            ],
            True,
        )
    )

    # CONTRIBUTING.md — no marker blocks; one count-bearing reference-table row.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "CONTRIBUTING.md",
            [
                (
                    re.compile(r"MCP server with \d+ tools \(\d+ in the default `core` preset\)"),
                    f"MCP server with {mcp} tools ({core} in the default `core` preset)",
                ),
            ],
            False,
        )
    )

    REPLACEMENTS.append(
        (
            REPO_ROOT / "llms-install.md",
            [
                # All None — see dev/build_readme_counts.py for the real writer.
                (re.compile(r"\b\d+ commands, \d+ MCP tools, \d+ languages\b"), None),
                (re.compile(r"all \d+ commands"), None),
            ],
        )
    )

    # server.json (language count + complete ROAM_MCP_PRESET description)
    REPLACEMENTS.append(
        (
            REPO_ROOT / "server.json",
            [
                (re.compile(r"\b\d+ languages\b"), f"{langs} languages"),
                (re.compile(r"Tool preset: [^\"]+"), preset_description),
            ],
        )
    )

    # cli.py top-of-file current-surface comment. The registry itself remains
    # the source of truth; this replacement keeps the human-facing summary
    # from silently lagging after command additions/removals.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "src" / "roam" / "cli.py",
            [
                (
                    re.compile(
                        r"# Total: \d+ invokable command names "
                        r"\(\d+ canonical commands \+ \d+ alias names\)\."
                    ),
                    f"# Total: {cmds} invokable command names ({canon} canonical commands + {aliases} alias names).",
                ),
            ],
        )
    )

    # mcp-server-card.json — both copies
    # The second copy used to live at ``docs/site/.well-known/`` (served
    # via GitHub Pages at cranot.github.io). After GH Pages was disabled
    # on 2026-05-08, the canonical public copy moved under the
    # Cloudflare-served landing-page tree so the card_url claim
    # (``roam-code.com/.well-known/mcp-server-card.json``) keeps working.
    for p in [
        REPO_ROOT / "src" / "roam" / "mcp-server-card.json",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / ".well-known" / "mcp-server-card.json",
    ]:
        REPLACEMENTS.append(
            (
                p,
                [
                    (re.compile(r'"total":\s*\d+,?(\s*\n\s*"watched")'), None),  # don't touch resources count
                ],
            )
        )

    # ----- Public landing page + docs site -----
    # Reviewer (2026-05-08) found 5 different command counts on
    # different surfaces because these files weren't in the script.
    # All of them must match the live counts.

    # The legal inventory sentence is outside the generated marker blocks.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "templates/legal/security-procurement-packet.md",
            [
                (
                    re.compile(r"\d+ commands / \d+ MCP tools, \d+ in the default `core`"),
                    f"{cmds} commands / {mcp} MCP tools, {core} in the default `core`",
                ),
            ],
        )
    )

    # Cardinal pattern across the landing-page HTML files: any standalone
    # ``N CLI commands``, ``N commands``, ``N MCP tools``, or
    # ``N languages``. The regex deliberately uses word boundaries so we
    # don't catch e.g. "v12.50" or unrelated numerics.
    # Marketing-tone pages where the user has chosen the soft-count
    # framing ("200+ CLI capabilities", "130+ MCP tools", "28 language
    # families") deliberately, per the strategic-reframe directive on
    # 2026-05-09. These pages skip the broad patterns below. Otherwise
    # the script would clobber the soft framing with hard counts and
    # contradict the positioning. Reference / docs / press surfaces
    # below still get hard counts.
    SOFT_COUNT_PAGES = {
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "index.html",
    }

    landing_pages = [
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "index.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "setup.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "pricing.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "compare.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "press.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "llms.txt",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "index.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "command-reference.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "getting-started.html",
        # Added 2026-05-21: docs pages that quote the same hard counts but
        # were never walked by this script — the gap the 224-vs-227 drift
        # cascade exposed. mcp-usage.html also gets the cardinal patterns
        # here (the explicit ``exposes all N`` pin below is additive).
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "mcp-usage.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "integration-tutorials.html",
        REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "canonical-demo.html",
    ]
    for p in landing_pages:
        if p in SOFT_COUNT_PAGES:
            # The homepage still quotes exact inventory in JSON-LD and the footer.
            REPLACEMENTS.append(
                (
                    p,
                    [
                        (
                            re.compile(r"MCP server \(\d+ core / \d+ full preset tools\)"),
                            f"MCP server ({core} core / {mcp} full preset tools)",
                        ),
                        (
                            re.compile(
                                r"\b\d+ commands · \d+ MCP tools \(\d+ in the default core preset\) · \d+ languages\b"
                            ),
                            f"{cmds} commands · {mcp} MCP tools ({core} in the default core preset) · {langs} languages",
                        ),
                    ],
                )
            )
            continue
        REPLACEMENTS.append(
            (
                p,
                [
                    (re.compile(r"\b\d+ CLI commands\b"), f"{cmds} CLI commands"),
                    (re.compile(r"\b\d+ commands\b"), f"{cmds} commands"),
                    (re.compile(r"\b\d+ MCP tools\b"), f"{mcp} MCP tools"),
                    (re.compile(r"\((\d+) tools\)"), f"({mcp} tools)"),
                    (re.compile(r"\bRoam's \d+ tools\b"), f"Roam's {mcp} tools"),
                    (re.compile(r"\b\d+ languages\b"), f"{langs} languages"),
                ],
            )
        )

    # Press uses emphasis around the numeral, which the plain-text cardinal
    # patterns above cannot see. Keep these tied to the same registry counts,
    # including the default preset; unrelated bold statistics are not counts
    # this writer owns. Tests exercise check -> write -> check on a shadow page.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "templates" / "distribution" / "landing-page" / "press.html",
            [
                (re.compile(r"<strong>\d+</strong>(\s+CLI commands\b)"), rf"<strong>{cmds}</strong>\g<1>"),
                (re.compile(r"<strong>\d+</strong>(\s+MCP tools\b)"), rf"<strong>{mcp}</strong>\g<1>"),
                (
                    re.compile(r"<strong>\d+</strong>(\s+programming languages\b)"),
                    rf"<strong>{langs}</strong>\g<1>",
                ),
                (re.compile(r"\(\d+ in the default core preset\)"), f"({core} in the default core preset)"),
            ],
        )
    )

    # Explicit MCP preset counts on the command-reference / MCP usage pages.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "command-reference.html",
            [
                (re.compile(r"all (\d+) MCP tools"), f"all {mcp} MCP tools"),
                (re.compile(r"All (\d+) commands"), f"All {cmds} commands"),
                (
                    re.compile(
                        r"default: \d+ (?:core tools(?: plus the <code>roam_expand_toolset</code> meta-tool)?|tools including the <code>roam_expand_toolset</code> meta-tool); \d+ in <code>full</code>"
                    ),
                    f"default: {core} tools including the <code>roam_expand_toolset</code> meta-tool; {mcp} in <code>full</code>",
                ),
            ],
        )
    )
    REPLACEMENTS.append(
        (
            REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "mcp-usage.html",
            [
                (re.compile(r"exposes all\s+\d+(?: tools)?\."), f"exposes all\n        {mcp} tools."),
            ],
        )
    )

    # agent-contract.html — the "Surface scale" count table has one labeled
    # row per count, so each substitution is anchored on the row label
    # (``<td>LABEL</td><td>N</td>``). Anchoring on the label keeps the
    # 1-row ("Canonical envelope" -> 1) untouched.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "templates" / "distribution" / "landing-page" / "docs" / "agent-contract.html",
            [
                (
                    re.compile(r"(<td>CLI commands</td><td>)\d+(</td>)"),
                    rf"\g<1>{cmds}\g<2>",
                ),
                (
                    re.compile(r"(<td>MCP tools registered</td><td>)\d+(</td>)"),
                    rf"\g<1>{mcp}\g<2>",
                ),
                (
                    re.compile(r"(<td>MCP tools in <code>core</code> preset</td><td>)\d+(</td>)"),
                    rf"\g<1>{core}\g<2>",
                ),
                (
                    re.compile(r"(<td>Languages</td><td>)\d+(</td>)"),
                    rf"\g<1>{langs}\g<2>",
                ),
                # "234 canonical + 7 aliases." note cell + "all 227 tools" prose.
                (
                    re.compile(r"\b\d+ canonical \+ \d+ aliases\b"),
                    f"{canon} canonical + {aliases} aliases",
                ),
                (
                    re.compile(r"\ball \d+ tools\b"),
                    f"all {mcp} tools",
                ),
            ],
        )
    )

    # ``docs/site/data/landscape.json`` was deleted on 2026-05-08 when
    # GitHub Pages was disabled. The competitor data still lives in
    # ``src/roam/competitor_site_data.py`` (Python module) and the
    # gitignored ``internal/competitor_tracker.md`` (source of truth).

    # src/roam/competitor_site_data.py — peer-entry self-reference.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "src" / "roam" / "competitor_site_data.py",
            [
                (re.compile(r"\b\d+ MCP tools, \d+ CLI commands\b"), f"{mcp} MCP tools, {cmds} CLI commands"),
            ],
        )
    )

    # skills/roam/SKILL.md — Claude Code skill mentions the count.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "skills" / "roam" / "SKILL.md",
            [
                (re.compile(r"\broam has \d+ commands\b"), f"roam has {cmds} commands"),
            ],
        )
    )

    # docs/ci-integration.md — "all N commands" footer.
    REPLACEMENTS.append(
        (
            REPO_ROOT / "docs" / "ci-integration.md",
            [
                (re.compile(r"all \d+ commands"), f"all {cmds} commands"),
            ],
        )
    )


def _scrape(text: str, pat: re.Pattern) -> str | None:
    m = pat.search(text)
    return m.group(0) if m else None


def iter_replacements() -> "list[tuple[Path, list, bool]]":
    """Yield every REPLACEMENTS entry normalised to ``(path, patterns, marker_aware)``.

    ``build_replacements`` must have been called first. Entries are stored
    as either 2-tuples (legacy whole-file) or 3-tuples (marker-aware); this
    helper hides that distinction so callers — including tests — iterate one
    stable shape. Adding a new ``marker_aware`` surface no longer breaks any
    consumer that unpacks the list.
    """
    out: list[tuple[Path, list, bool]] = []
    for entry in REPLACEMENTS:
        if len(entry) == 3:
            path, patterns, marker_aware = entry
        else:
            path, patterns = entry
            marker_aware = False
        out.append((path, patterns, marker_aware))
    return out


# Files whose count phrases live OUTSIDE the auto-count marker blocks owned by
# ``dev/build_readme_counts.py``. The cousin script writes the marker-protected
# headline / authoritative blocks; this script owns the free-form prose count
# phrases scattered through the rest of the same Markdown files (directory-tree
# comments, MCP-section prose, the contributor reference table). To keep the
# two scripts strictly non-overlapping, every substitution below is applied to
# a *marker-masked* copy of the text — see ``_apply_marker_aware``.
_MARKER_BLOCK = re.compile(
    r"<!--\s*BEGIN auto-count:.*?-->.*?<!--\s*END auto-count:.*?-->",
    flags=re.DOTALL,
)


def _marker_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) char spans of every auto-count marker block."""
    return [(m.start(), m.end()) for m in _MARKER_BLOCK.finditer(text)]


def _apply_marker_aware(text: str, patterns: list[tuple[re.Pattern, str | None]]) -> tuple[str, list[tuple[str, str]]]:
    """Apply (pattern, replacement) substitutions OUTSIDE marker blocks only.

    Returns ``(new_text, hits)`` where ``hits`` is a list of
    ``(before, after)`` pairs for reporting. Substitutions whose only
    match falls inside an auto-count marker block are skipped — those
    sites are owned by ``dev/build_readme_counts.py`` and rewriting them
    here would make the two scripts fight over the same bytes.
    """
    spans = _marker_spans(text)

    def _in_marker(pos: int) -> bool:
        return any(start <= pos < end for start, end in spans)

    hits: list[tuple[str, str]] = []
    for pat, repl in patterns:
        if repl is None:
            continue
        # Re-scan from scratch each iteration so positions stay valid.
        out: list[str] = []
        last = 0
        spans = _marker_spans(text)
        for m in pat.finditer(text):
            if _in_marker(m.start()):
                continue
            out.append(text[last : m.start()])
            replaced = m.expand(repl)
            out.append(replaced)
            if replaced != m.group(0):
                hits.append((m.group(0), replaced))
            last = m.end()
        out.append(text[last:])
        text = "".join(out)
    return text, hits


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true", help="Rewrite files in place (default: dry-run)")
    args = ap.parse_args()

    version = _pyproject_version()
    published = _published_version()
    counts = _live_counts()
    langs = _live_languages()
    # ``with aliases`` reuses live alias_names from surface_counts rather than
    # a literal "+ 7" magic number — the moment a new alias lands in
    # ``cli._COMMANDS``, the header reflects it without an edit here
    # (W933-class stale-literal hazard).
    with_aliases = counts["canonical"] + counts["alias_names"]
    print(f"Live surface: {counts['commands']} commands ({counts['canonical']} canonical, {with_aliases} with aliases)")
    print(f"               {counts['mcp_tools']} MCP tools, {langs} languages")
    print(f"Declared version (pyproject.toml): {version}   -> identity pins")
    print(f"Published release (highest v* tag): {published}   -> install pins")
    if published_ref(published) != f"v{published}":
        print(f"  published under the ref {published_ref(published)}   -> action pins")
    if version != published and _RELEASE_TAG.fullmatch(f"v{version}") is None:
        print(f"  {version} is a pre-release: install pins stay at {published} until a final release is tagged")
    elif version != published:
        print(f"  bump-to-release window is OPEN: install pins stay at {published} until v{version} is tagged")
    print()

    build_replacements(counts, langs)

    drift_found = 0
    for path, patterns, marker_aware in iter_replacements():
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            print(f"WARN: cannot read {path.relative_to(REPO_ROOT)}: {e}")
            continue
        original = text
        rel = path.relative_to(REPO_ROOT).as_posix()
        if marker_aware:
            # Substitute only OUTSIDE auto-count marker blocks — those are
            # owned by dev/build_readme_counts.py.
            text, hits = _apply_marker_aware(text, patterns)
            for before, after in hits:
                drift_found += 1
                print(f"  {rel}: '{before}' -> '{after}'")
        else:
            for pat, repl in patterns:
                if repl is None:
                    continue
                new_text = pat.sub(repl, text)
                if new_text != text:
                    drift_found += 1
                    # Show before / after of the first match
                    m_before = pat.search(text)
                    if m_before:
                        print(f"  {rel}: '{m_before.group(0)}' -> '{repl}'")
                    text = new_text
        if args.write and text != original:
            path.write_text(text, encoding="utf-8")
            print(f"  -> wrote {rel}")

    # W1501 — release-version pins. Separate pass from the count REPLACEMENTS
    # above: the pin sweep walks every TRACKED file (so a new surface is
    # covered the day it lands), while the count machinery is an explicit
    # per-file registry whose overlap with dev/build_readme_counts.py is
    # pinned by tests/test_count_drift_no_overlap.py.
    pin_drift = release_pin_drift(version, published, write=args.write)
    for line in pin_drift:
        print(f"  {line}")
    drift_found += len(pin_drift)

    print()
    if drift_found == 0:
        print("All surface counts in sync.")
        print(f"All identity pins match pyproject {version}; all install pins match published {published}.")
        return 0
    if args.write:
        print(f"Synced {drift_found} pattern(s).")
        return 0
    print(f"{drift_found} drifted pattern(s). Run with --write to fix.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
