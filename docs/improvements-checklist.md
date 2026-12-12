# Plan y registro de mejoras de funcionamiento — Elipro UPS

Fecha de diagnóstico: 2026-12-11
Versión base analizada: `0.9.29` (commit `97c885a`)

## Cómo usar este archivo para confirmación

Cada mejora se implementa en un **commit independiente** con sus pruebas de regresión y verificación de las suites completas (`python -m unittest discover -s tests -v` y `node --test tests/test_notifications_ui.js`).

Para confirmar desde otro chat de este proyecto:
1. Revisar el commit indicado en cada fila (`git show <hash>`).
2. Verificar el cumplimiento de los criterios de aceptación y pruebas de regresión.
3. Marcar la casilla de confirmación correspondiente (`[x]`) y actualizar la columna **Confirmación** en la tabla resumen.

---

## Tabla resumen

| ID | Severidad | Mejora | Estado | Commit | Confirmación |
| --- | --- | --- | --- | --- | --- |
| IMP-01 | Crítica | Serializar control USB de apagado/cancelación del UPS frente al sondeo en segundo plano | Implementado | `8dafd57` | [x] Verificado con `65e4128` |
| IMP-02 | Alta | Continuidad breve y cancelación validada en la cuenta atrás del panel web (paridad con v0.9.25) | Implementado | `9c4d658` | [x] Verificado |
| IMP-03 | Alta | Evitar falso `monitor_error` (`progress_stalled`) al reanudar lecturas tras backoff ≥16 s | Implementado | `d78939c` | [x] Verificado con `0dacd2e` |
| IMP-04 | Alta | Ampliar lista verificada de navegadores instalados para colisiones efímeras en UDP 51222 | Implementado | `ac912f6` | [x] Verificado con `6165d56` |
| IMP-05 | Alta | Cerrar `SessionAgent` limpiamente al salir desde el panel web y limpiar token CSRF obsoleto | Implementado | `1164000` | [x] Verificado con `8166f53` |
| IMP-06 | Alta | Evitar que `PolicyEngine` quede atascado en `unknown` tras `_fired` y suspensión/corte USB en batería | Implementado | `5cd4ced` | [x] Verificado |
| IMP-07 | Media | Alinear primer reintento de `NativeHidAdapter` con el cooldown USB de 5 s en `hid_windows` | Implementado | `699c340` | [x] Verificado |
| IMP-08 | Media | Degradar `battery_low_percentage` retenido sin confirmación activa en `SessionBroker` | Implementado | `bb8e1b9` | [x] Verificado con `c541e88` |
| IMP-09 | Media | Espera acotada en `ResilientStore._set_settings()` para evitar falsos HTTP 503 al guardar | Implementado | `875cde4` | [x] Verificado |
| IMP-10 | Media | Usar `HTTPSConnection` en webhooks HTTPS para emitir cabecera `Host` conforme a RFC 9110 | Implementado | `a770e7e` | [x] Verificado |
| IMP-11 | Media | Corregir estado de retorno automático, guardado en un paso y aviso por cambio de puerto USB en Protección | Implementado | `caf4fbd` | [x] Verificado con `a0cdcd1` |

---

## Detalle de mejoras

### IMP-01 · Serializar control USB del UPS frente al sondeo en segundo plano
- **Severidad:** Crítica
- **Archivos objetivo:** `ups_monitor/server.py`, `tests/test_ups_power_integration.py`
- **Problema:** `Monitor._act()` invoca `ups_power.arm()` y `_cancel_own_ups_after_windows_failure()` invoca `ups_power.cancel()` sin activar `_cancel_test_io` ni sostener `_read_lock`. El hilo de sondeo (`ups-hardware-polling`) puede ejecutar `qs-worker` simultáneamente sobre la misma clave `_active_workers[path]` y `_cooldown_until[path]`, provocando colisiones (`USB en cuarentena`), operaciones `uncertain`/`review_required` y `connection_lost` falsos.
- **Criterios de aceptación:**
  - `Monitor._act()` pausa el sondeo (`_cancel_test_io`) y adquiere `_read_lock` con tiempo acotado antes de `ups_power.arm()`, liberándolos en `finally` y despertando el sondeo al terminar.
  - Si `_read_lock` no puede adquirirse a tiempo, el corte del UPS se bloquea explícitamente (`ups_poweroff_blocked`) pero **la acción de Windows se ejecuta sin retrasarse**.
  - `_cancel_own_ups_after_windows_failure()` mantiene `_cancel_test_io` y `_read_lock` cubriendo tanto `adapter.read()` como `ups_power.cancel()`.
