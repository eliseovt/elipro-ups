"""Recovery uses controlled clocks, fake USB, and recorded Windows event shapes."""
from datetime import datetime, timedelta, timezone
import subprocess
import unittest
from unittest.mock import Mock, patch

from tests import test_ups_sequence_integration as fixtures
from ups_monitor.core import iso_utc
from ups_monitor.ups_power import UpsPowerCoordinator
from ups_monitor.windows_hibernation import HibernationHistory, _matching_resume


class HibernationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ObservedSequenceIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.monitor = self.fixture.monitor
        self.monitor.set_policy({**self.fixture.policy, "ups_poweroff_delay_seconds": 60})
        self.now = datetime.now(timezone.utc) - timedelta(seconds=8)
        self.submitted = self.now - timedelta(hours=8)
        self.resume = (self.submitted + timedelta(milliseconds=20), self.now - timedelta(seconds=20))
        self.monitor._hibernation_history = Mock()
        self.monitor._hibernation_history.poll.return_value = self.resume
        self.fixture.action.side_effect = lambda action: self.monitor.handle_power_event("suspend")
        with patch("ups_monitor.ups_power._stamp", return_value=iso_utc(self.submitted)):
            for _ in range(6):
                self.fixture.advance()
        self.monitor.snapshot()
        self.monitor.handle_power_event("resume")
        self.fixture.tick += 100
        self.monitor.snapshot()
        self.fixture.usb.submit_shutdown.assert_called_once_with(60)
        self.fixture.action.assert_called_once_with("hibernate")
        self.fixture.action.side_effect = None
        self.journal = self.monitor.ups_power._journal
        self.original = self.journal.load()
        self.assertEqual(self.original["state"], "uncertain")
        self.assertTrue(self.original["submission_complete"])

    def restart(self):
        self.fixture.tick = 5
        self.monitor.ups_power = UpsPowerCoordinator(
            self.journal.path, validated_profiles=self.fixture.coordinator._profiles,
            transport_factory=Mock(return_value=self.fixture.usb), clock=lambda: self.fixture.tick)

    def mains(self, seconds, **changes):
        self.fixture.tick += 2
        reading = self.fixture.sample(False, timestamp=iso_utc(self.now + timedelta(seconds=seconds)))
        self.monitor._process_sample({**reading, **changes})
        return self.monitor.ups_power.status()

    def test_completed_hibernation_only_rearms_for_a_new_outage(self):
        self.assertEqual(self.mains(0)["state"], "review_required")
        result = self.mains(2)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["review_source"], "automatic_after_hibernation")
        self.assertFalse(result["physical_confirmation"])
        self.assertEqual(result["confirmation"], "unconfirmed")
        self.assertEqual(self.journal.load()["operation_id"], self.original["operation_id"])
        self.assertTrue(self.monitor.ups_power_status()["available"])
        self.mains(4)
        reviews = [e for e in self.fixture.store.events() if e["kind"] == "ups_poweroff_reviewed"]
        self.assertEqual(len(reviews), 1)
        self.assertFalse(reviews[0]["data"]["physical_confirmation"])
        self.fixture.usb.submit_shutdown.assert_called_once()
        self.fixture.usb.cancel_shutdown.assert_not_called()
        self.fixture.action.assert_called_once()
        for _ in range(5):
            self.fixture.advance()
        self.fixture.usb.submit_shutdown.assert_called_once()
        self.fixture.advance()
        self.assertEqual(self.fixture.usb.submit_shutdown.call_count, 2)
        self.assertEqual(self.fixture.action.call_count, 2)
        self.assertNotEqual(self.monitor.ups_power.status()["operation_id"], self.original["operation_id"])

    def test_prior_service_journal_recovers_without_adopting_or_replaying_the_command(self):
        self.restart()
        self.assertEqual(self.mains(0)["state"], "review_required")
        self.assertFalse(self.monitor.ups_power_status()["can_review"])
        self.assertEqual(self.mains(0)["state"], "review_required")
        self.assertEqual(self.mains(2)["state"], "completed")
        self.monitor.ups_power._transport_factory.assert_not_called()
        self.restart()
        self.assertEqual(self.mains(4)["state"], "completed")
        self.fixture.usb.submit_shutdown.assert_called_once()
        self.fixture.usb.cancel_shutdown.assert_not_called()
        self.fixture.action.assert_called_once()

    def test_short_sleep_and_restarted_monotonic_clock_do_not_bypass_delay_and_margin(self):
        self.restart()
        self.monitor._hibernation_history.poll.return_value = (self.submitted, self.submitted + timedelta(seconds=20))
        self.mains(0)
        self.assertEqual(self.mains(2)["state"], "review_required")
        self.fixture.tick += 64
        self.assertEqual(self.mains(4)["state"], "review_required")
        self.assertEqual(self.mains(6)["state"], "completed")

    def test_early_return_waits_for_the_original_timer_even_with_healthy_mains(self):
        sent = self.now - timedelta(seconds=87)
        self.journal.write({**self.original, "created_at": iso_utc(sent), "submitted_at": iso_utc(sent)})
        self.restart()
        self.monitor._hibernation_history.poll.return_value = (sent, self.now - timedelta(seconds=1))
        self.assertEqual(self.mains(0)["state"], "review_required")
        self.assertEqual(self.mains(2)["state"], "review_required")
        self.monitor._hibernation_history.poll.assert_not_called()
        self.assertEqual(self.mains(4)["state"], "review_required")
        self.assertEqual(self.mains(6)["state"], "completed")

    def test_status_polling_and_blocked_power_modes_cannot_retire_a_timer(self):
        self.monitor.snapshot()
        self.monitor.snapshot()
        self.monitor.dry_run = True
        self.mains(0)
        self.mains(2)
        self.monitor.dry_run = False
        self.monitor.allow_ups_poweroff = False
        self.mains(4)
        self.assertEqual(self.mains(6)["state"], "review_required")
        self.monitor._hibernation_history.poll.assert_not_called()
        self.assertEqual(self.journal.load(), self.original)

    def test_uncorroborated_or_unrelated_sleep_cannot_release_an_old_operation(self):
        for resume in (None, (self.submitted - timedelta(seconds=10), self.resume[1]),
                       (self.submitted + timedelta(minutes=5), self.resume[1]),
                       (self.submitted, self.now + timedelta(days=1))):
            with self.subTest(resume=resume):
                self.monitor._hibernation_history.poll.return_value = resume
                self.mains(0)
                self.assertEqual(self.mains(2)["state"], "review_required")
        self.assertEqual(self.journal.load(), self.original)

    def test_partial_cancelled_foreign_or_malformed_operations_stay_blocked(self):
        for changes in ({"submission_complete": False}, {"cancel_attempted": True}, {"action": "shutdown"},
                        {"device_fingerprint": "0" * 64}, {"profile_id": "other"}, {"submitted_at": "bad"},
                        {"sequence_evidence": {}}, {"interrupted": False}, {"windows_callback_failed": True},
                        {"state": "arming"}, {"owner": "other"}, {"restart_behavior_verified": False}):
            with self.subTest(changes=changes):
                self.journal.write({**self.original, **changes})
                self.restart()
                self.mains(0)
                self.assertEqual(self.mains(2)["state"], "review_required")
        self.fixture.usb.cancel_shutdown.assert_not_called()
        self.fixture.usb.submit_shutdown.assert_called_once()

    def test_recovery_requires_consecutive_healthy_samples_from_the_same_unit(self):
        for bad in ({"on_battery": True, "raw_status": "Battery mode", "raw_flags": {"status_hex": "89"}},
                    {"low_battery": True}, {"fault": True}, {"output_voltage": 0}, {"raw_flags": {}},
                    {"raw_flags": {"status_hex": "0B"}}, {"raw_flags": {"status_hex": "0D"}},
                    {"timestamp": "2000-01-01T00:00:00Z"}):
            with self.subTest(bad=bad):
                self.restart()
                self.mains(0)
                self.mains(1, **bad)
                self.assertEqual(self.mains(2)["state"], "review_required")
        self.monitor.adapter.device_identity = {**self.fixture.device, "path": self.fixture.device["path"] + "-other"}
        self.assertEqual(self.mains(4)["state"], "review_required")
        self.fixture.usb.cancel_shutdown.assert_not_called()

    def test_failed_journal_commit_keeps_block_and_retries_only_metadata(self):
        self.mains(0)
        with patch.object(self.journal, "write", side_effect=OSError("disk")):
            self.assertEqual(self.mains(2)["state"], "review_required")
        self.assertEqual(self.journal.load(), self.original)
        self.assertEqual(self.mains(4)["state"], "review_required")
        self.assertEqual(self.mains(6)["state"], "completed")
        self.fixture.usb.submit_shutdown.assert_called_once()
        self.fixture.usb.cancel_shutdown.assert_not_called()


