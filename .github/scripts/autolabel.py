"""Apply the release-drafter autolabeler rules to a pull request.

GitHub's default Actions policy blocks ``pull_request_target`` on public
repositories, and a ``pull_request`` run from a fork only gets a read-only
token, so the Autolabeler action cannot add labels to external pull requests.
This runs from the ``workflow_run`` workflow instead: that run belongs to the
base repository, so its token can write, and both this script and
``.github/release-drafter.yml`` are taken from the default branch.

The matchers implemented here are the ones this repository's configuration
uses: ``branch``, ``title`` and ``body``. A rule that starts using ``files``, or
a configuration that enables ``sync-labels``, fails loudly instead of silently
mislabeling a pull request.

The workflow passes the parsed configuration as JSON (see the ``yq`` step in
``.github/workflows/autolabeler.yaml``); keeping the YAML parser out of this
script avoids depending on a Python package the runner may not ship.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any

# The Autolabeler accepts a JS regex literal -- ``/fix/i``, ``/feat\/.+/`` --
# or plain text, which it escapes and matches as a substring. The action accepts
# the flags ``gimsuy``; ``g`` and ``y`` only affect ``lastIndex``, which the
# action resets before every test, so they have no Python equivalent to apply.
_REGEX_LITERAL = re.compile(r"^/.+/[AJUXgimsux]*$")
_SUPPORTED_FLAGS = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
}


def _compile_matcher(matcher: str) -> re.Pattern[str]:
    """Compile one configured matcher the way the Autolabeler does."""
    if not _REGEX_LITERAL.fullmatch(matcher):
        return re.compile(re.escape(matcher))
    delimiter = matcher.rfind("/")
    flags = 0
    for flag in set(matcher[delimiter + 1 :]):
        flags |= _SUPPORTED_FLAGS.get(flag, 0)
    return re.compile(matcher[1:delimiter], flags)


def _rule_labels(rule: dict[str, Any]) -> list[str]:
    """Return a rule's labels, with the scalar ``label`` form appended."""
    labels = list(rule.get("labels") or [])
    label = rule.get("label")
    if label is not None:
        labels.append(label)
    return labels


def _prepare(rule: dict[str, Any]) -> dict[str, Any]:
    """Validate and precompile one autolabeler rule."""
    if rule.get("files"):
        raise SystemExit(
            "The 'files' autolabeler matcher is not implemented by "
            ".github/scripts/autolabel.py. Extend the script before using it."
        )
    compiled = {
        "labels": _rule_labels(rule),
        "branch": [_compile_matcher(m) for m in rule.get("branch") or []],
        "title": [_compile_matcher(m) for m in rule.get("title") or []],
        "body": [_compile_matcher(m) for m in rule.get("body") or []],
        "stop-on-match": bool(rule.get("stop-on-match")),
        "fallback": bool(rule.get("fallback")),
    }
    if compiled["fallback"] and any(
        compiled[key] for key in ("branch", "title", "body")
    ):
        raise SystemExit("An autolabeler fallback rule must not specify matchers.")
    return compiled


def _match(
    rule: dict[str, Any], branch: str, title: str, body: str | None
) -> str | None:
    """Return the name of the first matcher that matches, or ``None``."""
    if any(pattern.search(branch) for pattern in rule["branch"]):
        return "branch"
    if any(pattern.search(title) for pattern in rule["title"]):
        return "title"
    if body is not None and any(pattern.search(body) for pattern in rule["body"]):
        return "body"
    return None


def select_labels(
    rules: list[dict[str, Any]], branch: str, title: str, body: str | None
) -> list[str]:
    """Return the labels the configuration selects, in configuration order."""
    labels: list[str] = []
    seen: set[str] = set()
    fallback: dict[str, Any] | None = None

    for rule in rules:
        if rule["fallback"]:
            if fallback is not None:
                raise SystemExit("Only one autolabeler fallback rule is supported.")
            fallback = rule
            continue
        if _match(rule, branch, title, body) is None:
            continue
        for label in rule["labels"]:
            if label not in seen:
                seen.add(label)
                labels.append(label)
        if rule["stop-on-match"]:
            break

    if not labels and fallback is not None:
        for label in fallback["labels"]:
            if label not in seen:
                seen.add(label)
                labels.append(label)
    return labels


def _github_api(*args: str) -> Any:
    """Call ``gh api`` and return its JSON response."""
    result = subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    )
    return json.loads(result.stdout)


def main() -> None:
    """Read the configuration and pull request, then add the selected labels."""
    repository = os.environ["GITHUB_REPOSITORY"]
    number = int(os.environ["PR_NUMBER"])

    with open(os.environ["CONFIG_PATH"], encoding="utf-8") as config_file:
        config = json.load(config_file)

    if config.get("sync-labels"):
        raise SystemExit(
            "'sync-labels' is not implemented by .github/scripts/autolabel.py. "
            "Extend the script before enabling it."
        )

    pull = _github_api(f"repos/{repository}/pulls/{number}")
    labels = select_labels(
        [_prepare(rule) for rule in config.get("autolabeler") or []],
        pull["head"]["ref"],
        pull["title"],
        pull.get("body"),
    )

    if not labels:
        print(  # noqa: T201 - workflow log output
            f"No configured autolabeler rule matched pull request #{number}."
        )
        return

    args = ["gh", "api", "-X", "POST", f"repos/{repository}/issues/{number}/labels"]
    for label in labels:
        args += ["-f", f"labels[]={label}"]
    subprocess.run(args, check=True)
    print(  # noqa: T201 - workflow log output
        f"Added labels {', '.join(labels)} to pull request #{number}."
    )


if __name__ == "__main__":
    sys.exit(main())
