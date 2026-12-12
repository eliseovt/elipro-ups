"""Bounded, short-lived desktop delivery from a session-zero monitor.

This is not an execution broker. Its only client operation reads notices and
reports delivery availability; the normal same-origin/CSRF checks wrap it in
the HTTP handler. Neither messages nor clients may supply executable paths.
"""
from __future__ import annotations

from collections import deque
import re
import secrets
import threading
import time

from .notification_priority import (age_notice_metadata, historical_battery_percentage, normalize_notice_metadata,
                                    notification_priority)


DELIVERY_FIELDS = {"last_error": 200, "last_sound_error": 200, "popup_error": 200,
                   "last_delivered_at": 80, "last_popup_shown_at": 80}
SESSION_STATES = frozenset(("active", "locked", "disconnected", "unknown"))
RETAINED_EVENTS = frozenset(("power_lost", "power_restored", "battery_low", "battery_low_percentage", "overload", "ups_fault",
                             "connection_lost", "connection_restored", "monitor_error", "monitor_restarted",
                             "policy_countdown", "policy_cancelled", "policy_action_failed", "ups_poweroff_blocked"))


def delivery_diagnostics(value):
    """Keep the existing desktop diagnostics, never arbitrary client metadata."""
    if not isinstance(value, dict) or type(value.get("ready")) is not bool:
        raise ValueError("Estado de entrega no válido.")
    result = {"ready": value["ready"]}
    for key, limit in DELIVERY_FIELDS.items():
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise ValueError("Diagnóstico de entrega no válido.")
        result[key] = (item.replace("\0", "")[:limit] or None) if item is not None else None
    return result