class HibernationHistoryTests(unittest.TestCase):
    submitted = datetime(2026, 1, 1, tzinfo=timezone.utc)
    xml = """<Events><Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System><Provider Name="Microsoft-Windows-Power-Troubleshooter"/><EventID>1</EventID></System>
        <EventData><Data Name="SleepTime">2026-01-01T00:00:00.0191234Z</Data>
        <Data Name="WakeTime">2026-01-01T02:00:00.0191000Z</Data>
        <Data Name="EffectiveState">5</Data><Data Name="HiberPagesWritten">2000</Data>
        <Data Name="HiberReadDuration">1500</Data></EventData></Event></Events>"""

    def test_only_matching_windows_hibernation_with_written_and_read_image_counts(self):
        sleep, wake = _matching_resume(self.xml, self.submitted)
        self.assertEqual(sleep.microsecond, 19123)
        self.assertEqual(wake.hour, 2)
        for old, new in (("Troubleshooter", "Other"), (">5<", ">4<"), (">2000<", ">0<"),
                         (">1500<", ">0<"), ("00:00:00.", "00:00:31."), ("02:00:00.", "invalid")):
            with self.subTest(old=old):
                self.assertIsNone(_matching_resume(self.xml.replace(old, new), self.submitted))

    def test_lookup_is_asynchronous_bounded_and_cannot_reuse_another_operations_result(self):
        history = HibernationHistory()
        response = Mock(stdout=self.xml.encode("utf-16"))
        with patch("ups_monitor.windows_hibernation.subprocess.run",
                   side_effect=[response, subprocess.TimeoutExpired("wevtutil", 5)]) as run:
            self.assertIsNone(history.poll(self.submitted))
            history._worker.join(2)
            self.assertIsNotNone(history.poll(self.submitted))
            later = self.submitted + timedelta(days=1)
            self.assertIsNone(history.poll(later))
            history._worker.join(2)
            self.assertIsNone(history.poll(later))
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.kwargs["timeout"], 5)
