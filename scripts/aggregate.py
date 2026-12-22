import os
import re
import sys
import shutil
import subprocess
from pathlib import Path
import yaml


def run(*cmd, cwd=None):
    subprocess.check_call(list(cmd), cwd=cwd)


def sh(*cmd, cwd=None) -> str:
    return subprocess.check_output(list(cmd), cwd=cwd, text=True).strip()


def rm_tree(p: Path):
    if p.exists():
        shutil.rmtree(p)


PR_LINE = re.compile(r"^(\s*)(-\s*([\w-]+)\s+refs/pull/(\d+)/head\b)", re.M)


def pr_closed(remote_url, number, base, token):
    """True when PR `number` is closed: merged into `base`, the branch the section aggregates, or,
    in a qrtl repo, closed without merging (the work was dropped). A PR merged into another branch,
    or another organization's PR closed unmerged (a stale bot may have closed it), is kept."""
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote_url)
    if not m:
        return None
    env = dict(os.environ, GH_TOKEN=token)
    try:
        out = subprocess.check_output(["gh", "api", f"repos/{m[1]}/{m[2]}/pulls/{number}",
                                       "--jq", ".state, .merged, .base.ref"],
                                      env=env, text=True, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as e:
        print(f"WARNING cannot read {m[1]}/{m[2]} PR {number}, line kept: {e.output.strip()}")
        return None
    parts = out.split()
    if len(parts) != 3:
        print(f"WARNING unexpected answer for {m[1]}/{m[2]} PR {number}, line kept: {out.strip()}")
        return None
    state, merged, pr_base = parts
    return state == "closed" and (pr_base == base if merged == "true" else m[1] == "qrtl")


def drop_closed_pr_lines(cfg_text, token):
    """Delete the `- <remote> refs/pull/N/head` lines whose PR is closed: a merged one is in the
    base branch already (and the production promotion refuses its line), a dropped one should not
    stay on staging. Git history keeps the line."""
    remotes, bases, out, dropped = {}, {}, [], []
    for line in cfg_text.splitlines(keepends=True):
        if re.match(r"^\S", line):
            remotes, bases = {}, {}
        m = re.match(r"^\s+([\w-]+):\s*(\S*github\.com\S+)", line)
        if m:
            remotes[m[1]] = m[2].strip("\"'")
        m = re.match(r"^\s*-\s*([\w-]+)\s+(\S+)", line)
        if m and not m[2].startswith("refs/pull/"):
            bases[m[1]] = m[2]
        m = PR_LINE.match(line)
        if m and m[3] in remotes and m[3] in bases and pr_closed(remotes[m[3]], m[4], bases[m[3]], token):
            dropped.append(m[4])
            continue
        out.append(line)
    return "".join(out), dropped


# deploy-production.yml's gate repeats this test: change both.
def is_series_merge(merge):
    if isinstance(merge, dict):
        merge = f"{merge['remote']} {merge['ref']}" if set(merge) == {"remote", "ref"} else ""
    return bool(re.fullmatch(r"\S+ +\d+\.\d+", str(merge).strip()))


def release_recipe(cfg_text):
    """The recipe with only its series-branch (16.0) merges; `cfg_text` itself when it has no others."""
    data = yaml.safe_load(cfg_text)
    dropped = False
    for name, section in data.items():
        merges = (section or {}).get("merges") or []
        if merges and not is_series_merge(merges[0]):
            raise SystemExit(f"repos.yml: the first merge of {name} must be its series branch, like origin 16.0")
        kept = [m for m in merges if is_series_merge(m)]
        if kept != merges:
            section["merges"], dropped = kept, True
    return yaml.safe_dump(data, sort_keys=False) if dropped else cfg_text


def snapshot(repo, branch, dirs, cfg_text, message):
    """Aggregate `cfg_text` in the clone at `repo` and push the tree as `branch`.
    Returns the branch's commit and whether it is new."""
    try:
        run("git", "fetch", "origin", branch, cwd=repo)
        run("git", "checkout", "-B", branch, f"origin/{branch}", cwd=repo)
    except subprocess.CalledProcessError:
        # A new branch starts its own history: the promotion accepts any commit
        # behind the release branch, so no other commit may be its ancestor.
        run("git", "checkout", "--orphan", branch, cwd=repo)

    # Wipe everything except .git so the branch contains only aggregated output
    for item in repo.iterdir():
        if item.name == ".git":
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    run("git", "rm", "-rf", "--cached", "--ignore-unmatch", ".", cwd=repo)

    # The recipe stays in the snapshot so the commit says what went into it: the
    # production promotion refuses a candidate built with unreleased work.
    (repo / "repos.yml").write_text(cfg_text, encoding="utf-8")
    run("gitaggregate", "-c", "repos.yml", cwd=repo)

    # Remove inner .git dirs so aggregated repos become plain directories
    for d in dirs:
        rm_tree(repo / d / ".git")

    run("git", "add", "-A", cwd=repo)
    if subprocess.call(["git", "diff", "--cached", "--quiet"], cwd=repo) == 0:
        print(f"{branch}: no changes staged. Skip commit/push.")
        return sh("git", "rev-parse", "HEAD", cwd=repo), False
    run("git", "commit", "-m", message, cwd=repo)
    run("git", "push", "origin", branch, "--force-with-lease", cwd=repo)
    return sh("git", "rev-parse", "HEAD", cwd=repo), True


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: aggregate_to_branch.py repos.yml")

    # 認証：まず GH_TOKEN（GITHUB_TOKEN）を優先。なければ AGG_PAT を使う
    token = os.environ.get("GH_TOKEN") or os.environ.get("AGG_PAT")
    if not token:
        raise SystemExit("GH_TOKEN or AGG_PAT is required")

    target_branch = os.environ.get("TARGET_BRANCH", "_git_aggregated")
    config_branch = os.environ.get("CONFIG_BRANCH", "aggregate-config")
    commit_message = os.environ.get("COMMIT_MESSAGE", "update addons")

    run("git", "config", "--global", "user.name", "aggregate-bot")
    run("git", "config", "--global", "user.email", "aggregate-bot@users.noreply.github.com")

    # The qrtl-aggregate App's token reads every repo of the organization;
    # GITHUB_TOKEN (above) is kept for pushing to this one.
    read_token = os.environ.get("AGG_APP_TOKEN")
    if not read_token:
        raise SystemExit("AGG_APP_TOKEN is required: the qrtl-aggregate token step provides it")

    cfg_path = Path(sys.argv[1])
    cfg_text = cfg_path.read_text(encoding="utf-8")
    data = yaml.safe_load(cfg_text) or {}
    if not isinstance(data, dict):
        raise SystemExit("repos.yml top level must be a mapping")
    # The App token is the one credential; one in a URL would be committed with
    # the recipe and deployed with the snapshot. Named by section, never printed.
    for name, section in data.items():
        for remote, url in ((section or {}).get("remotes") or {}).items():
            if re.match(r"https?://[^/\s]+@", str(url)):
                raise SystemExit(f"repos.yml: {name} remote {remote} embeds a credential; name it by its plain URL")
    cfg_text, dropped = drop_closed_pr_lines(cfg_text, read_token)
    if dropped:
        cfg_path.write_text(cfg_text, encoding="utf-8")
        run("git", "add", str(cfg_path))
        run("git", "commit", "-m", "repos.yml: drop closed PR lines " + " ".join("#" + n for n in dropped) + " [skip ci]")
        # A developer's push in the same minute wins; the next run drops the lines again.
        if subprocess.call(["git", "push", "origin", f"HEAD:refs/heads/{config_branch}"]) != 0:
            print("WARNING could not push the cleaned repos.yml; aggregating from it anyway")

    if not any((v or {}).get("remotes", {}).get("origin") for v in data.values()):
        raise SystemExit("repos.yml: no remotes.origin found")

    work = Path("_work")
    rm_tree(work)
    work.mkdir()

    os.environ["GIT_TERMINAL_PROMPT"] = "0"

    # NNN-private を token付き HTTPS で clone（origin をいじらず push まで通す）
    repo_url = sh("git", "remote", "get-url", "origin")  # checkout済みのこのrepo
    # 例: https://github.com/ORG/NNN-private.git
    if repo_url.startswith("git@github.com:"):
        repo_url = "https://github.com/" + repo_url[len("git@github.com:"):]
    if repo_url.startswith("https://github.com/"):
        repo_url = repo_url.replace("https://github.com/", f"https://x-access-token:{token}@github.com/", 1)

    repo = work / "repo"
    run("git", "clone", repo_url, str(repo))

    # Fetches of the organization's repos by their plain URL go through the read
    # token. Set only now: a rule also rewrites `remote get-url` and pushes, and
    # the App token cannot write.
    org = os.environ["GITHUB_REPOSITORY"].split("/")[0]
    run("git", "config", "--global", f"url.https://x-access-token:{read_token}@github.com/{org}/.insteadOf", f"https://github.com/{org}/")

    # The release snapshot (the recipe's series branches alone) is what
    # production promotes; the staging snapshot is the full recipe, or the same
    # commit when they match.
    dirs = [k.replace("./", "") for k in data]
    release_cfg = release_recipe(cfg_text)
    release, _ = snapshot(repo, f"{target_branch}_release", dirs, release_cfg, commit_message)
    if release_cfg == cfg_text:
        changed = sh("git", "ls-remote", "origin", f"refs/heads/{target_branch}", cwd=repo).split("\t")[0] != release
        run("git", "push", "origin", f"{release}:refs/heads/{target_branch}", "--force", cwd=repo)
    else:
        _, changed = snapshot(repo, target_branch, dirs, cfg_text, commit_message)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")

if __name__ == "__main__":
    main()
