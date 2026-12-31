"""The repository settings the release cycle relies on (ADR-009 §3.10), applied or checked.

A repository's settings are not in the repository, so this script applies them: an administrator
runs it with their own token, through `gh`. It is idempotent — a setting that holds is left alone —
and `--check` reports every setting that differs, changing nothing, and exits non-zero if any does.

- The ruleset `release cycle`, on the default branch and every line's branch `*.x`:
  - changes through a pull request only, merged with a merge commit;
  - no force push, no deletion;
  - the required checks, by the names of their summary jobs, reported by GitHub Actions;
  - the head branch up to date with its base before it merges;
  - no bypass, for anyone, administrators included.
- Where the repository has a merge queue — GitHub offers it to organisations — the ruleset
  `release cycle: merge queue`: one pull request per group, merged with a merge commit. GitHub
  refuses a merge queue on a pattern such as `*.x`, so it names the default branch and each line's
  branch that exists: cutting a new line means running this script again, and `--check` says so.
- Immutable releases: on.
- Head branches deleted on merge.
- The environment `release-signing`, whose secret `RELEASE_SIGNING_KEY` signs a release's
  `SHA256SUMS` (ADR-015 §3.1): open to the branches `main`, `[0-9]*.x` and `release/**` only — where
  a release or a pre-release is cut — with no required reviewer and no wait: the maintainer already
  publishes each draft by hand. The secret is a private key, which no script handles: the script
  says whether it is set, and how to set it.
- No other ruleset requiring checks of the default branch or of a line's: GitHub requires the
  checks of every ruleset, and an older one names jobs that may never report again. The script
  asks GitHub which rules it applies to each of those branches, an organisation's or an
  enterprise's included, and reports such a ruleset and leaves it: removing someone's ruleset is
  theirs to do, by hand.
- No classic branch protection requiring checks of the default branch or of a line's: GitHub
  requires those besides the rulesets' (#235). The script reads each of those branches that
  exists, reports a protection that requires checks, and leaves it, as it leaves a ruleset. A
  protection is set on a branch that exists: one written for a pattern, such as `*.x`, reaches a
  line only once that branch is cut, and the script reads it then.

Standard library only; GitHub through `gh api`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

# The summary jobs of the workflows that gate a pull request into the default branch, and the
# checks of the cycle itself. A matrix job's name is never one of them (§3.10).
DEFAULT_CHECKS = ("actions tests", "builds", "cli tests", "commit messages", "core tests", "memory tests",
                  "release gate", "repo checks", "runtime tests")
GITHUB_ACTIONS = 15368   # the app that reports a workflow's checks: a status posted by anyone else is not one
RULESET = "release cycle"
QUEUE_RULESET = "release cycle: merge queue"
BRANCHES = ["~DEFAULT_BRANCH", "refs/heads/*.x"]
LINE = re.compile(r"(0|[1-9][0-9]*)\.x")
ENVIRONMENT = "release-signing"
ENVIRONMENT_BRANCHES = ("main", "[0-9]*.x", "release/**")
SECRET = "RELEASE_SIGNING_KEY"


class GhError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status   # the API's HTTP status, when it answered


class Gh:
    """GitHub, through the `gh` command and its user's token."""

    def api(self, path: str, method: str = "GET", body: Any = None) -> Any:
        args = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
        if body is not None:
            args += ["--input", "-"]
        out = subprocess.run(args, input=json.dumps(body) if body is not None else None,
                             capture_output=True, text=True)
        if out.returncode != 0:
            # gh prints the API's answer on stdout — its `errors` say what failed — and its own line on stderr.
            status = re.search(r"\(HTTP ([0-9]{3})\)", out.stderr)
            raise GhError(f"{method} {path}: {' '.join(part.strip() for part in (out.stdout, out.stderr) if part.strip())}",
                          int(status.group(1)) if status else None)
        return json.loads(out.stdout) if out.stdout.strip() else None

    def all(self, path: str) -> List[Any]:
        """Every page of a list."""
        items, page = [], 1
        separator = "&" if "?" in path else "?"
        while True:
            batch = self.api(f"{path}{separator}per_page=100&page={page}") or []
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1


def desired_ruleset(checks: Sequence[str]) -> Dict[str, Any]:
    return {"name": RULESET, "target": "branch", "enforcement": "active", "bypass_actors": [],
            "conditions": {"ref_name": {"include": list(BRANCHES), "exclude": []}},
            "rules": [
                {"type": "deletion"},
                {"type": "non_fast_forward"},
                {"type": "pull_request", "parameters": {
                    "allowed_merge_methods": ["merge"],
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_approving_review_count": 0,
                    "required_review_thread_resolution": False}},
                {"type": "required_status_checks", "parameters": {
                    # Kept: a line's branch is then created only at a commit that carries the
                    # checks — a merge of the queue. Without a queue, cutting a line is likely
                    # refused; not checked live (ADR-009 §9).
                    "do_not_enforce_on_create": False,
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [{"context": c, "integration_id": GITHUB_ACTIONS} for c in sorted(checks)]}},
            ]}


