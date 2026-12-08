"""A failed hub poll is a retry, not evidence that the daemon is hung."""

from datetime import datetime, timedelta, timezone

from click.testing import CliRunner

from agent_comms import cli, operations
from agent_comms.store import DaemonState, Store
from tests.conftest import FakeTransport


class PollTransport(FakeTransport):
    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)

    def get_events(self, **kwargs):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_poll_fields_are_null_before_first_success(seat, monkeypatch):
    monkeypatch.setattr(operations.time, "sleep", lambda seconds: None)
    transport = PollTransport([ConnectionError("private address in error")])
    operations.run_daemon(transport_factory=lambda credential: transport,
                          max_iterations=1)
    data = operations.stats()
    assert data["last_successful_poll_at"] is None
    assert data["poll_age_seconds"] is None
    assert data["last_failed_poll_at"] is not None
    assert data["failing_since"] == data["last_failed_poll_at"]
    assert data["last_error_kind"] == "ConnectionError"
    assert "private address" not in data["daemon"]


def test_success_is_recorded_only_after_get_events_returns(seat):
    transport = PollTransport([{"result": "success", "events": []}])
    operations.run_daemon(transport_factory=lambda credential: transport,
                          max_iterations=1)
    data = operations.stats()
    assert data["last_successful_poll_at"] is not None
    assert data["poll_age_seconds"] is not None
    assert data["last_failed_poll_at"] is None
    assert data["failing_since"] is None


def test_failure_run_and_recovery_are_persisted(seat, monkeypatch):
    monkeypatch.setattr(operations.time, "sleep", lambda seconds: None)
    transport = PollTransport([ConnectionError("first"), ConnectionError("second")])
    operations.run_daemon(transport_factory=lambda credential: transport,
                          max_iterations=2)
    before = operations.stats()
    assert before["failing_since"] is not None
    assert "first" not in before["daemon"]
    # A new process resets the current failure run but preserves its last
    # failure and eventual successful poll in the same durable store.
    store = Store(seat / ".comms")
    store.start_polling()
    assert store.daemon_state().failing_since is None
    store.poll_succeeded()
    after = operations.stats()
    assert after["last_successful_poll_at"] is not None
    assert after["poll_age_seconds"] is not None
    assert after["failing_since"] is None
    assert after["last_failed_poll_at"] == before["last_failed_poll_at"]
    assert after["last_error_kind"] == "ConnectionError"
    assert Store(seat / ".comms").poll_health()["last_successful_poll_at"] == after[
        "last_successful_poll_at"]


def test_retrying_and_wedged_are_different_states():
    now = datetime.now(tz=timezone.utc)
    failure = DaemonState(running=True, pid=4, last_tick=now - timedelta(days=5),
                          last_successful_poll_at=now - timedelta(days=5),
                          last_failed_poll_at=now - timedelta(seconds=30),
                          failing_since=now - timedelta(days=5),
                          last_error_kind="UnrecoverableNetworkError")
    assert failure.retrying and not failure.stale
    assert "retrying: UnrecoverableNetworkError since" in failure.summary()
    assert "WEDGED" not in failure.summary()
    failure.last_failed_poll_at = now - timedelta(seconds=301)
    assert failure.stale and not failure.retrying
    assert "WEDGED" in failure.summary()


def test_status_does_not_call_a_retrying_daemon_ready(monkeypatch):
    now = datetime.now(tz=timezone.utc)
    daemon = DaemonState(running=True, pid=4,
                         last_failed_poll_at=now,
                         failing_since=now - timedelta(minutes=2),
                         last_error_kind="UnrecoverableNetworkError")
    monkeypatch.setattr(operations, "status", lambda: operations.Status(
        enabled=True, detail="", tag="ready", identity="test", channel="test",
        credential="private", ready=True, daemon=daemon, wake_trigger="comms wake"))
    result = CliRunner().invoke(cli.main, ["status"])
    assert result.exit_code == cli.EXIT_FAULT
    assert "NOT RECEIVING" in result.output
    assert "retrying: UnrecoverableNetworkError since" in result.output
    assert "WEDGED" not in result.output


def test_stats_json_has_structured_poll_fields(seat):
    result = CliRunner().invoke(cli.main, ["stats", "--json"])
    assert result.exit_code == 0
    import json
    data = json.loads(result.output)
    assert data["last_successful_poll_at"] is None
    assert data["poll_age_seconds"] is None
    assert data["last_failed_poll_at"] is None
    assert data["failing_since"] is None
    assert data["last_error_kind"] is None
