from pathlib import Path

from app.recovery import MAX_RECOVERY_ATTEMPTS, RECOVERY_BACKOFF_SECONDS, RunStateStore


def test_recovery_state_persists_phase_and_paths(tmp_path: Path):
    store = RunStateStore(tmp_path / "runs.db")
    worktree = tmp_path / "wt-issue-41"

    store.start(41, "Todo", "feat/issue-41", worktree)
    store.checkpoint(41, "committed")
    checkpoint = store.get(41)

    assert checkpoint is not None
    assert checkpoint.phase == "committed"
    assert checkpoint.branch == "feat/issue-41"
    assert checkpoint.worktree == str(worktree)


def test_recovery_retries_back_off_and_exhaust_to_operator(tmp_path: Path):
    store = RunStateStore(tmp_path / "runs.db")
    store.start(41, "Todo", "feat/issue-41", tmp_path / "wt-issue-41")

    for attempt in range(1, MAX_RECOVERY_ATTEMPTS + 1):
        checkpoint = store.record_failure(41, "Codex", "process exited", now=1000)
        assert checkpoint.attempts == attempt
        assert (checkpoint.retry_at is None) is (attempt == MAX_RECOVERY_ATTEMPTS)
        if attempt < MAX_RECOVERY_ATTEMPTS:
            assert checkpoint.retry_at == 1000 + RECOVERY_BACKOFF_SECONDS[attempt - 1]
        assert f"{attempt}/{MAX_RECOVERY_ATTEMPTS}" in checkpoint.pending_comment

    assert checkpoint.exhausted
    assert checkpoint.reason == "process exited"
    assert checkpoint.retry_at is None
    assert "<!-- session-monitor-recovery:41:3 -->" in checkpoint.pending_comment


def test_operator_action_resets_retry_budget_without_losing_worktree(tmp_path: Path):
    store = RunStateStore(tmp_path / "runs.db")
    worktree = tmp_path / "wt-issue-41"
    store.start(41, "Todo", "feat/issue-41", worktree)
    for _ in range(MAX_RECOVERY_ATTEMPTS):
        checkpoint = store.record_failure(41, "Git", "offline", now=1000)

    store.reset_after_operator_action(41, "In progress")
    checkpoint = store.get(41)

    assert checkpoint is not None
    assert checkpoint.attempts == 0
    assert checkpoint.retry_at is None
    assert checkpoint.worktree == str(worktree)