def desired_queue(lines: Sequence[str]) -> Dict[str, Any]:
    return {"name": QUEUE_RULESET, "target": "branch", "enforcement": "active", "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"] + [f"refs/heads/{b}" for b in sorted(lines)],
                                        "exclude": []}},
            "rules": [{"type": "merge_queue", "parameters": {
                "check_response_timeout_minutes": 60,
                "grouping_strategy": "ALLGREEN",
                "max_entries_to_build": 1,
                "max_entries_to_merge": 1,
                "merge_method": "MERGE",
                "min_entries_to_merge": 1,
                "min_entries_to_merge_wait_minutes": 0}}]}


def _checks(params: Dict[str, Any]) -> List[str]:
    return sorted(f"{c.get('context')} ({c.get('integration_id', 'any app')})" for c in params.get("required_status_checks", []))


def ruleset_drift(desired: Dict[str, Any], actual: Optional[Dict[str, Any]]) -> List[str]:
    """How ``actual`` differs from ``desired``: every rule, parameter and condition that is off."""
    if actual is None:
        return [f"there is no ruleset named {desired['name']!r}"]
    drift = []
    if actual.get("enforcement") != "active":
        drift.append(f"it is {actual.get('enforcement')}, not active")
    if actual.get("bypass_actors"):
        drift.append(f"it lets {len(actual['bypass_actors'])} actor(s) bypass it, and should let nobody")
    want_refs = sorted(desired["conditions"]["ref_name"]["include"])
    include = sorted(actual.get("conditions", {}).get("ref_name", {}).get("include", []))
    if include != want_refs:
        drift.append(f"it applies to {include}, and should apply to {want_refs}")
    if actual.get("conditions", {}).get("ref_name", {}).get("exclude"):
        drift.append(f"it excludes {actual['conditions']['ref_name']['exclude']}, and should exclude nothing")
    have = {rule["type"]: rule.get("parameters", {}) for rule in actual.get("rules", [])}
    want = {rule["type"]: rule.get("parameters", {}) for rule in desired["rules"]}
    for kind, params in want.items():
        if kind not in have:
            drift.append(f"it has no {kind} rule")
            continue
        for key, value in params.items():
            if key == "required_status_checks":
                if _checks(have[kind]) != _checks(params):
                    missing = sorted(set(_checks(params)) - set(_checks(have[kind])))
                    extra = sorted(set(_checks(have[kind])) - set(_checks(params)))
                    drift.append(f"its required checks differ — missing {missing or 'none'}, not required here {extra or 'none'}")
            elif have[kind].get(key) != value:
                drift.append(f"its {kind} rule has {key} = {json.dumps(have[kind].get(key))}, and should have {json.dumps(value)}")
    for kind in sorted(set(have) - set(want)):
        drift.append(f"it has a {kind} rule, which the cycle does not set")
    return drift


@dataclass
class Setting:
    name: str
    drift: List[str]
    apply: Optional[Callable[[], None]]   # None: the script reports it, and leaves it to be done by hand
    by_hand: str = "remove it by hand, in the Settings → Rules of whoever owns it"   # how, when it is left


def ruleset_setting(gh: Gh, repository: str, name: str, desired: Dict[str, Any], found: List[Dict[str, Any]]) -> Setting:
    mine = [r for r in found if r.get("name") == desired["name"] and r.get("source_type", "Repository") == "Repository"]
    actual = gh.api(f"repos/{repository}/rulesets/{mine[0]['id']}") if mine else None

    def apply():
        if actual is None:
            gh.api(f"repos/{repository}/rulesets", "POST", desired)
        else:
            gh.api(f"repos/{repository}/rulesets/{actual['id']}", "PUT", desired)

    return Setting(name, ruleset_drift(desired, actual), apply)


