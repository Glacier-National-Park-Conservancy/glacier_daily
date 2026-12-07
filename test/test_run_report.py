"""Tests for shared.run_report module."""

import json
import logging
import os
import sys
import threading
from datetime import timedelta

import pytest

from shared.datetime_utils import now_mountain
from shared.logging_config import get_logger, setup_logging
from shared.run_context import start_run
from shared.run_report import (
    RunReport,
    build_report,
    complete_run,
    upload_status_report,
)
from shared.timing import ModuleResult, get_timing

_unix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="File locking requires Unix"
)


class TestRunReport:
    def test_to_json_valid(self):
        report = RunReport(run_id="abc123", run_type="email")
        parsed = json.loads(report.to_json())
        assert parsed["run_id"] == "abc123"
        assert parsed["run_type"] == "email"

    def test_to_dict(self):
        report = RunReport(run_id="abc123", overall_status="partial")
        d = report.to_dict()
        assert d["run_id"] == "abc123"
        assert d["overall_status"] == "partial"
        assert isinstance(d["modules"], dict)

    def test_default_status_is_success(self):
        report = RunReport()
        assert report.overall_status == "success"


class TestBuildReport:
    def test_build_with_run_context(self):
        run = start_run("email")
        report = build_report(environment="development")
        assert report.run_id == run.run_id
        assert report.run_type == "email"
        assert report.environment == "development"
        assert report.overall_status == "success"

    def test_build_without_run_context(self):
        report = build_report()
        assert report.run_id == "unknown"
        assert report.run_type == "unknown"

    def test_build_status_partial(self):
        start_run("web_update")
        timing = get_timing()
        timing.record(
            ModuleResult(name="weather", status="success", duration_seconds=1.0)
        )
        timing.record(
            ModuleResult(
                name="trails", status="error", duration_seconds=0.5, error="timeout"
            )
        )
        report = build_report()
        assert report.overall_status == "partial"
        assert len(report.errors) == 1
        assert "trails: timeout" in report.errors[0]

    def test_build_status_failure(self):
        start_run("email")
        timing = get_timing()
        timing.record(
            ModuleResult(
                name="weather", status="error", duration_seconds=1.0, error="down"
            )
        )
        timing.record(
            ModuleResult(
                name="trails", status="error", duration_seconds=0.5, error="timeout"
            )
        )
        report = build_report()
        assert report.overall_status == "failure"
        assert len(report.errors) == 2

    def test_build_status_partial_on_warnings(self):
        """Warnings (no errors) -> overall_status is 'partial'."""
        start_run("email")
        timing = get_timing()
        timing.record(
            ModuleResult(name="weather", status="success", duration_seconds=1.0)
        )
        timing.record(
            ModuleResult(
                name="sunrise",
                status="warning",
                duration_seconds=0.5,
                error="Unexpected error in process_video: codec error",
            )
        )
        report = build_report()
        assert report.overall_status == "partial"
        assert any("sunrise (warning)" in e for e in report.errors)

    def test_build_status_errors_and_warnings(self):
        """Mix of errors and warnings -> 'partial', both in errors list."""
        start_run("email")
        timing = get_timing()
        timing.record(
            ModuleResult(
                name="weather",
                status="error",
                duration_seconds=1.0,
                error="timeout",
            )
        )
        timing.record(
            ModuleResult(
                name="sunrise",
                status="warning",
                duration_seconds=0.5,
                error="no video",
            )
        )
        timing.record(
            ModuleResult(name="roads", status="success", duration_seconds=0.3)
        )
        report = build_report()
        assert report.overall_status == "partial"
        assert len(report.errors) == 2

    def test_build_status_all_warnings_not_failure(self):
        """All modules warned but none errored -> 'partial', not 'failure'."""
        start_run("email")
        timing = get_timing()
        timing.record(
            ModuleResult(
                name="weather",
                status="warning",
                duration_seconds=1.0,
                error="aqi failed",
            )
        )
        timing.record(
            ModuleResult(
                name="sunrise",
                status="warning",
                duration_seconds=0.5,
                error="no video",
            )
        )
        report = build_report()
        assert report.overall_status == "partial"

    def test_build_includes_timing_summary(self):
        start_run("email")
        timing = get_timing()
        timing.record(
            ModuleResult(name="weather", status="success", duration_seconds=2.345)
        )
        report = build_report()
        assert "weather" in report.modules
        assert report.modules["weather"]["status"] == "success"
        assert report.modules["weather"]["duration_seconds"] == 2.35

    def test_build_report_run_type_web_update(self):
        start_run("web_update")
        report = build_report()
        assert report.run_type == "web_update"


