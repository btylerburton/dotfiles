#!/usr/bin/env python3
"""
Traverse all directories from a root parent, find Git repositories, and update
the local main branch from origin/main even if another branch is checked out.

Default behavior is safe:
  - Fetch origin/main
  - Create local main if missing
  - Fast-forward local main if possible
  - Refuse to overwrite diverged local main

Use --force-main to force local main to exactly match origin/main.

Usage:
    python git_update_main_all.py [root_dir] [options]

Examples:
    python git_update_main_all.py
    python git_update_main_all.py /path/to/root
    python git_update_main_all.py /path/to/root --workers 8
    python git_update_main_all.py /path/to/root --dry-run
    python git_update_main_all.py /path/to/root --log update.log
    python git_update_main_all.py /path/to/root --force-main
    python git_update_main_all.py /path/to/root --branch master
"""

import os
import sys
import time
import argparse
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed


# --------------------------------------------------------------------------- #
# Logging setup
# --------------------------------------------------------------------------- #
def setup_logging(log_file=None):
    """Configure logging to console and optionally a file."""
    logger = logging.getLogger("git_update_main_all")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    if log_file:
        file_handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

    return logger


# --------------------------------------------------------------------------- #
# Repo discovery
# --------------------------------------------------------------------------- #
def find_git_repos(root, recurse_nested=False):
    """
    Yield paths of directories that appear to be Git repositories.

    Handles both:
      - normal repos with a .git directory
      - worktrees/submodules with a .git file
    """
    for dirpath, dirnames, filenames in os.walk(root):
        has_git_dir = ".git" in dirnames
        has_git_file = ".git" in filenames

        if has_git_dir or has_git_file:
            yield dirpath

            if has_git_dir:
                dirnames.remove(".git")

            if not recurse_nested:
                dirnames[:] = []


