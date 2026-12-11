import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ups_monitor.battery_estimation import BATTERY_ESTIMATE_METHOD
from ups_monitor.core import DEFAULT_POLICY, PolicyEngine, Store, iso_utc, load_saved_policy, migrate_saved_policy, validate_policy


class Clock:
    def __init__(self):
        self.seconds = 0
        self.epoch = datetime(2026, 10, 17, tzinfo=timezone.utc)

    def monotonic(self):
        return self.seconds

    def utc(self):
        return self.epoch + timedelta(seconds=self.seconds)

    def step(self, seconds):
        self.seconds += seconds


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.actions = []
        self.events = []
        self.engine = PolicyEngine(
            {"enabled": True, "countdown_seconds": 10},
            self.actions.append, clock=self.clock.monotonic, utc_clock=self.clock.utc,
            event_callback=lambda *event: self.events.append(event))

    def sample(self, **changes):
        return {"timestamp": iso_utc(self.clock.utc()), "on_battery": True,
                "low_battery": False, "battery_percent": 80, "runtime_seconds": None, **changes}

    def advance(self, seconds, **changes):
        for _ in range(seconds):
            self.clock.step(1)
            self.engine.evaluate(self.sample(**changes))

    def test_power_cut_immediately_starts_the_only_countdown_and_fires_once(self):
        self.assertEqual(self.engine.evaluate(self.sample())["state"], "countdown")
        self.assertEqual(self.engine.status()["countdown_remaining"], 10)
        self.advance(9)
        self.assertEqual(self.actions, [])
        self.advance(10)
        self.assertEqual(self.actions, ["shutdown"])

    def test_policy_change_explains_why_it_is_waiting_without_raw_state_message(self):
        self.engine.evaluate(self.sample())
        self.assertEqual(self.engine.status()["state"], "countdown")
        updated = {**self.engine.policy, "countdown_seconds": 20}
        status = self.engine.update_policy(updated)
        self.assertEqual(status["state"], "unknown")
        self.assertIn("Esperando una lectura válida", status["reason"])
        self.assertEqual(self.events[-1][0], "policy_unknown")
        self.assertEqual(self.events[-1][1], status["reason"])
        self.assertEqual(status["countdown_remaining"], None)
        self.assertEqual(self.actions, [])
        self.engine.update_policy({**updated, "enabled": False})
        self.assertEqual(self.events[-1][1], "Protección automática desactivada.")

    def test_restored_power_cancels(self):
        self.engine.evaluate(self.sample())
        self.advance(5, on_battery=False)
        self.advance(20, on_battery=False)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.engine.status()["state"], "online")

    def test_manual_cancel_survives_unknown_until_power_restored(self):
        self.engine.evaluate(self.sample())
        self.engine.cancel()
        self.engine.evaluate(None)
        self.advance(30, low_battery=True)
        self.assertEqual(self.actions, [])
        self.assertTrue(self.engine.status()["suppressed"])
        self.engine.evaluate(self.sample(on_battery=False))
        self.engine.evaluate(self.sample(low_battery=True))
        self.advance(10, low_battery=True)
        self.assertEqual(self.actions, ["shutdown"])

    def test_disconnect_cancels_and_resets_continuity(self):
        self.engine.evaluate(self.sample())
        self.advance(9)
        self.engine.evaluate(self.sample(connected=False))
        self.clock.step(1)
        self.engine.evaluate(self.sample())
        self.assertEqual(self.actions, [])
        self.assertEqual(self.engine.status()["on_battery_seconds"], 0)

    def test_stale_future_and_unknown_samples_never_act(self):
        for sample in [None, self.sample(on_battery=None), self.sample(on_battery="true"),
                       self.sample(timestamp=iso_utc(self.clock.utc() - timedelta(seconds=30))),
                       self.sample(timestamp=iso_utc(self.clock.utc() + timedelta(seconds=60)))]:
            self.engine.evaluate(sample)
            self.clock.step(40)
            self.engine.evaluate(sample)
        self.assertEqual(self.actions, [])

    def test_long_polling_gap_restarts_countdown(self):
        self.engine.evaluate(self.sample())
        self.clock.step(20)
        self.engine.evaluate(self.sample())
        self.assertEqual(self.actions, [])
        self.assertEqual(self.engine.status()["countdown_remaining"], 10)

    def test_first_battery_sample_starts_now(self):
        self.clock.step(10000)
        self.engine.evaluate(self.sample())
        self.assertEqual(self.engine.status()["on_battery_seconds"], 0)
        self.assertEqual(self.engine.status()["state"], "countdown")
        self.assertEqual(self.engine.status()["countdown_remaining"], 10)

    def test_only_real_battery_evidence_allows_low_threshold(self):
        self.engine.evaluate(self.sample(on_battery=False, battery_percent=1, low_battery=True))
        self.advance(50, on_battery=False, battery_percent=1, low_battery=True)
        self.assertEqual(self.actions, [])

    def test_default_disabled_and_strict_validation(self):
        self.assertFalse(DEFAULT_POLICY["enabled"])
        self.assertEqual(DEFAULT_POLICY["countdown_seconds"], 15)
        self.assertEqual(DEFAULT_POLICY["ups_poweroff_delay_seconds"], 180)
        self.assertNotIn("on_battery_seconds", DEFAULT_POLICY)
        for bad in [{"enabled": "false"}, {"on_battery_seconds": 0}, {"action": "restart"},
                    {"countdown_seconds": 0}, {"extra": 1}, {"battery_percent": 2}]:
            with self.assertRaises(ValueError):
                validate_policy(bad)

    def test_ups_delay_accepts_only_supported_whole_minutes_and_preserves_legacy_settings(self):
        for minutes in range(1, 10):
            with self.subTest(minutes=minutes):
                self.assertEqual(validate_policy({"ups_poweroff_delay_seconds": minutes * 60})[
                    "ups_poweroff_delay_seconds"], minutes * 60)
        for value in (0, 59, 61, 599, 600, True, None, "180", 180.0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_policy({"ups_poweroff_delay_seconds": value})
        legacy = {key: value for key, value in DEFAULT_POLICY.items() if key != "ups_poweroff_delay_seconds"}
        legacy.update(countdown_seconds=30, action="hibernate", enabled=True)
        migrated = validate_policy(legacy)
        self.assertEqual(migrated["ups_poweroff_delay_seconds"], 180)
        for key, value in legacy.items():
            self.assertEqual(migrated[key], value)

    def test_countdown_accepts_ten_to_one_hundred_twenty_seconds_without_coercion(self):
        for value in (10, 11, 30, 120):
            with self.subTest(value=value):
                self.assertEqual(validate_policy({"countdown_seconds": value})["countdown_seconds"], value)
        for value in (9, 121, 3600, 10.0, "10", True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "entero entre 10 y 120"):
                validate_policy({"countdown_seconds": value})

    def test_disable_and_reenable_resets_manual_cancel(self):
        self.engine.evaluate(self.sample())
        self.engine.cancel()
        self.engine.update_policy({"enabled": False})
        self.engine.update_policy({"enabled": True, "countdown_seconds": 10})
        self.engine.evaluate(self.sample(low_battery=True))
        self.advance(10, low_battery=True)
        self.assertEqual(self.actions, ["shutdown"])

    def test_transition_events_do_not_repeat(self):
        self.engine.evaluate(self.sample())
        self.advance(5)
        self.assertEqual(len(self.events), 1)

    def test_action_failure_does_not_retry_repeatedly(self):
        def failing(action):
            self.actions.append(action)
            raise RuntimeError("blocked")
        self.engine._action_callback = failing
        self.engine.evaluate(self.sample(low_battery=True))
        self.advance(30, low_battery=True)
        self.assertEqual(self.actions, ["shutdown"])
        self.assertEqual(self.engine.status()["state"], "action_failed")

    def test_known_estimate_accelerates_without_rewriting_reported_telemetry(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120})
        changes = {"battery_percent": None, "battery_percent_estimate": 20,
                   "battery_estimate_method": BATTERY_ESTIMATE_METHOD}
        original = self.sample(**changes)
        status = self.engine.evaluate(original)
        self.assertEqual(status["countdown_remaining"], 10)
        self.assertEqual(status["configured_countdown_seconds"], 120)
        self.assertEqual(status["effective_countdown_seconds"], 10)
        self.assertEqual(status["emergency"]["source"], "estimated_percentage")
        self.assertIn("estimado", status["reason"])
        self.assertIsNone(original["battery_percent"])
        self.assertIs(original["low_battery"], False)
        self.advance(9, **changes)
        self.assertEqual(self.actions, [])
        self.advance(10, **changes)
        self.assertEqual(self.actions, ["shutdown"])

    def test_unknown_estimate_never_accelerates_normal_countdown(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120})
        changes = {"battery_percent": None, "battery_percent_estimate": 0,
                   "battery_estimate_method": "unrecognized-estimator"}
        status = self.engine.evaluate(self.sample(**changes))
        self.assertFalse(status["emergency"]["active"])
        self.assertEqual(status["countdown_remaining"], 120)
        self.advance(10, **changes)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.engine.status()["countdown_remaining"], 110)

    def test_reported_percentage_overrides_a_contradictory_known_estimate(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120})
        status = self.engine.evaluate(self.sample(battery_percent=80,
            battery_percent_estimate=1, battery_estimate_method=BATTERY_ESTIMATE_METHOD))
        self.assertFalse(status["emergency"]["active"])
        self.assertEqual(status["countdown_remaining"], 120)
        status = self.engine.evaluate(self.sample(battery_percent=5,
            battery_percent_estimate=100, battery_estimate_method=BATTERY_ESTIMATE_METHOD))
        self.assertEqual(status["countdown_remaining"], 10)
        self.assertEqual(status["emergency"]["source"], "reported_percentage")
        self.assertEqual(status["emergency"]["percent"], 5)

    def test_percentage_emergency_mid_countdown_preserves_total_elapsed_evidence(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120})
        self.engine.evaluate(self.sample())
        self.advance(30)
        status = self.engine.evaluate(self.sample(battery_percent=20))
        self.assertEqual(status["countdown_remaining"], 10)
        self.assertEqual(status["effective_countdown_seconds"], 40)
        self.assertEqual(status["configured_countdown_seconds"], 120)
        self.advance(9)
        self.assertEqual(self.actions, [])
        self.advance(1)
        self.assertEqual(self.actions, ["shutdown"])
        self.assertEqual(self.engine.status()["effective_countdown_seconds"], 40)

    def test_percentage_emergency_does_not_extend_an_earlier_deadline(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 15})
        self.engine.evaluate(self.sample())
        self.advance(10)
        status = self.engine.evaluate(self.sample(battery_percent=20))
        self.assertEqual(status["countdown_remaining"], 5)
        self.assertEqual(status["effective_countdown_seconds"], 15)
        self.advance(5)
        self.assertEqual(self.actions, ["shutdown"])

    def test_zero_percentage_threshold_disables_percentage_acceleration_only(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120, "low_battery_percent": 0})
        for changes in ({"battery_percent": 0}, {"battery_percent": None, "battery_percent_estimate": 0,
                         "battery_estimate_method": BATTERY_ESTIMATE_METHOD}):
            with self.subTest(changes=changes):
                status = self.engine.evaluate(self.sample(**changes))
                self.assertFalse(status["emergency"]["active"])
                self.assertEqual(status["countdown_remaining"], 120)
                self.assertEqual(self.actions, [])
        status = self.engine.evaluate(self.sample(low_battery=True))
        self.assertEqual(self.actions, ["shutdown"])
        self.assertTrue(status["emergency"]["immediate"])
        self.assertEqual(status["emergency"]["source"], "ups_critical_alarm")

    def test_hardware_critical_alarm_acts_immediately_and_only_once(self):
        self.engine.update_policy({"enabled": True, "countdown_seconds": 120})
        status = self.engine.evaluate(self.sample(low_battery=True, battery_percent=100))
        self.assertEqual(self.actions, ["shutdown"])
        self.assertEqual(status["state"], "action_started")
        self.assertTrue(status["emergency"]["immediate"])
        self.assertEqual(status["effective_countdown_seconds"], 0)
        self.advance(30, low_battery=True)
        self.assertEqual(self.actions, ["shutdown"])

    def test_fired_action_state_restores_after_telemetry_gap_on_battery_without_refiring(self):
        for should_fail, expected_state, expected_reason in (
            (False, "action_started", "Ejecutando shutdown"),
            (True, "action_failed", "Windows rejected"),
        ):
            with self.subTest(should_fail=should_fail):
                actions, events = [], []
                def callback(action):
                    actions.append(action)
                    if should_fail:
                        raise RuntimeError("Windows rejected")
                engine = PolicyEngine({"enabled": True, "countdown_seconds": 10}, callback,
                                      clock=self.clock.monotonic, utc_clock=self.clock.utc,
                                      event_callback=lambda *event: events.append(event))
                engine.evaluate(self.sample(low_battery=True))
                self.assertEqual(actions, ["shutdown"])
                self.assertEqual(engine.status()["state"], expected_state)
                before_events = len(events)
                # Suspend/resume or transient USB loss transitions to unknown while missing.
                self.assertEqual(engine.evaluate(None)["state"], "unknown")
                # Returning fresh battery telemetry restores the terminal state without re-firing or duplicating events.
                self.clock.step(1)
                restored = engine.evaluate(self.sample())
                self.assertEqual(restored["state"], expected_state)
                self.assertEqual(restored["reason"], expected_reason)
                self.assertEqual(actions, ["shutdown"])
                self.assertEqual([e[0] for e in events[before_events:]], ["policy_unknown"])
                # Mains restoration clears fired state so a future outage acts normally.
                self.clock.step(1)
                self.assertEqual(engine.evaluate(self.sample(on_battery=False))["state"], "online")
                self.clock.step(1)
                self.assertEqual(engine.evaluate(self.sample(low_battery=True))["state"], expected_state)
                self.assertEqual(actions, ["shutdown", "shutdown"])