- **Estado:** Implementado y verificado
- **Commit:** `8dafd57`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-02 · Continuidad breve y cancelación validada en la cuenta atrás del panel web
- **Severidad:** Alta
- **Archivos objetivo:** `ups_monitor/server.py`, `static/app.js`, `tests/test_countdown_cancel.py`, `tests/test_notifications_ui.js`
- **Problema:** El panel web corta la cancelación al vencer los 3 s (`valid_for_ms`) sin margen de refresco, mientras el ciclo real de sondeo (`2 s + lectura USB`) y el polling del navegador (`2 s`) superan 3 s con frecuencia. Además `Monitor.snapshot()` borra `countdown_id` al llegar `valid_for_ms` a 0, haciendo desaparecer el botón «Cancelar protección» y parpadear el modal a «Cuenta atrás sin confirmar».
- **Criterios de aceptación:**
  - Se conserva intacta la vigencia de 3 s en `PolicyEngine.status()` y el contrato de `_countdown_actionable()`.
  - `Monitor.snapshot()` conserva `countdown_id` (con `valid_for_ms=0` y `cancelable=False`) cuando la cuenta real sigue viva y cancelable en el motor (`_countdown_cancellable_on_request`), pero lo mantiene en `None` ante simulación, suspensión, fallo de salud, desconexión o datos vencidos (>15 s).
  - `static/app.js` incorpora margen local acotado de 4 s (`COUNTDOWN_REFRESH_GRACE_MS = 4000`, equivalente a `WindowsNotifier`), sin renovar la vigencia desde snapshots caducados, manteniendo visible y habilitado «Cancelar protección» para el mismo episodio previamente confirmado y deshabilitándolo al agotar el margen, llegar a cero o perder conexión con el servicio.
- **Estado:** Implementado y verificado
- **Commit:** `9c4d658`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-03 · Evitar falso `monitor_error` (`progress_stalled`) tras backoff ≥16 s
- **Severidad:** Alta
- **Archivos objetivo:** `ups_monitor/health.py`, `ups_monitor/server.py`, `tests/test_acquisition.py`
- **Problema:** Cuando `Monitor.run()` despierta tras un backoff de 16 s o 30 s, limpia `_next_poll_at = None` y arranca una lectura USB nueva. Mientras la lectura está en curso (<15 s), `_health_problem()` evalúa `waiting_retry = False` y `progress_stalled(15) = True`, disparando un `monitor_error` falso.
- **Criterios de aceptación:**
  - `MonitorHealth.read_in_progress()` informa de forma thread-safe si hay una lectura activa.
  - `_next_poll_at` solo se limpia después de `begin_read()`, eliminando huecos entre espera de backoff y lectura en curso.
  - `_health_problem()` no dispara `progress_stalled` mientras una lectura reciente está en curso ni durante `_cancel_test_io`, manteniendo intacta la detección de lecturas colgadas (`read_stalled(15)`) y bucles detenidos.
- **Estado:** Implementado y verificado
- **Commit:** `d78939c`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-04 · Ampliar navegadores instalados verificados para colisiones efímeras en UDP 51222
- **Severidad:** Alta
- **Archivos objetivo:** `ups_monitor/windows_process.py`, `docs/startup-communication.md`, `tests/test_windows_process.py`
- **Problema:** El puerto `51222` pertenece al rango efímero de Windows (`49152–65535`). La excepción de v0.9.26 solo reconoce Chrome en `Program Files`, provocando desconexiones falsas cuando Edge, Firefox o Brave ocupan el puerto efímero.
- **Criterios de aceptación:**
  - Se admiten únicamente rutas exactas de instalación del sistema bajo `ProgramW6432`/`ProgramFiles`/`ProgramFiles(x86)` para Chrome, Microsoft Edge (`msedge.exe`), Mozilla Firefox (`firefox.exe`) y Brave (`brave.exe`).
  - Se conservan intactas todas las garantías fail-closed: handles vivos, segunda tabla UDP, inventario completo sin `OEM_PROCESS_NAMES` (incluidos `java.exe`/`javaw.exe`), rechazo de rutas fuera de `Program Files` y prioridad absoluta de respuestas positivas `monitorOK`.
