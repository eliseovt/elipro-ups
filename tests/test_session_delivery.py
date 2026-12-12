"""Session-zero delivery without a real desktop, service, USB or OS action."""
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
import unittest
from unittest.mock import MagicMock, Mock, patch

from ups_monitor.alerts import AlertManager
from ups_monitor.core import Store
from ups_monitor import session_agent
from ups_monitor.server import Handler, Monitor
from ups_monitor.session_agent import Agent, LocalClient
from ups_monitor.session_broker import SessionBroker
from ups_monitor.windows_notifications import DEFAULT_EXIT_LABEL, DEFAULT_EXIT_MESSAGE, WindowsNotifier


CLIENT = "a" * 32


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=10)
        self.broker = SessionBroker(clock=self.clock)
        self.broker.start()

    def poll(self, client=CLIENT, cursor=None, ready=True):
        return self.broker.poll({"client_id": client, "after": cursor,
                                 "delivery": {"ready": ready, "last_error": None}})

    def test_no_session_does_not_pretend_windows_received_notice(self):
        self.assertFalse(self.broker.status()["ready"])
        self.assertFalse(self.broker.notify("Corte", "Batería"))
        self.assertIn("servicio sigue", self.broker.status()["last_error"])

    def test_each_session_receives_notice_once_without_stealing_other_session_delivery(self):
        initial = self.poll()
        self.poll("b" * 32)
        self.assertTrue(self.broker.notify("Corte", "En batería", severity="warning"))
        first = self.poll(cursor=initial["cursor"])
        second = self.poll("b" * 32, cursor=initial["cursor"])
        self.assertEqual(first["messages"], second["messages"])
        self.assertEqual(first["messages"][0]["title"], "Corte")
        self.assertEqual(self.poll(cursor=first["cursor"])["messages"], [])

    def test_new_client_never_replays_history_but_receives_current_critical_condition(self):
        self.poll()
        self.broker.sync_persistent({"battery_low": {"title": "Batería baja", "message": "Activa"}})
        self.broker.notify("Corte", "Antes de iniciar sesión")
        result = self.poll("b" * 32)
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["persistent"]["battery_low"]["message"], "Activa")

    def test_stale_notice_and_stale_heartbeat_expire_independently_of_new_reads(self):
        initial = self.poll()
        self.broker.notify("Corte", "Ya antiguo")
        self.clock.return_value = 21
        self.assertFalse(self.broker.status()["ready"])
        self.assertEqual(self.poll(cursor=initial["cursor"])["messages"], [])

    def test_recovered_persistent_condition_is_removed_before_queued_delivery(self):
        first = self.poll()
        self.broker.sync_persistent({"battery_low": {"title": "Baja", "message": "Activa"}})
        self.broker.notify("Baja", "Activa", persistent=True, key="battery_low")
        self.broker.sync_persistent({})
        result = self.poll(cursor=first["cursor"])
        self.assertEqual(result["persistent"], {})
        self.assertEqual(result["messages"], [])

    def test_broker_storage_and_agent_count_are_bounded(self):
        self.poll()
        for number in range(100):
            self.broker.notify("Corte", str(number))
        self.assertEqual(len(self.poll(cursor=0)["messages"]), 32)
        for number in range(31):
            self.poll(f"{number:032x}")
        with self.assertRaises(ValueError):
            self.poll("f" * 32)

    def test_malformed_or_command_shaped_inputs_are_rejected(self):
        for value in ({"command": "shutdown"}, {"client_id": CLIENT, "after": True, "delivery": {"ready": True}},
                      {"client_id": "../run", "after": 0, "delivery": {"ready": True}},
                      {"client_id": CLIENT, "after": 0, "delivery": {"ready": "yes"}}):
            with self.assertRaises(ValueError):
                self.broker.poll(value)

    def test_stop_discards_all_desktop_state(self):
        self.poll()
        self.broker.notify("X", "Y")
        self.broker.stop()
        stopped = self.poll()
        self.assertFalse(stopped["running"])
        self.assertFalse(stopped["exit_requested"])
        self.assertFalse(self.broker.status()["ready"])

    def test_exit_requested_notifies_active_agents_and_unblocks_wait_immediately(self):
        # No active clients -> wait_for_exit_ack returns immediately.
        self.broker.mark_exit_requested()
        started = time.monotonic()
        self.broker.wait_for_exit_ack(timeout=1.5)
        self.assertLess(time.monotonic() - started, 0.2)

        self.broker.start()
        self.poll(CLIENT)
        self.broker.mark_exit_requested()
        # Repeated mark_exit_requested does not re-add acknowledged clients.
        done = threading.Event()

        def waiter():
            self.broker.wait_for_exit_ack(timeout=1.5)
            done.set()

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        response = self.poll(CLIENT)
        self.assertFalse(response["running"])
        self.assertTrue(response["exit_requested"])
        self.broker.mark_exit_requested()
        self.assertTrue(done.wait(0.5))
        thread.join(0.5)

    def test_unconfirmed_retained_battery_low_percentage_downgrades_to_historical_warning(self):
        # Register receiver while locked so event is retained without immediate delivery.
        locked = self.broker.poll({"client_id": CLIENT, "after": None, "protocol": 2, "acks": [],
                                   "epoch": None, "session_state": "locked",
                                   "delivery": {"ready": True, "last_error": None}})
        self.broker.sync_persistent({"notice:1": {"title": "Batería baja (estimada)",
                                                  "message": "Carga estimada de 15 %.", "confirmed": False}})
        self.broker.sync_conditions({"battery_low_percentage": {
            "title": "Batería baja (estimada)", "message": "Activa 15 %", "confirmed": True}},
            power_state="battery", connection_state="connected")
        self.broker.publish_event(
            "battery_low_percentage", "Batería baja (estimada)",
            "Carga estimada de 15 % (umbral 20 %). Se prioriza la protección de Windows en un máximo de 10 segundos.",
            severity="critical", persistent=True, key="notice:1")
        # Conditions expire before the user unlocks the desktop.
        self.clock.return_value = 20
        unlocked = self.broker.poll({"client_id": CLIENT, "after": locked["cursor"], "protocol": 2, "acks": [],
                                     "epoch": locked["epoch"], "session_state": "active",
                                     "delivery": {"ready": True, "last_error": None}})
        self.assertEqual(len(unlocked["messages"]), 1)
        delivered = unlocked["messages"][0]
        self.assertEqual(delivered["title"], "Batería baja (estimada) · registro anterior")
        self.assertEqual(delivered["severity"], "warning")
        self.assertIn("ya no está confirmada activa", delivered["message"])
        self.assertNotIn("10 segundos", delivered["message"])
        persistent = unlocked["persistent"]["notice:1"]
        for field in ("title", "message", "priority", "severity", "sound", "confirmed"):
            self.assertEqual(persistent[field], delivered[field])

    def test_battery_percentage_loses_and_recovers_confirmation_without_losing_unread_notice(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        alerts = AlertManager(store, self.broker, clock=self.clock)
        alerts.start()
        self.addCleanup(alerts.stop)
        message = "Carga estimada de 15 %. Protección en 10 segundos."
        alerts.on_event("battery_low_percentage", message)
        notice_id = alerts.status()["pending"][0]["id"]
        key = f"notice:{notice_id}"
        self.assertEqual(self.poll()["persistent"][key]["severity"], "critical")

        self.clock.return_value += 3
        expired = self.poll()["persistent"][key]
        self.assertEqual((expired["severity"], expired["priority"]), ("warning", 1))
        self.assertFalse(expired["sound"])
        self.assertNotIn("10 segundos", expired["message"])
        self.assertEqual(alerts.status()["pending"][0]["message"], expired["message"])
        self.assertEqual(store.pending_notifications()[0]["message"], message)

        alerts.on_event("battery_low_percentage", message)
        renewed = self.poll()["persistent"][key]
        self.assertTrue(renewed["confirmed"])
        self.assertEqual((renewed["severity"], renewed["priority"]), ("critical", 2))
        self.assertNotIn("registro anterior", renewed["title"])
        alerts.update({}, "disconnected", None)
        self.assertEqual(self.poll()["persistent"][key]["title"].count("registro anterior"), 1)
        alerts.acknowledge([notice_id])
        self.assertNotIn(key, self.poll()["persistent"])

    def test_ready_agent_preserves_sound_popup_errors_and_delivery_timestamps(self):
        details = {"ready": True, "last_error": "Falló la ventana", "last_sound_error": "Sin sonido",
                   "popup_error": "Ventana de respaldo rechazada", "last_delivered_at": "2026-10-17T22:00:00Z",
                   "last_popup_shown_at": "2026-10-17T22:00:01Z"}
        self.broker.poll({"client_id": CLIENT, "after": None, "delivery": details})
        status = self.broker.status()
        self.assertTrue(status["ready"])
        for key, value in details.items():
            self.assertEqual(status[key], value)
        self.assertEqual(status["diagnostic_scope"], "most_recent_active_agent")
        self.clock.return_value = 21
        expired = self.broker.status()
        self.assertFalse(expired["ready"])
        self.assertIsNone(expired["last_sound_error"])
        self.assertIsNone(expired["last_popup_shown_at"])

    def test_multi_session_diagnostics_describe_latest_heartbeat_without_hiding_its_error(self):
        self.poll()
        self.clock.return_value = 11
        self.broker.poll({"client_id": "b" * 32, "after": None,
                          "delivery": {"ready": False, "last_error": "Sesión más reciente sin escritorio"}})
        status = self.broker.status()
        self.assertTrue(status["ready"])
        self.assertEqual(status["session_agents"], 2)
        self.assertEqual(status["last_error"], "Sesión más reciente sin escritorio")
        self.broker.poll({"client_id": CLIENT, "after": 0,
                          "delivery": {"ready": True, "last_sound_error": "Último heartbeat incluso con reloj igual"}})
        self.assertEqual(self.broker.status()["last_sound_error"], "Último heartbeat incluso con reloj igual")

    def test_diagnostic_fields_are_bounded_and_arbitrary_metadata_is_discarded(self):
        self.broker.poll({"client_id": CLIENT, "after": None,
                          "delivery": {"ready": True, "last_sound_error": "X" * 1000,
                                       "last_popup_shown_at": "Z" * 1000, "environment": {"PATH": "private"}}})
        status = self.broker.status()
        self.assertEqual(len(status["last_sound_error"]), 200)
        self.assertEqual(len(status["last_popup_shown_at"]), 80)
        self.assertNotIn("environment", status)
        self.assertNotIn("environment", self.broker._clients[CLIENT])
        with self.assertRaises(ValueError):
            self.broker.poll({"client_id": CLIENT, "after": 0,
                              "delivery": {"ready": True, "popup_error": {"command": "run"}}})


class AgentTests(unittest.TestCase):
    def test_agent_connects_and_delivers_only_broker_notices(self):
        client, notifier = Mock(), Mock()
        notifier.status.return_value = {"ready": True}
        client.poll.return_value = {"cursor": 7, "persistent": {"battery_low": {"title": "Baja", "message": "Activa"}},
                                    "messages": [{"title": "Corte", "message": "Batería", "severity": "warning", "sound": True}],
                                    "running": True}
        agent = Agent(client, notifier, session_state=lambda: "active")
        agent.step()
        client.connect.assert_called_once()
        self.assertEqual(agent.cursor, 7)
        notifier.sync_persistent.assert_called_once()
        notifier.notify.assert_called_once_with("Corte", "Batería", severity="warning", sound=True, persistent=False, key=None)
        agent.step()
        client.connect.assert_called_once()
        self.assertEqual(client.poll.call_args.args[1], 7)

    def test_cancel_failure_is_reported_without_claiming_success(self):
        client, notifier = Mock(), Mock()
        client.cancel.side_effect = OSError("unavailable")
        Agent(client, notifier).cancel()
        self.assertIn("No se pudo confirmar", notifier.notify.call_args.args[1])
        self.assertEqual(notifier.notify.call_args.kwargs["severity"], "warning")

    def test_agent_exit_waits_for_monitor_stop_before_closing_tray(self):
        client, notifier = Mock(), Mock()
        agent = Agent(client, notifier)
        def confirm_stop():
            self.assertFalse(agent.stop_event.is_set())
            return {"stopped": True}
        client.stop_monitor.side_effect = confirm_stop
        notifier.exit_callback()
        self.assertTrue(agent.stop_event.is_set())
        client.stop_monitor.assert_called_once_with()
        client.cancel.assert_not_called()
        notifier.notify.assert_not_called()
        notifier.exit_callback()
        client.stop_monitor.assert_called_once_with()

    def test_agent_exit_failure_preserves_tray_and_reports_reason(self):
        for error in (OSError("No hay conexión local"), ValueError("La prueba del UPS sigue pendiente")):
            with self.subTest(error=error):
                client, notifier = Mock(), Mock()
                client.stop_monitor.side_effect = error
                agent = Agent(client, notifier)
                notifier.exit_callback()
                self.assertFalse(agent.stop_event.is_set())
                self.assertIn(str(error), notifier.notify.call_args.args[1])
                self.assertEqual(notifier.notify.call_args.kwargs, {"severity": "warning", "sound": True})
                client.stop_monitor.side_effect = None
                client.stop_monitor.return_value = {"stopping": True}
                notifier.exit_callback()
                self.assertTrue(agent.stop_event.is_set())

    def test_agent_exit_warning_remains_available_after_service_loss(self):
        for session, expected_available in (("active", True), ("locked", False), ("unknown", False)):
            with self.subTest(session=session):
                client = Mock()
                client.stop_monitor.side_effect = OSError("No se confirmó el cierre")
                notifier = WindowsNotifier("http://127.0.0.1:8765")
                notifier._set_ready(True)
                agent = Agent(client, notifier, session_state=lambda: session)
                # A later failed poll invalidates broker delivery after the
                # one-time service-loss warning has already been reported.
                notifier.set_session_available(False)
                agent.exit()
                self.assertFalse(agent.stop_event.is_set())
                self.assertIs(notifier.status()["session_available"], expected_available)
                self.assertEqual(notifier._queue.qsize(), int(expected_available))
                if expected_available:
                    warning = notifier._queue.get_nowait()
                    self.assertIn("No se confirmó el cierre", warning[1])
                    self.assertEqual(warning[2], "warning")

    def test_installed_agent_uses_shared_exit_label_and_confirmation(self):
        notifier = WindowsNotifier("http://127.0.0.1:8765")
        kernel, ownership = Mock(), Mock()
        with patch.object(session_agent, "_WindowsOwnership", return_value=ownership), \
                patch.object(session_agent, "_kernel", return_value=kernel), \
                patch.object(session_agent, "WindowsNotifier", return_value=notifier) as constructor, \
                patch.object(session_agent, "Agent") as agent:
            self.assertEqual(session_agent.main([]), 0)
        constructor.assert_called_once_with("http://127.0.0.1:8765")
        self.assertEqual(notifier.exit_label, DEFAULT_EXIT_LABEL)
        self.assertEqual(notifier.exit_message, DEFAULT_EXIT_MESSAGE)
        agent.assert_called_once()
        ownership.close.assert_called_once()

    def test_installer_stop_remains_local_agent_only(self):
        with patch.object(session_agent, "stop_current_session", return_value=0) as stop, \
                patch.object(session_agent, "LocalClient") as client, \
                patch.object(session_agent, "WindowsNotifier") as notifier:
            self.assertEqual(session_agent.main(["--stop"]), 0)
        stop.assert_called_once_with()
        client.assert_not_called()
        notifier.assert_not_called()

    def test_client_stop_authenticates_and_posts_only_to_fixed_service_endpoint(self):
        client = LocalClient(8765)
        response = Mock()
        response.read.side_effect = [
            json.dumps({"csrf_token": "a" * 40, "meta": {"runtime_mode": "service"}}).encode(),
            b'{"stopped":true}',
        ]
        client.opener = MagicMock()
        client.opener.open.return_value.__enter__.return_value = response
        self.assertEqual(client.stop_monitor(), {"stopped": True})
        requests = [call.args[0] for call in client.opener.open.call_args_list]
        self.assertEqual(requests[0].full_url, "http://127.0.0.1:8765/api/status")
        self.assertEqual(requests[1].full_url, "http://127.0.0.1:8765/api/service/stop")
        self.assertEqual(requests[1].get_method(), "POST")
        self.assertEqual(requests[1].headers["X-ups-token"], "a" * 40)
        self.assertEqual(requests[1].headers["Origin"], "http://127.0.0.1:8765")
        self.assertEqual(json.loads(requests[1].data), {})

    def test_client_transport_failure_accepts_only_confirmed_stopped_service(self):
        for state in ("stopped", "absent", "running", "start_pending", "stop_pending", "unknown", None):
            for authenticated in (True, False):
                with self.subTest(state=state, authenticated=authenticated):
                    client = LocalClient()
                    if authenticated:
                        client.token = "a" * 40
                    error = URLError(ConnectionRefusedError(10061, "Connection refused"))
                    with patch.object(client, "_request", side_effect=error) as request, \
                            patch("ups_monitor.windows_service.manage", return_value={"state": state}) as manage:
                        if state in ("stopped", "absent"):
                            self.assertEqual(client.stop_monitor(), {"stopped": True})
                        else:
                            with self.assertRaises(URLError) as result:
                                client.stop_monitor()
                            self.assertIs(result.exception, error)
                    manage.assert_called_once_with("status")
                    if authenticated:
                        request.assert_called_once_with("/api/service/stop", {})
                    else:
                        request.assert_called_once_with("/api/status")

    def test_client_transport_failure_keeps_original_error_when_service_state_is_unavailable(self):
        for status_error in (OSError("SCM unavailable"), RuntimeError("Unknown service"), ValueError("Bad state")):
            with self.subTest(status_error=status_error):
                client = LocalClient()
                client.token = "a" * 40
                error = TimeoutError("Local request timed out")
                with patch.object(client, "_request", side_effect=error), \
                        patch("ups_monitor.windows_service.manage", side_effect=status_error) as manage:
                    with self.assertRaises(TimeoutError) as result:
                        client.stop_monitor()
                self.assertIs(result.exception, error)
                manage.assert_called_once_with("status")

    def test_client_explicit_stop_refusal_never_falls_back_to_service_state(self):
        for body in (b'{"error":"La prueba del UPS sigue pendiente"}', b"not json"):
            with self.subTest(body=body):
                client = LocalClient()
                client.token = "a" * 40
                error = HTTPError(client.url, 400, "Bad Request", {}, io.BytesIO(body))
                with patch.object(client, "_request", side_effect=error), \
                        patch("ups_monitor.windows_service.manage", return_value={"state": "stopped"}) as manage:
                    with self.assertRaises(ValueError):
                        client.stop_monitor()
                manage.assert_not_called()
        client = LocalClient()
        error = HTTPError(client.url, 503, "Service unavailable", {}, io.BytesIO(b"unavailable"))
        try:
            with patch.object(client, "_request", side_effect=error), \
                    patch("ups_monitor.windows_service.manage", return_value={"state": "stopped"}) as manage:
                with self.assertRaises(HTTPError) as result:
                    client.stop_monitor()
            self.assertIs(result.exception, error)
            manage.assert_not_called()
        finally:
            error.close()

    def test_client_unconfirmed_stop_response_never_falls_back_to_service_state(self):
        client = LocalClient()
        client.token = "a" * 40
        with patch.object(client, "_request", return_value={"stopped": False}), \
                patch("ups_monitor.windows_service.manage", return_value={"state": "stopped"}) as manage:
            with self.assertRaisesRegex(ValueError, "no confirmó"):
                client.stop_monitor()
        manage.assert_not_called()

    def test_client_stop_requires_explicit_boolean_service_confirmation(self):
        client = LocalClient()
        client.token = "a" * 40
        for response in ({}, None, [], {"stopped": False}, {"stopping": False},
                         {"stopped": 1}, {"stopping": "true"}):
            with self.subTest(response=response), patch.object(client, "_request", return_value=response):
                with self.assertRaisesRegex(ValueError, "no confirmó"):
                    client.stop_monitor()
        for response in ({"stopped": True}, {"stopping": True}):
            with self.subTest(response=response), patch.object(client, "_request", return_value=response):
                self.assertEqual(client.stop_monitor(), response)

    def test_client_stop_reports_bounded_server_reason_or_generic_refusal(self):
        client = LocalClient()
        client.token = "a" * 40
        for body, expected in ((b'{"error":"Prueba pendiente"}', "Prueba pendiente"),
                               (b"not json", "rechazó"), (b"[]", "rechazó"),
                               (b'x' * 1_000_001, "rechazó")):
            with self.subTest(body=body[:80]):
                stream = io.BytesIO(body)
                error = HTTPError(client.url, 400, "Bad Request", {}, stream)
                with patch.object(client, "_request", side_effect=error):
                    with self.assertRaisesRegex(ValueError, expected):
                        client.stop_monitor()
                self.assertTrue(stream.closed)
        with patch.object(client, "_request", return_value={"error": "X" * 1000}):
            with self.assertRaises(ValueError) as result:
                client.stop_monitor()
            self.assertEqual(len(str(result.exception)), 300)

    def test_client_refuses_source_monitor_to_avoid_duplicate_desktop_delivery(self):
        client = LocalClient()
        with patch.object(client, "_request", return_value={"csrf_token": "a" * 40, "meta": {"runtime_mode": "session"}}):
            with self.assertRaisesRegex(ValueError, "directamente"):
                client.connect()
        self.assertIsNone(client.token)

    def test_client_operations_are_fixed_loopback_without_proxy_redirect_or_arbitrary_paths(self):
        client = LocalClient(8765)
        client.token = "a" * 40
        response = Mock()
        response.read.return_value = b'{"cursor":1}'
        client.opener = MagicMock()
        client.opener.open.return_value.__enter__.return_value = response
        self.assertEqual(client.poll(CLIENT, 0, {"ready": True})["cursor"], 1)
        request = client.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8765/api/session/poll")
        self.assertEqual(request.headers["X-ups-token"], client.token)
        self.assertEqual(request.headers["Origin"], "http://127.0.0.1:8765")
        self.assertEqual(client.opener.open.call_args.kwargs["timeout"], 3)
        with self.assertRaises(ValueError):
            client._request("http://evil.test/run", {})
        with self.assertRaises(ValueError):
            LocalClient(0)

    def test_client_forwards_only_bounded_diagnostic_whitelist(self):
        client = LocalClient()
        with patch.object(client, "_request", return_value={}) as request:
            client.poll(CLIENT, 0, {"ready": True, "last_sound_error": "X" * 300,
                                  "last_popup_shown_at": "2026-10-17T22:00:01Z", "env": {"PATH": "private"}})
        delivery = request.call_args.args[1]["delivery"]
        self.assertEqual(len(delivery["last_sound_error"]), 200)
        self.assertEqual(delivery["last_popup_shown_at"], "2026-10-17T22:00:01Z")
        self.assertNotIn("env", delivery)

    def test_agent_exits_cleanly_on_panel_requested_stop_without_service_loss_warning(self):
        client, notifier = Mock(), Mock()
        client.token = "a" * 40
        notifier.status.return_value = {"ready": True}
        client.poll.side_effect = [
            {"cursor": 1, "persistent": {}, "messages": [], "running": True},
            {"cursor": 1, "persistent": {}, "messages": [], "running": False, "exit_requested": True},
        ]
        agent = Agent(client, notifier, session_state=lambda: "active")
        with patch.object(agent.stop_event, "wait", side_effect=lambda _t: None):
            agent.run()
        self.assertTrue(agent.stop_event.is_set())
        self.assertIsNone(client.token)
        notifier.notify.assert_not_called()
        notifier.stop.assert_called_once()

    def test_agent_clears_stale_csrf_token_on_service_loss_and_keeps_warning(self):
        client, notifier = Mock(), Mock()
        client.token = "a" * 40
        notifier.status.return_value = {"ready": True}
        notifier.notify.return_value = True
        client.poll.side_effect = [
            {"cursor": 1, "persistent": {}, "messages": [], "running": True},
            OSError("service crashed"),
        ]
        agent = Agent(client, notifier, session_state=lambda: "active")
        calls = 0

        def stop_after_two(_timeout):
            nonlocal calls
            calls += 1
            if calls >= 2:
                agent.stop_event.set()

        with patch.object(agent.stop_event, "wait", side_effect=stop_after_two):
            agent.run()
        self.assertIsNone(client.token)
        self.assertTrue(agent.loss_reported)
        self.assertIn("No se puede contactar con el servicio", notifier.notify.call_args.args[1])

    def test_requested_exit_after_loss_does_not_announce_recovery(self):
        client, notifier = Mock(), Mock()
        client.poll.return_value = {"cursor": 1, "running": False, "exit_requested": True}
        agent = Agent(client, notifier, session_state=lambda: "active")
        agent.loss_reported = True
        agent.step()
        self.assertTrue(agent.stop_event.is_set())
        notifier.notify.assert_not_called()

    def test_poll_and_tray_share_refresh_when_both_see_stale_service_token(self):
        client = LocalClient()
        client.token = "old" * 16
        refreshing, poll_seen = threading.Event(), threading.Event()
        refreshed = "new" * 16

        def open_request(request, timeout):
            if request.selector == "/api/status":
                refreshing.set()
                self.assertTrue(poll_seen.wait(2))
                return io.BytesIO(json.dumps({"csrf_token": refreshed, "meta": {"runtime_mode": "service"}}).encode())
            if request.selector == "/api/session/poll":
                poll_seen.set()
            if request.headers["X-ups-token"] != refreshed:
                raise HTTPError(request.full_url, 403, "Expired", {}, io.BytesIO(b"{}"))
            if request.selector == "/api/session/poll":
                return io.BytesIO(b'{"cursor":1,"running":true}')
            return io.BytesIO(b'{"acknowledged":[1]}')

        with patch.object(client.opener, "open", side_effect=open_request) as request, ThreadPoolExecutor(2) as pool:
            tray = pool.submit(client.acknowledge, [1])
            self.assertTrue(refreshing.wait(2))
            poll = pool.submit(client.poll, CLIENT, 0, {"ready": True})
            self.assertEqual(tray.result(timeout=3), {"acknowledged": [1]})
            self.assertTrue(poll.result(timeout=3)["running"])
            self.assertEqual(sum(call.args[0].selector == "/api/status" for call in request.call_args_list), 1)
            self.assertEqual(client.token, refreshed)

    def test_client_refreshes_stale_csrf_token_once_on_403_for_tray_actions(self):
        for method_name, args, path, ok_response in (
            ("acknowledge", ([1],), "/api/notifications/ack", {"acknowledged": [1]}),
            ("cancel", (), "/api/protection/cancel", {"protection": {"state": "cancelled"}}),
            ("cancel_countdown", ("b" * 32,), "/api/protection/countdown/cancel", {"cancelled_countdown_id": "b" * 32}),
            ("stop_monitor", (), "/api/service/stop", {"stopped": True}),
        ):
            with self.subTest(method=method_name):
                client = LocalClient()
                client.token = "old" * 16
                stale = HTTPError(client.url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"Token"}'))
                seen_tokens = []

                def fake_request(req_path, payload=None):
                    if req_path == "/api/status":
                        return {"csrf_token": "new" * 16, "meta": {"runtime_mode": "service"}}
                    seen_tokens.append((req_path, client.token))
                    if len(seen_tokens) == 1:
                        raise stale
                    return ok_response

                with patch.object(client, "_request", side_effect=fake_request):
                    result = getattr(client, method_name)(*args)
                self.assertEqual(result, ok_response)
                self.assertEqual(seen_tokens, [(path, "old" * 16), (path, "new" * 16)])
                self.assertEqual(client.token, "new" * 16)
                self.assertTrue(stale.fp.closed)

    def test_client_does_not_loop_when_403_persists_after_single_token_refresh(self):
        client = LocalClient()
        client.token = "old" * 16
        first = HTTPError(client.url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"Token"}'))
        second = HTTPError(client.url, 403, "Forbidden", {}, io.BytesIO(b'{"error":"Origen no autorizado"}'))
        calls = []

        def fake_request(req_path, payload=None):
            calls.append(req_path)
            if req_path == "/api/status":
                return {"csrf_token": "new" * 16, "meta": {"runtime_mode": "service"}}
            raise first if calls.count(req_path) == 1 else second

        with patch.object(client, "_request", side_effect=fake_request), \
                patch("ups_monitor.windows_service.manage") as manage:
            with self.assertRaisesRegex(ValueError, "Origen no autorizado"):
                client.stop_monitor()
        self.assertEqual(calls, ["/api/service/stop", "/api/status", "/api/service/stop"])
        manage.assert_not_called()


class BrokerRouteTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.monitor = Monitor(self.store, SimpleNamespace(source="test"), dry_run=True)
        self.broker = SessionBroker()
        self.broker.start()

    def tearDown(self):
        self.store.close()

    def handler(self, **headers):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(server_port=8765, monitor=self.monitor, session_broker=self.broker)
        handler.path = "/api/session/poll"
        body = json.dumps({"client_id": CLIENT, "after": None, "delivery": {"ready": True}}).encode()
        handler.headers = Message()
        values = {"Host": "127.0.0.1:8765", "Content-Type": "application/json", "Content-Length": str(len(body)),
                  "Origin": "http://127.0.0.1:8765", "X-UPS-Token": self.monitor.csrf_token}
        values.update(headers)
        for key, value in values.items():
            handler.headers[key] = value
        handler.rfile = io.BytesIO(body)
        handler._json, handler._send = Mock(), Mock()
        return handler

    def test_broker_requires_same_origin_host_and_csrf_before_accepting_heartbeat(self):
        for bad in ({"Host": "other.test"}, {"Origin": "http://other.test"}, {"X-UPS-Token": "wrong"}):
            handler = self.handler(**bad)
            handler.do_POST()
            self.assertEqual(handler._json.call_args.args[1], 403)
            self.assertFalse(self.broker.status()["ready"])
        handler = self.handler()
        handler.do_POST()
        self.assertTrue(handler._json.call_args.args[0]["running"])
        self.assertTrue(self.broker.status()["ready"])
        self.assertFalse(self.monitor.engine.policy["enabled"])

    def test_source_monitor_rejects_agent_poll_without_changing_monitor(self):
        handler = self.handler()
        del handler.server.session_broker
        handler.do_POST()
        self.assertEqual(handler._json.call_args.args[1], 409)
        self.assertFalse(self.monitor.stop_event.is_set())

    def test_favicon_is_a_fixed_binary_resource_without_utf8_suffix_or_traversal(self):
        handler = self.handler()
        handler.path = "/favicon.ico"
        handler.do_GET()
        self.assertEqual(handler._send.call_args.args[1], "image/vnd.microsoft.icon")
        self.assertEqual(handler._send.call_args.args[0][:4], b"\x00\x00\x01\x00")
        handler.path = "/favicon.ico/../../data/monitor.sqlite3"
        handler.do_GET()
        self.assertEqual(handler._json.call_args.args[1], 404)

    def test_service_stop_route_marks_broker_exit_requested(self):
        self.broker.poll({"client_id": CLIENT, "after": None, "delivery": {"ready": True}})
        handler = self.handler()
        handler.path = "/api/service/stop"
        body = b"{}"
        handler.headers.replace_header("Content-Length", str(len(body)))
        handler.rfile = io.BytesIO(body)
        handler.server.shutdown = Mock()
        handler.server.request_exit = Mock()
        with patch("ups_monitor.server.threading.Thread"):
            handler.do_POST()
        self.assertEqual(handler._json.call_args.args[0], {"stopped": True})
        poll = self.broker.poll({"client_id": CLIENT, "after": None, "delivery": {"ready": True}})
        self.assertFalse(poll["running"])
        self.assertTrue(poll["exit_requested"])


if __name__ == "__main__":
    unittest.main()