class TestBuildReportLogCapture:
    """Tests for log_lines integration in build_report."""

    @staticmethod
    def _setup_logging(monkeypatch):
        """Helper to set up logging with capture."""
        monkeypatch.setenv("ENVIRONMENT", "development")
        root = logging.getLogger()
        root.handlers.clear()
        setup_logging()

    def test_build_report_includes_log_lines(self, monkeypatch):
        self._setup_logging(monkeypatch)
        start_run("email")
        logger = get_logger("test.report")
        logger.info("hello from test")
        report = build_report(environment="development")
        assert len(report.log_lines) >= 1
        assert any("hello from test" in line for line in report.log_lines)

    def test_build_report_empty_without_capture(self):
        start_run("email")
        report = build_report()
        assert report.log_lines == []

    def test_log_lines_serialized_in_json(self, monkeypatch):
        self._setup_logging(monkeypatch)
        start_run("email")
        get_logger("test.json").info("serialize me")
        report = build_report()
        parsed = json.loads(report.to_json())
        assert "log_lines" in parsed
        assert isinstance(parsed["log_lines"], list)
        assert any("serialize me" in line for line in parsed["log_lines"])


class TestFinalizeStatus:
    def test_no_delivery_data(self):
        report = RunReport(overall_status="success")
        report.finalize_status()
        assert report.overall_status == "success"

    def test_all_sent(self):
        report = RunReport(overall_status="success")
        report.email_delivery = {"sent": 100, "failed": 0}
        report.finalize_status()
        assert report.overall_status == "success"

    def test_some_failed_escalates_to_partial(self):
        report = RunReport(overall_status="success")
        report.email_delivery = {"sent": 90, "failed": 10}
        report.finalize_status()
        assert report.overall_status == "partial"

    def test_all_failed_escalates_to_failure(self):
        report = RunReport(overall_status="success")
        report.email_delivery = {"sent": 0, "failed": 100}
        report.finalize_status()
        assert report.overall_status == "failure"

    def test_partial_stays_partial_with_delivery_failures(self):
        report = RunReport(overall_status="partial")
        report.email_delivery = {"sent": 90, "failed": 10}
        report.finalize_status()
        assert report.overall_status == "partial"

    def test_failure_stays_failure(self):
        report = RunReport(overall_status="failure")
        report.email_delivery = {"sent": 100, "failed": 0}
        report.finalize_status()
        assert report.overall_status == "failure"

    def test_zero_sent_zero_failed_email_run_is_failure(self):
        """sent=0, failed=0 on an email run should be failure, not success."""
        report = RunReport(overall_status="success", run_type="email")
        report.email_delivery = {"sent": 0, "failed": 0}
        report.finalize_status()
        assert report.overall_status == "failure"

    def test_zero_sent_zero_failed_web_update_stays_success(self):
        """sent=0, failed=0 on a non-email run should remain success."""
        report = RunReport(overall_status="success", run_type="web_update")
        report.email_delivery = {"sent": 0, "failed": 0}
        report.finalize_status()
        assert report.overall_status == "success"

    def test_canary_failure_adds_error(self):
        report = RunReport(overall_status="success")
        report.email_delivery = {
            "sent": 100,
            "failed": 0,
            "canary_verified": False,
            "canary_message": "not received after 6 attempts",
        }
        report.finalize_status()
        # Status stays success (canary is informational)
        assert report.overall_status == "success"
        assert any("canary" in e for e in report.errors)

    def test_canary_success_no_error(self):
        report = RunReport(overall_status="success")
        report.email_delivery = {
            "sent": 100,
            "failed": 0,
            "canary_verified": True,
        }
        report.finalize_status()
        assert report.overall_status == "success"
        assert len(report.errors) == 0