- **Estado:** Implementado y verificado
- **Commit:** `ac912f6`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-05 · Cierre limpio de `SessionAgent` desde el panel web y limpieza de token CSRF obsoleto
- **Severidad:** Alta
- **Archivos objetivo:** `ups_monitor/session_broker.py`, `ups_monitor/session_agent.py`, `ups_monitor/server.py`, `tests/test_session_delivery.py`
- **Problema:**
  1. Al detener Elipro desde *Sistema → Salir de Elipro* en el panel web (modo servicio), el `SessionAgent` queda abierto en la bandeja y muestra un aviso falso de pérdida de servicio.
  2. Tras una desconexión o reinicio del servicio, `Agent.run()` no limpia `self.client.token`, haciendo que llamadas de bandeja fallen con HTTP 403 por token CSRF obsoleto.
- **Criterios de aceptación:**
  - Al solicitar salida del usuario (`/api/service/stop`), `SessionBroker` marca `exit_requested=True`, da una ventana breve acotada (≤1.5 s) para que los agentes activos reciban `{running: false, exit_requested: true}` sin retrasar la detención de protección/USB ni la respuesta HTTP, y `Agent.step()` detiene el agente limpiamente sin aviso de fallo.
  - Una caída real o detención inesperada del servicio (sin `exit_requested`) conserva el aviso de pérdida del servicio.
  - `Agent.run()` limpia `self.client.token = None` al perder conexión, y `LocalClient` invalida y refresca el token una sola vez ante un 403 por token caducado en operaciones de bandeja.
- **Estado:** Implementado y verificado
- **Commit:** `1164000`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-06 · Restaurar estado de acción ejecutada/fallida en `PolicyEngine` tras `evaluate(None)` en batería
- **Severidad:** Alta
- **Archivos objetivo:** `ups_monitor/core.py`, `tests/test_core.py`
- **Problema:** Una vez `self._fired = True`, si ocurre `evaluate(None)` (suspensión/reanudación o microcorte USB) y regresan lecturas en batería, `evaluate()` retorna en `if self._fired:` manteniendo `_state="unknown"` y `_reason="Sin datos recientes y confirmados del UPS"` indefinidamente.
- **Criterios de aceptación:**
  - `PolicyEngine` recuerda el estado terminal de la actuación (`_fired_state`, `_fired_reason`) mientras `_fired` siga activo.
  - Al volver lecturas válidas en batería, restaura `_state` y `_reason` sin re-ejecutar `action_callback` ni emitir eventos duplicados.
  - Al volver la red eléctrica (`on_battery=False`) o cambiar la política, limpia `_fired`, `_fired_state` y `_fired_reason` con normalidad.
- **Estado:** Implementado y verificado
- **Commit:** `5cd4ced`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-07 · Alinear el primer reintento de `NativeHidAdapter` con el cooldown USB de 5 s
- **Severidad:** Media
- **Archivos objetivo:** `ups_monitor/hid_windows.py`, `ups_monitor/native_adapter.py`, `tests/test_native_adapter.py`
- **Problema:** Un primer error HID establece un cooldown de 5 s en `hid_windows`, pero `NativeHidAdapter` reintenta a los 2 s, lanzando una enumeración extra y fallando de inmediato contra el cooldown, subiendo el backoff innecesariamente.
- **Criterios de aceptación:**
  - `hid_windows.cooldown_remaining(path)` expone el tiempo restante de cooldown sin alterar la lógica de cuarentena.
  - `NativeHidAdapter.read()` calcula `self._retry_at` respetando al menos el cooldown restante del transporte fallido (acotado a 30 s), evitando el segundo fallo espurio y la enumeración desperdiciada.
- **Estado:** Implementado y verificado
- **Commit:** `699c340`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-08 · Degradar `battery_low_percentage` retenido sin confirmación activa en `SessionBroker`
- **Severidad:** Media
- **Archivos objetivo:** `ups_monitor/session_broker.py`, `tests/test_session_delivery.py`
- **Problema:** `battery_low_percentage` está en `RETAINED_EVENTS`, pero faltó incluirlo en el `elif` de degradación histórica de `SessionBroker._delivery()`, entregándolo como alerta crítica activa con texto de 10 s cuando ya perdió confirmación.
- **Criterios de aceptación:**
  - `SessionBroker._delivery()` trata `battery_low_percentage` igual que `battery_low`, `overload` y `ups_fault` cuando `condition_confirmed` es `False` (título `· registro anterior`, severidad `warning` y mensaje histórico).