class StoreTests(unittest.TestCase):
    def test_saved_timer_migration_preserves_total_and_independent_ups_delay(self):
        for wait, countdown, total in ((0, 30, 30), (30, 30, 60), (90, 30, 120)):
            with self.subTest(wait=wait, countdown=countdown):
                original = {**DEFAULT_POLICY, "enabled": True, "action": "hibernate", "ups_poweroff": True,
                            "on_battery_seconds": wait, "countdown_seconds": countdown,
                            "ups_poweroff_delay_seconds": 540}
                policy, migration = migrate_saved_policy(original)
                self.assertEqual(policy["countdown_seconds"], total)
                self.assertTrue(policy["enabled"])
                self.assertTrue(policy["ups_poweroff"])
                self.assertEqual(policy["ups_poweroff_delay_seconds"], 540)
                self.assertEqual(policy["action"], "hibernate")
                self.assertNotIn("on_battery_seconds", policy)
                self.assertFalse(migration["requires_review"])
                self.assertEqual(original["on_battery_seconds"], wait)

    def test_saved_timer_outside_new_range_requires_review_without_enabling_earlier_action(self):
        for previous in ({"on_battery_seconds": 300, "countdown_seconds": 30},
                         {"countdown_seconds": 3600}):
            with self.subTest(previous=previous):
                policy, migration = migrate_saved_policy({**DEFAULT_POLICY, "enabled": True, **previous})
                self.assertFalse(policy["enabled"])
                self.assertEqual(policy["countdown_seconds"], 120)
                self.assertTrue(migration["requires_review"])
                self.assertGreater(migration["previous_total_seconds"], 120)

    def test_saved_timer_migration_never_coerces_invalid_settings(self):
        for previous in ({"on_battery_seconds": True}, {"on_battery_seconds": -1},
                         {"on_battery_seconds": 86401}, {"countdown_seconds": "30"},
                         {"countdown_seconds": 3601}, {"on_battery_seconds": 300, "enabled": "true"}):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                migrate_saved_policy({**DEFAULT_POLICY, **previous})

    def test_saved_timer_migration_backs_up_original_and_is_idempotent(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        original = {**DEFAULT_POLICY, "enabled": True, "on_battery_seconds": 30, "countdown_seconds": 30}
        store.set_setting("policy", original)
        policy = load_saved_policy(store)
        self.assertEqual(policy["countdown_seconds"], 60)
        backup = store.get_setting("policy_migration_backup")
        self.assertEqual(backup["policy"], original)
        self.assertEqual(load_saved_policy(store), policy)
        self.assertEqual(store.get_setting("policy_migration_backup"), backup)
        self.assertIsNone(store.get_setting("policy_migration_review"))

    def test_derived_battery_percentage_requires_valid_provenance_and_keeps_real_data(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        for percent, method in ((0, "pmv-v1"), (100, "m" * 80), (43.75, "pmv-v1")):
            with self.subTest(percent=percent, method=method):
                stored = store.add_sample({"timestamp": iso_utc(), "battery_percent": 80,
                                           "low_battery": False, "battery_percent_estimate": percent,
                                           "battery_estimate_method": method})
                self.assertEqual(stored["battery_percent_estimate"], percent)
                self.assertEqual(stored["battery_estimate_method"], method)
                self.assertEqual(stored["battery_percent"], 80)
                self.assertIs(stored["low_battery"], False)
        self.assertEqual([row["battery_percent_estimate"] for row in store.history()], [0, 100, 43.75])
        self.assertEqual([row["battery_estimate_method"] for row in store.iter_samples()],
                         ["pmv-v1", "m" * 80, "pmv-v1"])

    def test_invalid_or_absent_battery_estimate_does_not_discard_valid_telemetry(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        invalid = ((None, None), (50, None), (None, "pmv-v1"), (False, "pmv-v1"),
                   (float("nan"), "pmv-v1"), (float("inf"), "pmv-v1"),
                   (-0.01, "pmv-v1"), (100.01, "pmv-v1"), (10 ** 1000, "pmv-v1"),
                   ("50", "pmv-v1"), (50, ""), (50, "   "), (50, "m" * 81), (50, 1))
        for percent, method in invalid:
            with self.subTest(percent=percent, method=method):
                stored = store.add_sample({"timestamp": iso_utc(), "battery_voltage": 27.4,
                                           "battery_percent_estimate": percent,
                                           "battery_estimate_method": method})
                self.assertIsNone(stored["battery_percent_estimate"])
                self.assertIsNone(stored["battery_estimate_method"])
                self.assertEqual(stored["battery_voltage"], 27.4)
                json.dumps(stored, allow_nan=False)

    def test_legacy_json_history_remains_unchanged_without_estimate_backfill(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        stamp = iso_utc()
        legacy = {"timestamp": stamp, "battery_voltage": 27.4, "battery_percent": None}
        payload = json.dumps(legacy)
        with store._db:
            store._db.execute("INSERT INTO samples(ts,timestamp,payload) VALUES(?,?,?)",
                              (datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp(), stamp, payload))
        self.assertEqual(list(store.iter_samples()), [legacy])
        history = store.history()[0]
        self.assertEqual(history, {**legacy, "gap_before": False})
        self.assertEqual(store._db.execute("SELECT payload FROM samples").fetchone()[0], payload)

    def test_persistence_bounded_history_events_and_export(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            path = Path(directory) / "data.sqlite"
            store = Store(path)
            store.set_setting("policy", DEFAULT_POLICY)
            for i in range(20):
                store.add_sample({"timestamp": iso_utc(), "input_voltage": i})
            store.add_event("online", "Red disponible", {"severity": "info"})
            self.assertEqual(len(store.history(max_points=3)), 3)
            self.assertEqual(len(list(store.iter_samples())), 20)
            store.close()
            store = Store(path)
            self.assertEqual(store.get_setting("policy"), DEFAULT_POLICY)
            self.assertEqual(store.events()[0]["kind"], "online")
            store.close()

    def test_concurrent_writes(self):
        store = Store(":memory:")
        errors = []
        def writer():
            try:
                for _ in range(20):
                    store.add_sample({"timestamp": iso_utc(), "on_battery": False})
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=writer) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(store.history()), 80)
        store.close()


if __name__ == "__main__":
    unittest.main()