class TestUploadStatusReport:
    def test_status_file_is_not_served(self, monkeypatch):
        # server/ is public (the tunnel serves it); the history isn't.
        from shared import run_report

        monkeypatch.undo()  # conftest points it at a temp file
        assert run_report.STATUS_FILE == "logs/status.json"
        assert run_report.LEGACY_STATUS_FILE == "server/status.json"

    def test_moves_the_old_history_on_first_write(self, tmp_path, monkeypatch):
        status_file = tmp_path / "logs" / "status.json"
        legacy = tmp_path / "server" / "status.json"
        legacy.parent.mkdir()
        legacy.write_text(
            json.dumps(
                {"runs": [{"run_id": "old1", "end_time": now_mountain().isoformat()}]}
            ),
            encoding="utf-8",
        )
        (tmp_path / "server" / "status.json.lock").write_text("")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", str(status_file))
        monkeypatch.setattr("shared.run_report.LEGACY_STATUS_FILE", str(legacy))

        upload_status_report(
            RunReport(run_id="new1", end_time=now_mountain().isoformat())
        )

        data = json.loads(status_file.read_text(encoding="utf-8"))
        assert [r["run_id"] for r in data["runs"]] == ["old1", "new1"]
        assert not legacy.exists()
        assert not (tmp_path / "server" / "status.json.lock").exists()

    def test_leaves_the_old_file_once_moved(self, tmp_path, monkeypatch):
        status_file = tmp_path / "status.json"
        legacy = tmp_path / "legacy.json"
        status_file.write_text(json.dumps({"runs": []}), encoding="utf-8")
        legacy.write_text(json.dumps({"runs": [{"run_id": "stale"}]}), encoding="utf-8")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", str(status_file))
        monkeypatch.setattr("shared.run_report.LEGACY_STATUS_FILE", str(legacy))

        upload_status_report(
            RunReport(run_id="new1", end_time=now_mountain().isoformat())
        )

        data = json.loads(status_file.read_text(encoding="utf-8"))
        assert [r["run_id"] for r in data["runs"]] == ["new1"]
        assert legacy.exists()

    def test_creates_status_file(self, tmp_path, monkeypatch):
        status_file = str(tmp_path / "server" / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        report = RunReport(
            run_id="abc123",
            run_type="email",
            end_time=now_mountain().isoformat(),
            overall_status="success",
        )

        upload_status_report(report)

        assert os.path.exists(status_file)
        with open(status_file, encoding="utf-8") as f:
            data = json.load(f)
        assert len(data["runs"]) == 1
        assert data["runs"][0]["run_id"] == "abc123"

    def test_appends_to_existing_history(self, tmp_path, monkeypatch):
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        # Seed with an existing run (use recent dates relative to now)
        recent = now_mountain().replace(hour=12, minute=0, second=0, microsecond=0)
        yesterday = (recent - timedelta(days=1)).isoformat()
        today = recent.isoformat()

        existing = {
            "runs": [
                {
                    "run_id": "old1",
                    "run_type": "web_update",
                    "end_time": yesterday,
                }
            ]
        }
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(existing, f)

        report = RunReport(
            run_id="new1",
            run_type="email",
            end_time=today,
        )

        upload_status_report(report)

        with open(status_file, encoding="utf-8") as f:
            data = json.load(f)
        assert len(data["runs"]) == 2
        assert data["runs"][0]["run_id"] == "old1"
        assert data["runs"][1]["run_id"] == "new1"

    def test_trims_entries_older_than_history_days(self, tmp_path, monkeypatch):
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        # Seed with a very old run that should be trimmed
        existing = {
            "runs": [
                {
                    "run_id": "ancient",
                    "run_type": "email",
                    "end_time": "2020-01-01T08:00:00",
                }
            ]
        }
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(existing, f)

        report = RunReport(
            run_id="current",
            run_type="email",
            end_time=now_mountain().isoformat(),
        )

        upload_status_report(report)

        with open(status_file, encoding="utf-8") as f:
            data = json.load(f)
        # Old entry trimmed, only current remains
        assert len(data["runs"]) == 1
        assert data["runs"][0]["run_id"] == "current"

    def test_handles_corrupted_status_file(self, tmp_path, monkeypatch):
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        # Write corrupt JSON
        with open(status_file, "w", encoding="utf-8") as f:
            f.write("{bad json")

        report = RunReport(
            run_id="fresh", run_type="web_update", end_time=now_mountain().isoformat()
        )

        upload_status_report(report)

        with open(status_file, encoding="utf-8") as f:
            data = json.load(f)
        assert len(data["runs"]) == 1
        assert data["runs"][0]["run_id"] == "fresh"

    def test_no_tmp_file_left_behind(self, tmp_path, monkeypatch):
        """The atomic-write temp file must be renamed away."""
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        report = RunReport(
            run_id="r1", run_type="email", end_time=now_mountain().isoformat()
        )
        upload_status_report(report)

        assert not os.path.exists(status_file + ".tmp")

    @_unix_only
    def test_lock_released_after_write(self, tmp_path, monkeypatch):
        """The status lock must be free once upload_status_report returns."""
        import fcntl

        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        report = RunReport(
            run_id="r1", run_type="email", end_time=now_mountain().isoformat()
        )
        upload_status_report(report)

        # We can immediately take the lock ourselves without blocking
        fd = os.open(status_file + ".lock", os.O_CREAT | os.O_WRONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @_unix_only
    def test_concurrent_writers_do_not_lose_entries(self, tmp_path, monkeypatch):
        """Overlapping email and web_update writers must both keep their entries.

        This is the duplicate-email regression: an unlocked read-modify-write
        let the web_update run clobber the email run's success entry, which
        made retry_check re-send the email.
        """
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        end_time = now_mountain().isoformat()
        n_per_thread = 10

        def write_reports(run_type):
            for i in range(n_per_thread):
                upload_status_report(
                    RunReport(
                        run_id=f"{run_type}-{i}",
                        run_type=run_type,
                        end_time=end_time,
                    )
                )

        threads = [
            threading.Thread(target=write_reports, args=("email",)),
            threading.Thread(target=write_reports, args=("web_update",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        with open(status_file, encoding="utf-8") as f:
            data = json.load(f)
        run_ids = {r["run_id"] for r in data["runs"]}
        assert len(run_ids) == 2 * n_per_thread


class TestCompleteRun:
    """Tests for the shared complete_run teardown helper."""

    def test_returns_finalized_report(self):
        start_run("web_update")
        report = complete_run("development")
        assert report.overall_status == "success"

    def test_failed_flag_forces_failure(self):
        start_run("web_update")
        report = complete_run("development", failed=True)
        assert report.overall_status == "failure"

    def test_decorate_runs_before_finalize(self):
        start_run("email")

        def decorate(report):
            report.subscriber_count = 42
            report.email_delivery = {"sent": 40, "failed": 2}

        report = complete_run("development", decorate=decorate)
        assert report.subscriber_count == 42
        # finalize_status saw the delivery data decorate added
        assert report.overall_status == "partial"

    def test_writes_status_file_only_in_production(self, tmp_path, monkeypatch):
        status_file = str(tmp_path / "status.json")
        monkeypatch.setattr("shared.run_report.STATUS_FILE", status_file)

        start_run("web_update")
        complete_run("development")
        assert not os.path.exists(status_file)

        complete_run("production")
        assert os.path.exists(status_file)
