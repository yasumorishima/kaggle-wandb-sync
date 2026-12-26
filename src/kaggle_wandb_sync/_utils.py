"""Shared utilities for kaggle-wandb-sync."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import subprocess
import sysconfig
import tempfile
import urllib.request
from pathlib import Path


TERMINAL_STATUSES = ("COMPLETE", "ERROR", "CANCEL")


def notify_discord(message: str) -> None:
    """Send a message to Discord via DISCORD_WEBHOOK_URL env var. No-op if not set."""
    url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not url:
        return
    try:
        data = json.dumps({"content": message}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass  # notifications are best-effort


def normalize_path(path_str: str) -> str:
    """Convert Git Bash-style paths (/c/Users/...) to Windows paths (C:/Users/...).

    Git Bash on Windows converts paths to /c/Users/... format, which Python
    does not understand. This function detects and converts them.
    """
    if len(path_str) >= 3 and path_str[0] == '/' and path_str[1].isalpha() and path_str[2] == '/':
        return path_str[1].upper() + ':' + path_str[2:]
    return path_str


def find_kaggle() -> str | None:
    """Find the kaggle executable path."""
    for name in ("kaggle", "kaggle.exe"):
        if found := shutil.which(name):
            return found
    for scheme in ("nt_user", "posix_user", None):
        try:
            scripts = Path(sysconfig.get_path("scripts", scheme) or "")
        except KeyError:
            continue
        for name in ("kaggle.exe", "kaggle"):
            candidate = scripts / name
            if candidate.exists():
                return str(candidate)
    return None


def find_wandb() -> str | None:
    """Find the wandb executable path."""
    for name in ("wandb", "wandb.exe"):
        if found := shutil.which(name):
            return found
    for scheme in ("nt_user", "posix_user", None):
        try:
            scripts = Path(sysconfig.get_path("scripts", scheme) or "")
        except KeyError:
            continue
        for name in ("wandb.exe", "wandb"):
            candidate = scripts / name
            if candidate.exists():
                return str(candidate)
    return None


def parse_kernel_status(raw: str) -> str:
    """Parse kernel status from 'has status "KernelWorkerStatus.COMPLETE"' format."""
    m = re.search(r'has status "([^"]+)"', raw)
    return m.group(1) if m else ""


def is_terminal(status: str) -> bool:
    """Return True if the status is a terminal state (complete/error/cancel)."""
    upper = status.upper()
    return any(s in upper for s in TERMINAL_STATUSES)


def get_kernel_status(kaggle_cmd: str, kernel_id: str) -> str:
    """Run kaggle kernels status and return parsed status string."""
    result = subprocess.run(
        [kaggle_cmd, "kernels", "status", kernel_id],
        capture_output=True,
        text=True,
    )
    raw = result.stdout + result.stderr
    return parse_kernel_status(raw)


def list_submissions(kaggle_cmd: str, competition_slug: str) -> dict[str, dict[str, str]] | None:
    """Your newest submissions to a competition, keyed by submission. None if the list can't be read.

    Columns are looked up by name: kaggle 2.x puts a ``ref`` column in front of the ones that
    1.x prints. Submissions without a ``ref`` are told apart by file name and date.
    """
    result = subprocess.run(
        [kaggle_cmd, "competitions", "submissions", "-c", competition_slug, "--csv"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"Could not list submissions: {(result.stderr or result.stdout).strip()[-300:]}")
        return None
    text = result.stdout
    start = re.search(r"^(ref,)?fileName,", text, re.M)
    if not start:
        # "No submissions found" is the normal answer before the first submission.
        if "no submissions" in text.lower():
            return {}
        print(f"Unexpected output from kaggle: {text.strip()[-300:]}")
        return None
    rows = csv.DictReader(io.StringIO(text[start.start():]))
    return {r.get("ref") or f"{r.get('fileName')} {r.get('date')}": r for r in rows}


def submission_state(row: dict[str, str]) -> str:
    """'complete', 'error' or 'pending', from either 'complete' or 'SubmissionStatus.COMPLETE'."""
    return (row.get("status") or "").rsplit(".", 1)[-1].strip().lower()


def wait_and_record_score(
    kaggle_cmd: str,
    competition_slug: str,
    output_dir: str,
    poll_interval: int = 30,
    max_attempts: int = 240,
) -> None:
    """Poll Kaggle submissions until a new scored entry appears, then record to W&B.

    Waits up to max_attempts * poll_interval seconds (default 2 hours).
    Reads W&B entity/project/run_id from wandb-metadata.json in output_dir.
    """
    import time

    print(f"Waiting for a new submission to '{competition_slug}' ...")
    print("Please submit via browser now. This step will wait up to 2 hours.")
    notify_discord(f"⚡ **W&B sync完了！ブラウザで提出してください**\nCompetition: `{competition_slug}`")

    for _ in range(3):  # without this list an old submission would look new
        before = list_submissions(kaggle_cmd, competition_slug)
        if before is not None:
            break
        time.sleep(poll_interval)
    if before is None:
        print("Skipping W&B score recording.")
        return
    print(f"Submissions listed now: {len(before)}")

    # A list shows only the newest submissions (20 by default), so its length stops
    # growing; a new submission is one that was not listed before.
    score = None
    for i in range(1, max_attempts + 1):
        time.sleep(poll_interval)
        new = {k: r for k, r in (list_submissions(kaggle_cmd, competition_slug) or {}).items()
               if k not in before}
        for key, row in new.items():
            pub_score = (row.get("publicScore") or "").strip()
            if submission_state(row) == "complete" and pub_score.lower() not in ("", "none"):
                score = pub_score
                break
            if submission_state(row) == "error":
                print(f"Submission {row.get('fileName')} failed on Kaggle. Still waiting for another one.")
                before[key] = row
        if score:
            print(f"New submission detected! publicScore={score}")
            break
        print(f"Attempt {i}/{max_attempts}: waiting for submission...")

    if not score:
        print("No new scored submission detected. Skipping W&B score recording.")
        return

    metadata_path = next(Path(output_dir).rglob("wandb-metadata.json"), None)
    if not metadata_path:
        print("No wandb-metadata.json found. Skipping W&B recording.")
        return

    try:
        meta = json.loads(metadata_path.read_text())
    except (json.JSONDecodeError, ValueError) as e:
        print(f"Failed to parse wandb-metadata.json: {e}")
        return
    entity = meta.get("entity", "")
    project = meta.get("project", "")
    run_id = meta.get("run_id", "")
    if not (entity and project and run_id):
        print(f"Incomplete W&B metadata: {meta}. Skipping.")
        return

    run_path = f"{entity}/{project}/{run_id}"
    print(f"Recording to W&B run: {run_path}")
    try:
        import wandb
        api = wandb.Api()
        run = api.run(run_path)
        run.summary.update({"submitted": True, "kaggle_score": float(score)})
        print(f"  kaggle_score = {score}")
        print(f"  submitted = True")
        notify_discord(
            f"✅ **スコア記録完了！**\nCompetition: `{competition_slug}`\n"
            # run.url is derived by the installed wandb client from its own
            # base URL (api_to_app_url, or WANDB_APP_URL), so it is as current
            # as that client -- unlike a hardcoded wandb.ai, which after the
            # 2026-09-30 domain move only keeps working via the redirect.
            f"Score: `{score}`\nW&B: {run.url}"
        )
    except Exception as e:
        print(f"Error recording to W&B: {e}")


def show_kernel_diagnostics(kaggle_cmd: str, kernel_id: str) -> None:
    """Download kernel output and print stdout + last 30 stderr lines.

    Useful for diagnosing kernel failures without opening the Kaggle UI.
    kernel_id format: username/kernel-slug
    """
    slug = kernel_id.split("/")[-1]
    with tempfile.TemporaryDirectory() as tmpdir:
        subprocess.run(
            [kaggle_cmd, "kernels", "output", kernel_id, "-p", tmpdir],
            capture_output=True,
        )
        log_file = Path(tmpdir) / f"{slug}.log"
        if not log_file.exists():
            print("(no kernel log found)")
            return

        try:
            entries = json.loads(log_file.read_text())
        except (json.JSONDecodeError, ValueError) as e:
            print(f"Kernel log is not valid JSON: {e}")
            print("--- raw log (last 30 lines) ---")
            raw_lines = log_file.read_text().splitlines()
            print("\n".join(raw_lines[-30:]))
            return

        stdout_lines = [e["data"] for e in entries if e.get("stream_name") == "stdout"]
        if stdout_lines:
            print("--- kernel stdout ---")
            print("".join(stdout_lines), end="")

        stderr_lines = [e["data"] for e in entries if e.get("stream_name") == "stderr"]
        if stderr_lines:
            print("\n--- last 30 stderr lines ---")
            print("".join(stderr_lines[-30:]), end="")