def other_rulesets(gh: Gh, repository: str, found: List[Dict[str, Any]], default: str, lines: Sequence[str]) -> List[Setting]:
    """Every other ruleset that requires checks of the default branch or of a line's.

    GitHub says which active rules it applies to a branch, each with its ruleset: an organisation's
    or an enterprise's included, a pattern's `exclude` read, and a line not cut yet, such as `0.x`,
    matched all the same. The script asks it rather than matching the patterns itself (#226)."""
    mine = {r["id"] for r in found if r.get("name") in (RULESET, QUEUE_RULESET) and r.get("source_type", "Repository") == "Repository"}
    checks: Dict[int, List[str]] = {}
    for branch in [default, "0.x", *lines]:
        for rule in gh.all(f"repos/{repository}/rules/branches/{branch}"):
            if rule.get("type") != "required_status_checks" or rule.get("ruleset_id") in mine:
                continue
            contexts = [c.get("context") for c in rule.get("parameters", {}).get("required_status_checks", [])]
            if not contexts:
                continue    # a rule that names no check stands in no merge's way
            have = checks.setdefault(rule["ruleset_id"], [])
            have += [c for c in contexts if c not in have]
    result = []
    for ruleset_id, contexts in checks.items():
        ruleset = gh.api(f"repos/{repository}/rulesets/{ruleset_id}?includes_parents=true")
        owner = {"Organization": "the organisation's ruleset", "Enterprise": "the enterprise's ruleset"}.get(
            ruleset.get("source_type"), "the ruleset")
        result.append(Setting(f"{owner} {ruleset.get('name')!r}, which the cycle does not set", [
            f"it requires {len(contexts)} check(s) of its own — {', '.join(contexts)}: GitHub requires every "
            "ruleset's, so remove it by hand"], None))
    return result


def classic_protections(gh: Gh, repository: str, default: str, lines: Sequence[str]) -> List[Setting]:
    """Every classic branch protection that requires checks of the default branch or of a line's.

    GitHub requires them besides the rulesets' (#235). A protection is set on a branch that exists,
    so each one is read: a pattern's, such as `*.x`, reaches a line only once it is cut. A 404 is
    a branch with no protection, or none requiring checks; any other error stops the script and
    says why, never read as no protection. A token without administration rights may be refused
    here or at a read before this one: `--check` then stops at the first refusal."""
    result = []
    for branch in dict.fromkeys([default, *sorted(lines)]):
        try:
            protection = gh.api(f"repos/{repository}/branches/{branch}/protection/required_status_checks") or {}
        except GhError as error:
            if error.status == 404:
                continue
            raise
        contexts = [c.get("context") for c in protection.get("checks", [])]
        contexts += [c for c in protection.get("contexts", []) if c not in contexts]
        if not contexts:
            continue    # a protection that names no check stands in no merge's way
        result.append(Setting(f"the classic branch protection of {branch!r}, which the cycle does not set", [
            f"it requires {len(contexts)} check(s) of its own — {', '.join(contexts)}: GitHub requires them "
            "besides every ruleset's, so remove it by hand"], None,
            "remove it by hand, in the Settings → Branches of the repository"))
    return result


def _optional(gh: Gh, path: str) -> Any:
    """``path``'s answer, or None on a 404; any other error stops the script."""
    try:
        return gh.api(path)
    except GhError as error:
        if error.status == 404:
            return None
        raise


