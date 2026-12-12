"""Read Windows hibernation evidence without waiting on the USB or policy threads."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import threading
import time
from xml.etree import ElementTree


def _matching_resume(xml, submitted):
    for event in ElementTree.fromstring(xml):
        provider = event.find("{*}System/{*}Provider")
        if (provider is None or provider.get("Name") != "Microsoft-Windows-Power-Troubleshooter"
                or event.findtext("{*}System/{*}EventID") != "1"):
            continue
        fields = {item.get("Name"): item.text for item in event.findall("{*}EventData/{*}Data")}
        try:
            if (fields["EffectiveState"] != "5" or int(fields["HiberPagesWritten"]) <= 0
                    or int(fields["HiberReadDuration"]) <= 0):
                continue
            sleep = datetime.fromisoformat(fields["SleepTime"].replace("Z", "+00:00"))
            wake = datetime.fromisoformat(fields["WakeTime"].replace("Z", "+00:00"))
            # An unrelated, later hibernation cannot settle this operation.
            if 0 <= (sleep - submitted).total_seconds() <= 30 and sleep < wake:
                return sleep, wake
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
    return None


def _read_resume(submitted):
    start = submitted.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    query = ("*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1 "
             f"and TimeCreated[@SystemTime >= '{start}']]]")
    tool = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wevtutil.exe"
    result = subprocess.run([str(tool), "qe", "System", "/q:" + query, "/rd:false", "/c:4", "/f:xml",
                             "/e:Events", "/uni:true"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True, timeout=5,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return _matching_resume(result.stdout.decode("utf-16-le"), submitted)


class HibernationHistory:
    """One bounded lookup at a time. Windows may publish the record after resume."""

    def __init__(self):
        self._submitted = None
        self._worker = None
        self._resume = None
        self._attempts = 0
        self._retry_at = 0

    def _lookup(self, submitted):
        try:
            self._resume = _read_resume(submitted)
        except (OSError, subprocess.SubprocessError, ElementTree.ParseError, ValueError, OverflowError):
            self._resume = None

    def poll(self, submitted):
        # Calls are serialized by the coordinator. Only consume the worker's
        # result once it has exited and its submission time still matches.
        if self._worker is not None and self._worker.is_alive():
            return None
        if self._submitted != submitted:
            self._submitted = submitted
            self._resume = None
            self._attempts = self._retry_at = 0
        if self._resume or self._attempts >= 3 or time.monotonic() < self._retry_at:
            return self._resume
        self._attempts += 1
        self._retry_at = time.monotonic() + 15
        self._worker = threading.Thread(target=self._lookup, args=(submitted,), name="ups-resume-history", daemon=True)
        self._worker.start()
        return None
