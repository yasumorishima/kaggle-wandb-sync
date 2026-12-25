"""Waiting for a new submission, against the CSV that the kaggle CLI prints."""

import json
import subprocess
import sys
import time
import types

import pytest

from kaggle_wandb_sync import _utils

HEAD_2X = "ref,fileName,date,description,status,publicScore,privateScore"
HEAD_1X = "fileName,date,description,status,publicScore,privateScore"


def row(n, status="SubmissionStatus.COMPLETE", score="0.5", desc="baseline", ref=True):
    cells = [f"sub{n}.csv", f"2026-12-{n:02d} 01:02:03", desc, status, score, ""]
    return ",".join(([str(1000 + n)] if ref else []) + cells)


@pytest.fixture
def wait(monkeypatch, tmp_path):
    """Run wait_and_record_score on a series of CLI answers; returns what reached W&B."""
    (tmp_path / "wandb-metadata.json").write_text(
        json.dumps({"entity": "me", "project": "p", "run_id": "r1"}))
    recorded, calls = {}, []
    run = types.SimpleNamespace(summary=recorded, url="https://example.test/r1")
    monkeypatch.setitem(sys.modules, "wandb", types.SimpleNamespace(
        Api=lambda: types.SimpleNamespace(run=lambda path: run)))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)

    def go(*answers):
        queue = list(answers)

        def fake_run(cmd, **kw):
            calls.append(cmd)
            out = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(out, Exception):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=str(out))
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        monkeypatch.setattr(_utils.subprocess, "run", fake_run)
        _utils.wait_and_record_score("kaggle", "titanic", str(tmp_path), max_attempts=4)
        return recorded

    go.calls = calls
    return go


def csv_of(*rows, head=HEAD_2X):
    return "\n".join([head, *rows]) + "\n"


def test_score_of_the_new_submission_is_recorded(wait):
    old = [row(1, score="0.1"), row(2, score="0.2")]
    got = wait(csv_of(*old),
               csv_of(row(3, "SubmissionStatus.PENDING", ""), *old),
               csv_of(row(3, score="0.77"), *old))
    assert got == {"submitted": True, "kaggle_score": 0.77}


def test_competition_is_not_passed_as_the_word_list(wait):
    # "submissions list" makes kaggle look for a competition called "list"
    wait(csv_of(row(1)), csv_of(row(2, score="0.6"), row(1)))
    assert wait.calls[0] == ["kaggle", "competitions", "submissions", "-c", "titanic", "--csv"]


def test_full_page_still_notices_a_new_submission(wait):
    page = [row(n) for n in range(20, 0, -1)]
    got = wait(csv_of(*page), csv_of(row(21, score="0.9"), *page[:-1]))
    assert got["kaggle_score"] == 0.9


def test_comma_and_newline_in_the_description(wait):
    got = wait(csv_of(row(1)), csv_of(row(2, score="0.8", desc='"lgbm, 5 folds\nseed 1"'), row(1)))
    assert got["kaggle_score"] == 0.8


def test_kaggle_1x_columns(wait):
    old = csv_of(row(1, "complete", ref=False), head=HEAD_1X)
    new = csv_of(row(2, "complete", "0.4", ref=False), row(1, "complete", ref=False), head=HEAD_1X)
    assert wait(old, new)["kaggle_score"] == 0.4


def test_first_ever_submission(wait):
    assert wait("No submissions found\n", csv_of(row(1, score="0.3")))["kaggle_score"] == 0.3


def test_old_score_is_not_recorded_when_nothing_is_submitted(wait):
    assert wait(csv_of(row(1))) == {}


def test_failed_submission_then_a_good_one(wait):
    bad = row(2, "SubmissionStatus.ERROR", "")
    got = wait(csv_of(row(1)), csv_of(bad, row(1)), csv_of(row(3, score="0.65"), bad, row(1)))
    assert got["kaggle_score"] == 0.65


def test_unreadable_first_list_does_not_make_an_old_score_look_new(wait):
    assert wait(RuntimeError("404"), RuntimeError("404"), RuntimeError("404"), csv_of(row(1))) == {}


def test_one_failed_read_while_waiting_is_skipped(wait):
    got = wait(csv_of(row(1)), RuntimeError("503"), csv_of(row(2, score="0.6"), row(1)))
    assert got["kaggle_score"] == 0.6