class SessionBroker:
    supports_notification_priority = True

    def __init__(self, *, clock=time.monotonic, retention_seconds=86400, capacity=32):
        if type(capacity) is not int or not 1 <= capacity <= 256:
            raise ValueError("Capacidad de avisos inválida.")
        if type(retention_seconds) not in (int, float) or not 1 <= retention_seconds <= 86400:
            raise ValueError("Retención de avisos inválida.")
        self._clock = clock
        self._lock = threading.Lock()
        self._exit_condition = threading.Condition(self._lock)
        self._exit_requested = False
        self._exit_pending_clients = set()
        self._queue = deque(maxlen=32)
        self._retained = deque(maxlen=capacity)
        self._retention_seconds = retention_seconds
        self._receivers = {}
        self._conditions = {}
        self._conditions_at = None
        self._power_state = self._connection_state = "unknown"
        self._epoch = secrets.token_hex(16)
        self._dropped = 0
        self._clients = {}
        self._persistent = {}
        self._persistent_at = None
        self._serial = 0
        self._heartbeat_serial = 0
        self._started = False
        self._notification_theme = "auto"
        self.cancel_callback = self.exit_callback = None

    def set_theme(self, value):
        if not isinstance(value, str) or value not in {"auto", "light", "dark"}:
            raise ValueError("El tema de avisos debe ser auto, light o dark")
        with self._lock:
            self._notification_theme = value

    def start(self):
        with self._lock:
            self._started = True
            self._exit_requested = False
            self._exit_pending_clients.clear()

    def mark_exit_requested(self):
        with self._lock:
            if self._exit_requested:
                return
            self._prune(self._clock())
            self._exit_requested = True
            self._exit_pending_clients = set(self._clients)
            self._exit_condition.notify_all()

    def wait_for_exit_ack(self, timeout=1.5):
        if type(timeout) not in (int, float) or timeout <= 0:
            return
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._exit_requested and self._exit_pending_clients:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._exit_condition.wait(remaining)

    def stop(self):
        with self._lock:
            self._started = False
            self._exit_pending_clients.clear()
            self._queue.clear()
            self._clients.clear()
            self._persistent.clear()
            self._retained.clear()
            self._receivers.clear()
            self._conditions.clear()
            self._exit_condition.notify_all()

    def _prune(self, now):
        self._clients = {key: value for key, value in self._clients.items()
                         if now - value["seen"] < 10}
        while self._queue and now - self._queue[0]["created"] > 10:
            self._queue.popleft()
        while self._retained and now - self._retained[0]["created"] > self._retention_seconds:
            self._retained.popleft()
        self._receivers = {key: value for key, value in self._receivers.items()
                           if now - value["seen"] <= self._retention_seconds}
        live_ids = {item["id"] for item in self._queue} | {item["id"] for item in self._retained}
        for receiver in self._receivers.values():
            receiver["acked"].intersection_update(live_ids)
            receiver["offered"].intersection_update(live_ids)

    def notify(self, title, message, severity="info", sound=True, *, persistent=False, key=None, priority=None):
        with self._lock:
            now = self._clock()
            self._prune(now)
            if not self._started or not any(item["ready"] for item in self._clients.values()):
                return False
            self._serial += 1
            self._queue.append({"id": self._serial, "created": now, "title": str(title)[:160],
                                "message": str(message)[:2000], "severity": severity,
                                "sound": bool(sound), "persistent": bool(persistent), "key": key,
                                **({"priority": priority} if type(priority) is int and 0 <= priority <= 3 else {})})
            return True

    def publish_event(self, kind, title, message, severity="info", sound=True, *, persistent=False, key=None, repeat=False, priority=None):
        """Retain new electrical events in RAM, independently of desktop readiness.

        Acceptance here confirms bounded broker storage, never Windows display.
        Retention does not survive service restart. Old countdown text is never
        replayed: dispatch derives its wording from freshly synchronized state.
        """
        if kind not in RETAINED_EVENTS:
            return self.notify(title, message, severity, sound, persistent=persistent, key=key, priority=priority)
        with self._lock:
            now = self._clock()
            self._prune(now)
            if not self._started:
                return False
            if repeat:
                # Repetitions while no desktop confirms delivery must not turn
                # one alarm into 32 sounds on unlock. A new incident's first
                # emission is never merged with an earlier occurrence.
                previous = next((item for item in reversed(self._retained) if item["kind"] == kind), None)
                if previous is not None and not previous["delivered_any"]:
                    previous.update(title=str(title)[:160], message=str(message)[:2000],
                                    severity=severity, sound=bool(sound), persistent=bool(persistent), key=key)
                    if type(priority) is int and 0 <= priority <= 3:
                        previous["priority"] = priority
                    return True
            self._serial += 1
            if len(self._retained) == self._retained.maxlen:
                self._dropped += 1
            self._retained.append({"id": self._serial, "created": now, "title": str(title)[:160],
                                   "message": str(message)[:2000], "severity": severity,
                                   "sound": bool(sound), "persistent": bool(persistent), "key": key,
                                   "kind": kind, "delivered_any": False,
                                   **({"priority": priority} if type(priority) is int and 0 <= priority <= 3 else {})})
            return True

    def sync_conditions(self, messages, *, power_state="unknown", connection_state="unknown", enabled=True):
        """Current confirmed conditions; unrelated to sticky-popup preferences."""
        with self._lock:
            normalized = [(str(key)[:80], normalize_notice_metadata(value)) for key, value in messages.items()]
            self._conditions = dict(sorted(normalized, key=lambda item: -item[1].get("priority", 0))[:16])
            self._conditions_at = self._clock()
            self._power_state = power_state if power_state in ("online", "battery") else "unknown"
            self._connection_state = connection_state if connection_state in ("connected", "disconnected") else "unknown"
            if enabled is False:
                self._retained.clear()

    def _confirmed_condition(self, kind, now):
        if kind not in self._conditions or self._conditions_at is None or now - self._conditions_at > 3:
            return None
        condition = age_notice_metadata(self._conditions[kind], now - self._conditions_at)
        return condition if condition.get("confirmed", True) is True else None

    def _delivery(self, item):
        result = {key: value for key, value in item.items()
                  if key not in ("created", "delivered_any")}
        current = self._persistent.get(item.get("key"))
        if current is not None:
            result.update(age_notice_metadata(current, self._clock() - self._persistent_at))
        kind = item.get("kind")
        if not kind:
            return result
        # A retained warning is an incident summary unless current telemetry
        # independently confirms that it remains active. Never infer state
        # from a title, a notification preference, or an old queued countdown.
        result["persistent"] = bool(item.get("persistent") and item.get("key") in self._persistent)
        now = self._clock()
        conditions_fresh = self._conditions_at is not None and now - self._conditions_at <= 3
        power_state = self._power_state if conditions_fresh else "unknown"
        connection_state = self._connection_state if conditions_fresh else "unknown"
        condition = self._confirmed_condition(kind, now)
        condition_confirmed = condition is not None
        if condition_confirmed:
            result.update(condition)
            if kind == "policy_countdown":
                result["message"] = "Elipro confirma una cuenta regresiva de protección activa. Abre el panel para consultar el tiempo actual o cancelarla."
        elif kind == "power_lost" and power_state == "battery":
            result.update(title="Corte de energía", message="El UPS continúa alimentando desde batería. Abre Elipro para revisar el estado actual.")
        elif kind in ("power_lost", "power_restored") and power_state == "online":
            result.update(title="Corte de energía registrado", severity="info",
                          message="Se registró un corte de energía. El suministro eléctrico ya se recuperó. Puedes consultar el incidente en Elipro.")
        elif kind == "policy_countdown":
            result.update(title="Protección: aviso anterior", severity="info",
                          message="Se registró una cuenta regresiva anterior. Actualmente no hay una cuenta confirmada activa. Abre Elipro para revisar el resultado.")
        elif kind == "battery_low_percentage":
            result.update(historical_battery_percentage(item["title"]))
        elif kind in ("battery_low", "overload", "ups_fault"):
            result.update(title=item["title"] + " · registro anterior", severity="warning",
                          message="Se registró este aviso mientras no se confirmó su entrega. La condición ya no está confirmada activa. Revisa el historial y el estado actual en Elipro.")
        elif kind in ("connection_lost", "connection_restored", "monitor_error"):
            result.update(title="Comunicación: aviso registrado", severity="info" if connection_state == "connected" else "warning",
                          message=("Se registró un problema de comunicación. El UPS vuelve a entregar datos recientes."
                                   if connection_state == "connected" else
                                   "Se registró un problema de comunicación. Revisa en Elipro si el UPS está conectado y la protección está disponible."))
        elif kind in ("power_lost", "power_restored"):
            result.update(title="Energía: aviso registrado", severity="warning",
                          message="Se registró un cambio de suministro eléctrico. Abre Elipro para comprobar el estado actual del UPS.")
        if "priority" not in result:
            result["priority"] = notification_priority(kind, countdown_active=condition_confirmed)
            if kind == "policy_countdown" and not condition_confirmed:
                result["priority"] = 1
        return result

    def _persistent_snapshot(self):
        now = self._clock()
        elapsed = now - self._persistent_at if self._persistent_at is not None else 0
        # Older persistent payloads only identify their kind on the retained ticket.
        battery_keys = {item["key"] for item in self._retained if item["kind"] == "battery_low_percentage"}
        battery = self._confirmed_condition("battery_low_percentage", now)
        values = []
        for key, value in self._persistent.items():
            notice = age_notice_metadata(value, elapsed)
            if key in battery_keys or notice.get("kind") == "battery_low_percentage":
                notice["kind"] = "battery_low_percentage"
                if battery is None:
                    notice.update(historical_battery_percentage(notice["title"]))
            values.append((key, notice))
        return dict(sorted(values, key=lambda item: -item[1].get("priority", 0)))

    def sync_persistent(self, messages):
        with self._lock:
            normalized = [(str(key)[:80], normalize_notice_metadata(value)) for key, value in messages.items()]
            self._persistent = dict(sorted(normalized, key=lambda item: -item[1].get("priority", 0))[:200])
            self._persistent_at = self._clock()
            # A user ACK removes the durable inbox entry. Older transport
            # tickets must not turn it into a new historical balloon later.
            self._retained = deque((item for item in self._retained
                                    if not str(item.get("key", "")).startswith("notice:") or
                                    item["key"] in messages), maxlen=self._retained.maxlen)

    def poll(self, data):
        legacy = {"client_id", "after", "delivery"}
        version2 = legacy | {"protocol", "acks", "session_state", "epoch"}
        if not isinstance(data, dict) or set(data) not in (legacy, version2):
            raise ValueError("Solicitud de agente no válida.")
        v2 = set(data) == version2
        if v2:
            if (type(data["protocol"]) is not int or data["protocol"] != 2 or
                    not isinstance(data["session_state"], str) or data["session_state"] not in SESSION_STATES):
                raise ValueError("Protocolo de agente no válido.")
            if (not isinstance(data["acks"], list) or len(data["acks"]) > 64 or
                    any(type(value) is not int or not 0 < value <= 2**63 - 1 for value in data["acks"])):
                raise ValueError("Acuse de entrega no válido.")
            if data["epoch"] is not None and (not isinstance(data["epoch"], str) or not re.fullmatch(r"[a-f0-9]{32}", data["epoch"])):
                raise ValueError("Época de agente no válida.")
        client_id, after, delivery = data["client_id"], data["after"], data["delivery"]
        if not isinstance(client_id, str) or not re.fullmatch(r"[a-f0-9]{32}", client_id):
            raise ValueError("Agente no válido.")
        if after is not None and (type(after) is not int or not 0 <= after <= 2**63 - 1):
            raise ValueError("Cursor de agente no válido.")
        delivery = delivery_diagnostics(delivery)
        with self._lock:
            now = self._clock()
            self._prune(now)
            if self._exit_requested or not self._started:
                if self._exit_requested:
                    self._exit_pending_clients.discard(client_id)
                    if not self._exit_pending_clients:
                        self._exit_condition.notify_all()
                return {"cursor": self._serial, "messages": [], "persistent": {}, "running": False,
                        "exit_requested": self._exit_requested,
                        "notification_theme": self._notification_theme}
            if client_id not in self._clients and len(self._clients) >= 32:
                raise ValueError("Hay demasiados agentes de sesión.")
            # A fresh/restarted agent never replays the outage log. Active
            # critical conditions arrive separately through persistent state.
            new_client = client_id not in self._clients
            self._heartbeat_serial += 1
            if v2:
                delivery["session_state"] = data["session_state"]
                delivery["ready"] = delivery["ready"] and data["session_state"] == "active"
            self._clients[client_id] = {"seen": now, "heartbeat": self._heartbeat_serial, **delivery}
            all_items = sorted((*self._queue, *self._retained),
                               key=lambda item: (-self._delivery(item).get("priority", 0), item["id"]))
            if v2:
                if client_id not in self._receivers:
                    if len(self._receivers) >= 32:
                        raise ValueError("Hay demasiados receptores de sesión retenidos.")
                    self._receivers[client_id] = {"seen": now, "baseline": self._serial,
                                                  "acked": set(), "offered": set()}
                receiver = self._receivers[client_id]
                receiver["seen"] = now
                if data["epoch"] == self._epoch and delivery["ready"]:
                    acknowledgements = set(data["acks"]) & receiver["offered"]
                    receiver["acked"].update(acknowledgements)
                    for item in all_items:
                        if item["id"] in acknowledgements and "delivered_any" in item:
                            item["delivered_any"] = True
                messages = []
                if delivery["ready"]:
                    for item in all_items:
                        if item["id"] in receiver["acked"]:
                            continue
                        if not item.get("kind") and (new_client or after is None or item["id"] <= after):
                            continue
                        if (item.get("kind") and item["id"] <= receiver["baseline"] and
                                item["delivered_any"] and item["id"] not in receiver["offered"]):
                            continue
                        messages.append(self._delivery(item))
                        receiver["offered"].add(item["id"])
                        if len(messages) == 32:
                            break
                return {"protocol": 2, "epoch": self._epoch, "cursor": self._serial,
                        "messages": messages[:32], "persistent": self._persistent_snapshot() if delivery["ready"] else {},
                        "running": True, "acknowledgement": "windows-api-accepted",
                        "notification_theme": self._notification_theme}
            messages = [] if new_client or after is None or after > self._serial else [
                self._delivery(item)
                for item in all_items if item["id"] > after and (
                    not item["persistent"] or item["key"] in self._persistent)]
            return {"cursor": self._serial, "messages": messages,
                    "persistent": self._persistent_snapshot(),
                    "running": True, "notification_theme": self._notification_theme}

    def status(self):
        with self._lock:
            self._prune(self._clock())
            ready = self._started and any(value["ready"] for value in self._clients.values())
            # Multiple Windows sessions can be signed in. Readiness means at
            # least one desktop can receive requests; diagnostics explicitly
            # describe the session with the most recent heartbeat, not a claim
            # that every logged-in desktop showed or sounded a notification.
            latest = max(self._clients.values(), key=lambda value: value["heartbeat"], default=None)
            diagnostics = {key: latest.get(key) if latest else None for key in DELIVERY_FIELDS}
            if latest is None:
                diagnostics["last_error"] = "No hay un agente de avisos activo en una sesión de Windows. El servicio sigue vigilando el UPS."
            return {"available": ready, "ready": ready, "channel": "session-agent",
                    "session_agents": len(self._clients),
                    "pending_retained": sum(not item["delivered_any"] for item in self._retained),
                    "retained_records": len(self._retained), "retained_dropped": self._dropped,
                    "retention_seconds": self._retention_seconds, "retention_storage": "memory-until-service-stop",
                    "acknowledgement": "windows-api-accepted-not-user-read",
                    "diagnostic_scope": "most_recent_active_agent", **diagnostics}