# --------------------------------------------------------------------------- #
# Git helpers
# --------------------------------------------------------------------------- #
def run_git(repo_path, args, timeout=300):
    """Run a git command in repo_path."""
    return subprocess.run(
        ["git"] + args,
        cwd=repo_path,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def command_output(result):
    """Return useful command output."""
    return (
        result.stderr.strip()
        or result.stdout.strip()
        or f"git exited with status {result.returncode}"
    )


def git_ref_exists(repo_path, ref, timeout=300):
    result = run_git(
        repo_path,
        ["show-ref", "--verify", "--quiet", ref],
        timeout=timeout,
    )
    return result.returncode == 0


def get_current_branch(repo_path, timeout=300):
    result = run_git(
        repo_path,
        ["branch", "--show-current"],
        timeout=timeout,
    )

    if result.returncode != 0:
        return None

    branch = result.stdout.strip()
    return branch or None


# --------------------------------------------------------------------------- #
# Update branch
# --------------------------------------------------------------------------- #
def git_update_branch(
    repo_path, remote="origin", branch="main", force_main=False, timeout=300
):
    """
    Fetch remote branch and update local branch.

    Default behavior:
      - Fetch origin/main
      - If local main does not exist, create it from origin/main
      - If local main exists and can fast-forward, update it
      - If local main has diverged, fail safely

    If force_main=True:
      - Local main is forced to match origin/main
      - This may discard local commits on main

    Returns:
      (repo_path, success: bool, message: str)
    """
    remote_ref = f"refs/remotes/{remote}/{branch}"
    local_ref = f"refs/heads/{branch}"
    remote_branch = f"{remote}/{branch}"

    try:
        # Fetch the remote branch directly into the remote-tracking ref.
        # Leading + allows origin/main itself to follow remote rewrites.
        fetch_refspec = f"+refs/heads/{branch}:{remote_ref}"

        fetch_result = run_git(
            repo_path,
            ["fetch", "--prune", remote, fetch_refspec],
            timeout=timeout,
        )

        if fetch_result.returncode != 0:
            return repo_path, False, command_output(fetch_result)

        if not git_ref_exists(repo_path, remote_ref, timeout=timeout):
            return repo_path, False, f"{remote_branch} does not exist after fetch"

        current_branch = get_current_branch(repo_path, timeout=timeout)
        local_branch_exists = git_ref_exists(repo_path, local_ref, timeout=timeout)

        # If local branch does not exist, create it from origin/main.
        if not local_branch_exists:
            create_result = run_git(
                repo_path,
                ["branch", "--track", branch, remote_branch],
                timeout=timeout,
            )

            if create_result.returncode == 0:
                return repo_path, True, f"created local {branch} from {remote_branch}"

            return repo_path, False, command_output(create_result)

        # If target branch is currently checked out, update the working tree.
        if current_branch == branch:
            if force_main:
                reset_result = run_git(
                    repo_path,
                    ["reset", "--hard", remote_branch],
                    timeout=timeout,
                )

                if reset_result.returncode == 0:
                    return (
                        repo_path,
                        True,
                        f"reset checked-out {branch} to {remote_branch}",
                    )

                return repo_path, False, command_output(reset_result)

            merge_result = run_git(
                repo_path,
                ["merge", "--ff-only", remote_branch],
                timeout=timeout,
            )

            if merge_result.returncode == 0:
                msg = merge_result.stdout.strip() or f"{branch} already up to date"
                return repo_path, True, msg

            return repo_path, False, command_output(merge_result)

        # If target branch is not checked out, we can update the branch ref.
        if force_main:
            update_result = run_git(
                repo_path,
                ["branch", "-f", branch, remote_branch],
                timeout=timeout,
            )

            if update_result.returncode == 0:
                return repo_path, True, f"forced local {branch} to {remote_branch}"

            return repo_path, False, command_output(update_result)

        # Safe fast-forward-only check:
        # local branch must be an ancestor of remote branch.
        ancestor_result = run_git(
            repo_path,
            ["merge-base", "--is-ancestor", branch, remote_branch],
            timeout=timeout,
        )

        if ancestor_result.returncode != 0:
            return (
                repo_path,
                False,
                f"local {branch} has diverged from {remote_branch}; not updating",
            )

        update_result = run_git(
            repo_path,
            ["branch", "-f", branch, remote_branch],
            timeout=timeout,
        )

        if update_result.returncode == 0:
            return repo_path, True, f"fast-forwarded local {branch} to {remote_branch}"

        return repo_path, False, command_output(update_result)

    except FileNotFoundError:
        return repo_path, False, "git executable not found on PATH"
    except subprocess.TimeoutExpired:
        return repo_path, False, f"git operation timed out after {timeout}s"
    except Exception as e:
        return repo_path, False, f"unexpected error: {e}"


def update_with_feedback(repo_path, remote, branch, force_main, timeout, logger):
    """Wrapper that logs repo start and measures elapsed time."""
    start = time.monotonic()
    logger.info(f"START   {repo_path}")

    repo, ok, message = git_update_branch(
        repo_path,
        remote=remote,
        branch=branch,
        force_main=force_main,
        timeout=timeout,
    )

    elapsed = time.monotonic() - start
    return repo, ok, message, elapsed


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Update local main branch for every Git repo under a root directory, "
            "even if another branch is checked out."
        )
    )
    parser.add_argument(
        "root",
        nargs="?",
        default=os.getcwd(),
        help="Root directory to scan. Default: current working directory.",
    )
    parser.add_argument(
        "--workers",
        "-w",
        type=int,
        default=4,
        help="Number of parallel workers. Default: 4.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only list repositories that would be updated.",
    )
    parser.add_argument(
        "--log",
        metavar="FILE",
        default=None,
        help="Also write output to this log file.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Per-repo timeout in seconds. Default: 300.",
    )
    parser.add_argument(
        "--recurse-nested",
        action="store_true",
        help="Also update nested repos/submodules found inside a repo.",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Remote name to fetch from. Default: origin.",
    )
    parser.add_argument(
        "--branch",
        default="main",
        help="Branch to update. Default: main.",
    )
    parser.add_argument(
        "--force-main",
        action="store_true",
        help=(
            "Force local branch to match remote branch. "
            "WARNING: this can discard local commits on that branch."
        ),
    )
    return parser.parse_args()


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    args = parse_args()
    logger = setup_logging(args.log)

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        logger.error(f"'{root}' is not a valid directory.")
        sys.exit(1)

    if args.workers < 1:
        logger.error("--workers must be at least 1.")
        sys.exit(1)

    logger.info(f"Scanning for Git repositories under: {root}")

    repos = list(find_git_repos(root, recurse_nested=args.recurse_nested))
    logger.info(f"Found {len(repos)} repositor{'y' if len(repos) == 1 else 'ies'}.")

    if args.dry_run:
        logger.info(
            f"Dry run - the following repos would fetch {args.remote}/{args.branch} "
            f"and update local {args.branch}:"
        )
        for repo in repos:
            logger.info(f"  {repo}")
        sys.exit(0)

    if not repos:
        logger.info("Nothing to do.")
        sys.exit(0)

    successes = []
    failures = []

    if args.force_main:
        logger.warning(
            f"--force-main enabled. Local {args.branch} branches may be reset to "
            f"{args.remote}/{args.branch}. Unpushed commits on {args.branch} could be lost."
        )

    logger.info(
        f"Updating local {args.branch} from {args.remote}/{args.branch} "
        f"with {args.workers} worker(s)..."
    )

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_to_repo = {
            executor.submit(
                update_with_feedback,
                repo,
                args.remote,
                args.branch,
                args.force_main,
                args.timeout,
                logger,
            ): repo
            for repo in repos
        }

        total = len(future_to_repo)
        completed = 0

        for future in as_completed(future_to_repo):
            completed += 1
            prefix = f"[{completed}/{total}]"

            try:
                repo, ok, message, elapsed = future.result()
            except Exception as e:
                repo = future_to_repo[future]
                logger.error(f"{prefix} FAILED  {repo}")
                logger.error(f"          unexpected worker error: {e}")
                failures.append((repo, str(e)))
                continue

            if ok:
                logger.info(f"{prefix} OK      {repo}  ({elapsed:.1f}s)")
                if message:
                    for line in message.splitlines():
                        logger.info(f"          {line}")
                successes.append(repo)
            else:
                logger.error(f"{prefix} FAILED  {repo}  ({elapsed:.1f}s)")
                for line in message.splitlines():
                    logger.error(f"          {line}")
                failures.append((repo, message))

    logger.info("=" * 60)
    logger.info("SUMMARY")
    logger.info("=" * 60)
    logger.info(f"Total repos processed: {len(successes) + len(failures)}")
    logger.info(f"Succeeded: {len(successes)}")
    logger.info(f"Failed:    {len(failures)}")

    if failures:
        logger.info("Errored repositories:")
        for repo, message in failures:
            logger.info(f"  {repo}")
            for line in message.splitlines():
                logger.info(f"      {line}")

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