- **Estado:** Implementado y verificado
- **Commit:** `bb8e1b9`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-09 · Espera acotada en `ResilientStore._set_settings()` para evitar HTTP 503 espurios
- **Severidad:** Media
- **Archivos objetivo:** `ups_monitor/persistence.py`, `tests/test_persistence.py`
- **Problema:** `_set_settings()` adquiere `_io_lock` con `blocking=False` (0 ms), fallando de inmediato con HTTP 503 si coincide con un commit SQLite (`synchronous=FULL`) o una lectura de `/api/status` o `/api/history`.
- **Criterios de aceptación:**
  - `_set_settings()` utiliza una espera acotada (`timeout=0.25`) consistente con los demás límites HTTP, sin bloquear el bucle de telemetría/protección ni dejar colgado el servidor si el disco está bloqueado.
- **Estado:** Implementado y verificado
- **Commit:** `875cde4`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-10 · Usar `HTTPSConnection` en webhooks HTTPS para cabecera `Host` correcta
- **Severidad:** Media
- **Archivos objetivo:** `ups_monitor/webhooks.py`, `tests/test_webhooks.py`
- **Problema:** `_send_json()` usa `http.client.HTTPConnection(host, 443)` para URLs `https://`, provocando que Python envíe `Host: <dominio>:443` en lugar de `Host: <dominio>` (y omita `:80` en `https://host:80`).
- **Criterios de aceptación:**
  - `_send_json()` utiliza `http.client.HTTPSConnection` cuando `parts.scheme == "https"` conservando el `SSLSocket` ya negociado bajo `_AttemptDeadline`, emitiendo `Host: <dominio>` en puerto 443 y `Host: <dominio>:<puerto>` en puertos no estándar.
- **Estado:** Implementado y verificado
- **Commit:** `a770e7e`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

### IMP-11 · Consistencia en Protección: retorno automático, guardado en un paso y aviso de cambio de puerto USB
- **Severidad:** Media
- **Archivos objetivo:** `ups_monitor/ups_power.py`, `ups_monitor/server.py`, `static/app.js`, `tests/test_ups_power.py`, `tests/test_ups_power_integration.py`, `tests/test_notifications_ui.js`
- **Problema:**
  1. `UpsPowerCoordinator.capabilities()` no expone `restart_behavior_observed=True` para perfiles validados con `restart_behavior_verified=True`, por lo que el panel muestra «Retorno de las salidas pendiente de confirmar» en instalaciones limpias.
  2. Desde la política predeterminada (`action="shutdown"`), cambiar a «Hibernar Windows» mantiene deshabilitado el interruptor «Apagar también el UPS», obligando a guardar dos veces.
  3. Al cambiar el UPS de puerto USB, el bloqueo por huella no explica que un cambio de puerto cambia la huella del dispositivo.
- **Criterios de aceptación:**
  - Perfiles validados con `restart_behavior="automatic_on_mains"` y `restart_behavior_verified=True` exponen `restart_behavior_observed=True` y `automatic_restart_accepted=True` sin depender de un archivo local de prueba manual.
  - `ups_poweroff` expone `can_configure_by_action` (`shutdown` y `hibernate`) sin I/O adicional, permitiendo habilitar «Apagar también el UPS» al seleccionar «Hibernar Windows» en un solo guardado (manteniendo todas las puertas administrativas y de validación del backend).
  - Cuando el hardware coincide con `NT2402PRO_CANDIDATE_PROFILE` y protocolo `T` pero difiere la huella de ruta HID, el motivo diagnóstico explica explícitamente la diferencia de puerto/conexión USB sin relajar `profile_matches_device`.
- **Estado:** Implementado y verificado
- **Commit:** `caf4fbd`
- **Confirmación:**
  - [x] Confirmado tras auditoría del commit

---

## Verificación de suites completas

Ejecutada tras completar los 11 commits (`8dafd57`..`caf4fbd`):
- `python -m unittest discover -s tests -v` → **1,150 pruebas OK** (base inicial: 1,131; +19 pruebas de regresión nuevas).
- `node --check static/app.js` → **OK**.
- `node --test tests/test_notifications_ui.js` → **189 pruebas OK, 0 fallos** (base inicial: 187; +2 pruebas de regresión nuevas).

## Verificación de la versión 0.9.30

Se revisaron las once mejoras y se repitieron las pruebas tras los seis commits de corrección. Las pruebas de energía usaron un UPS simulado y acciones de Windows simuladas.

- `python -B -X utf8 -m unittest discover -s tests` — 1165 pruebas aprobadas.
- `node --check static/app.js` — sintaxis válida.
- `node --test tests/test_notifications_ui.js` — 190 pruebas aprobadas.
