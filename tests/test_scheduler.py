from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from wayne_autopilot import Autopilot, GoalStore


def instant(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 7, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def test_goal_is_persistent_and_due_once(tmp_path):
    path = tmp_path / "autopilot.sqlite3"
    first = GoalStore(path)
    goal = first.add_goal("Revisar projeto", "Revisar riscos e próximos passos.", "once", now=instant())
    restored = GoalStore(path).get_goal(goal.id)
    assert restored is not None
    assert restored.title == "Revisar projeto"
    assert restored.status == "ACTIVE"
    assert restored.cadence == "once"


def test_one_time_goal_completes_and_is_not_claimed_again(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Checkpoint", "Produzir um plano objetivo.", "once", now=instant())
    claimed = store.claim_due(now=instant())
    assert claimed is not None
    claimed_goal, run_id = claimed
    assert claimed_goal.id == goal.id
    assert store.complete(goal.id, run_id, "Próximos passos definidos.", now=instant(1))
    assert store.get_goal(goal.id).status == "COMPLETED"
    assert store.claim_due(now=instant(2)) is None
    assert store.run_history(goal.id)[0]["status"] == "COMPLETED"


def test_daily_goal_is_rescheduled_after_success(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Rotina", "Revisar o progresso.", "daily", now=instant())
    claimed = store.claim_due(now=instant())
    assert claimed is not None
    assert store.complete(goal.id, claimed[1], "Checkpoint diário.", now=instant(2))
    updated = store.get_goal(goal.id)
    assert updated.status == "ACTIVE"
    assert datetime.fromisoformat(updated.next_run_at) == instant(2) + timedelta(days=1)


def test_pause_and_resume_are_explicit(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Rotina", "Revisar progresso.", now=instant())
    assert store.pause_goal(goal.id, now=instant(1))
    assert store.claim_due(now=instant(2)) is None
    assert store.resume_goal(goal.id, now=instant(3))
    assert store.claim_due(now=instant(3)) is not None


def test_concurrent_claims_do_not_duplicate_a_goal(tmp_path):
    path = tmp_path / "autopilot.sqlite3"
    GoalStore(path).add_goal("Exclusivo", "Executar um único checkpoint.", now=instant())

    def claim():
        return GoalStore(path).claim_due(now=instant())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: claim(), range(2)))
    assert sum(result is not None for result in results) == 1


def test_expired_lease_is_recovered_and_abandoned_run_is_recorded(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Recuperável", "Retomar após queda.", now=instant())
    first = store.claim_due(now=instant(), lease_seconds=30)
    assert first is not None
    recovered = store.claim_due(now=instant(1), lease_seconds=30)
    assert recovered is not None
    assert recovered[0].id == goal.id
    history = store.run_history(goal.id)
    assert history[0]["status"] == "RUNNING"
    assert history[0]["id"] == recovered[1]
    assert history[1]["status"] == "ABANDONED"


def test_three_failures_pause_goal_and_redact_credentials(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Provedor", "Verificar modelo.", now=instant())
    for index in range(3):
        current = instant(index * 600)
        claimed = store.claim_due(now=current)
        assert claimed is not None
        assert store.fail(
            goal.id,
            claimed[1],
            "HTTP failure gsk_abcdefghijklmnopqrstuvwxyz1234567890",
            now=current + timedelta(seconds=1),
        )
    updated = store.get_goal(goal.id)
    assert updated.status == "PAUSED"
    assert updated.failed_attempts == 3
    assert "gsk_" not in updated.last_error
    assert "[REDACTED]" in updated.last_error


def test_runner_executes_only_the_injected_processor(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    calls = []
    autopilot = Autopilot(store, lambda goal: calls.append(goal.id) or "Checkpoint seguro.")
    goal = autopilot.add_goal("Meta", "Analisar os próximos passos.", "once")
    assert autopilot.run_due_once() is True
    assert calls == [goal.id]
    assert store.get_goal(goal.id).status == "COMPLETED"
    assert autopilot.run_due_once() is False


def test_invalid_goal_and_cadence_are_rejected(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    with pytest.raises(ValueError):
        store.add_goal("", "Objetivo")
    with pytest.raises(ValueError):
        store.add_goal("Meta", "Objetivo", "hourly")
    with pytest.raises(ValueError):
        store.add_goal("Meta", "x" * 4001)


def test_memory_database_persists_across_store_operations():
    store = GoalStore(":memory:")
    goal = store.add_goal(
        "Memória compartilhada",
        "Verificar a mesma conexão lógica em operações separadas.",
        "once",
        now=instant(),
    )

    restored = store.get_goal(goal.id)
    assert restored is not None
    assert restored.title == "Memória compartilhada"

    claimed = store.claim_due(now=instant())
    assert claimed is not None
    assert claimed[0].id == goal.id
    assert store.complete(goal.id, claimed[1], "Checkpoint salvo.", now=instant(1))

    assert store.get_goal(goal.id).status == "COMPLETED"
    assert store.run_history(goal.id)[0]["result"] == "Checkpoint salvo."


def test_completed_result_redacts_known_secret_patterns(tmp_path):
    store = GoalStore(tmp_path / "autopilot.sqlite3")
    goal = store.add_goal("Checkpoint", "Criar um registro seguro.", "once", now=instant())
    claimed = store.claim_due(now=instant())
    assert claimed is not None
    assert store.complete(
        goal.id,
        claimed[1],
        "Análise concluída; token=abc1234567890123456789.",
        now=instant(1),
    )
    saved = store.get_goal(goal.id)
    assert "abc1234567890123456789" not in saved.last_result
    assert "[REDACTED]" in saved.last_result