def environment_settings(gh: Gh, repository: str) -> List[Setting]:
    """The environment ``release-signing`` and its secret (ADR-015 §3.1)."""
    base = f"repos/{repository}/environments/{ENVIRONMENT}"
    environment = _optional(gh, base)
    want = sorted(ENVIRONMENT_BRANCHES)
    policies: List[Dict[str, Any]] = []
    drift = []
    if environment is None:
        drift.append(f"there is no environment named {ENVIRONMENT!r}")
    else:
        rules = environment.get("protection_rules") or []
        if any(r.get("type") == "required_reviewers" and r.get("reviewers") for r in rules):
            drift.append("it requires a reviewer, and should require none: the maintainer publishes each draft by hand")
        waits = [r.get("wait_timer") for r in rules if r.get("type") == "wait_timer" and r.get("wait_timer")]
        if waits:
            drift.append(f"it waits {waits[0]} minute(s) before a job runs, and should not wait")
        policy = environment.get("deployment_branch_policy") or {}
        if not policy.get("custom_branch_policies") or policy.get("protected_branches"):
            opened = "the protected branches" if policy.get("protected_branches") else "every branch"
            drift.append(f"it is open to {opened}, and should be open to {', '.join(ENVIRONMENT_BRANCHES)} only")
        else:
            policies = (gh.api(f"{base}/deployment-branch-policies?per_page=100") or {}).get("branch_policies", [])
            have = sorted(f"{p.get('name')}" + ("" if p.get("type", "branch") == "branch" else f" ({p.get('type')})")
                          for p in policies)
            if have != want:
                drift.append(f"it is open to {have}, and should be open to {want}")

    def apply() -> None:
        gh.api(base, "PUT", {"wait_timer": 0, "prevent_self_review": False, "reviewers": [],
                             "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}})
        current = (gh.api(f"{base}/deployment-branch-policies?per_page=100") or {}).get("branch_policies", [])
        kept = set()
        for found in current:
            if found.get("name") in ENVIRONMENT_BRANCHES and found.get("type", "branch") == "branch" \
                    and found.get("name") not in kept:
                kept.add(found["name"])
            else:
                gh.api(f"{base}/deployment-branch-policies/{found['id']}", "DELETE")
        for name in want:
            if name not in kept:
                gh.api(f"{base}/deployment-branch-policies", "POST", {"name": name, "type": "branch"})

    secrets = _optional(gh, f"{base}/secrets?per_page=100") if environment is not None else None
    secret_set = any(s.get("name") == SECRET for s in (secrets or {}).get("secrets", []))
    return [Setting(f"the environment {ENVIRONMENT!r}, open to {', '.join(ENVIRONMENT_BRANCHES)}, with no reviewer",
                    drift, apply),
            Setting(f"the secret {SECRET} of the environment {ENVIRONMENT!r}", [] if secret_set else ["it is not set"],
                    None, "set it by hand, the private key in PEM on its standard input:\n"
                          f"    gh secret set {SECRET} --env {ENVIRONMENT} --repo {repository} < release-signing.pem")]


def settings(gh: Gh, repository: str, checks: Sequence[str]) -> List[Setting]:
    repo = gh.api(f"repos/{repository}")
    found = gh.all(f"repos/{repository}/rulesets?includes_parents=false")
    result = [ruleset_setting(gh, repository, f"the ruleset {RULESET!r}, on the default branch and *.x",
                              desired_ruleset(checks), found)]
    lines = [b["name"] for b in gh.all(f"repos/{repository}/branches") if LINE.fullmatch(b["name"])]
    if repo.get("owner", {}).get("type") == "Organization":
        on = ", ".join(["the default branch"] + sorted(lines))
        result.append(ruleset_setting(gh, repository, f"the ruleset {QUEUE_RULESET!r}, on {on}",
                                      desired_queue(lines), found))
    immutable = (gh.api(f"repos/{repository}/immutable-releases") or {}).get("enabled") is True
    result.append(Setting("immutable releases", [] if immutable else ["they are off"],
                          lambda: gh.api(f"repos/{repository}/immutable-releases", "PUT")))
    result.append(Setting("head branches deleted on merge", [] if repo.get("delete_branch_on_merge") is True else ["they are kept"],
                          lambda: gh.api(f"repos/{repository}", "PATCH", {"delete_branch_on_merge": True})))
    result += environment_settings(gh, repository)
    default = repo.get("default_branch", "main")
    return (result + other_rulesets(gh, repository, found, default, lines)
            + classic_protections(gh, repository, default, lines))


def main(argv: Optional[Sequence[str]] = None, gh: Optional[Gh] = None) -> int:
    parser = argparse.ArgumentParser(prog="bin/setup-release.sh", description=__doc__.split("\n\n")[0])
    parser.add_argument("repository", help="OWNER/NAME")
    parser.add_argument("--check", action="store_true", help="report what differs, change nothing")
    parser.add_argument("--require", action="append", metavar="CHECK",
                        help="a required check, by name; repeat it. Default: Cortex's summary jobs")
    args = parser.parse_args(argv)
    gh = gh or Gh()
    checks = args.require or list(DEFAULT_CHECKS)

    try:
        found = settings(gh, args.repository, checks)
    except GhError as error:
        print(f"setup-release: {error}", file=sys.stderr)
        return 2
    drifted = [s for s in found if s.drift]
    for setting in found:
        if not setting.drift:
            print(f"✓ {setting.name}")
            continue
        print(f"✗ {setting.name}")
        for line in setting.drift:
            print(f"    {line}")
    if not any(s.name.startswith(f"the ruleset {QUEUE_RULESET!r}") for s in found):
        print("No merge queue: GitHub offers it to repositories of organisations. The gate runs again each night instead.")
    if args.check:
        print(f"{len(drifted)} setting(s) differ." if drifted else "Every setting holds.")
        return 1 if drifted else 0
    by_hand = [s for s in drifted if s.apply is None]
    for setting in drifted:
        if setting.apply is None:
            continue
        try:
            setting.apply()
        except GhError as error:
            print(f"setup-release: could not set {setting.name}: {error}", file=sys.stderr)
            return 2
        print(f"→ set {setting.name}")
    changed = len(drifted) - len(by_hand)
    print(f"{changed} setting(s) changed." if changed else "Nothing to change.")
    for setting in by_hand:
        print(f"! {setting.name}: left to you — {setting.by_hand}")
    return 1 if by_hand else 0


if __name__ == "__main__":
    sys.exit(main())
