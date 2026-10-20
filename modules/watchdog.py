"""
Watchdog anti-cuelgue.

Las llamadas de UI Automation no tienen timeout propio: si MirSpiro deja de
responder, una sola llamada puede bloquear el proceso para siempre sin dejar
rastro en el log (así se perdió la corrida del 2026-10-14). Los timeouts
cooperativos del código no sirven en ese caso, así que un hilo aparte vigila
que el bot siga escribiendo en el log:

  1. Sin actividad durante STALL_SECONDS → mata MirSpiro, lo que normalmente
     hace fallar la llamada bloqueada y deja que el flujo continúe.
  2. Si sigue sin actividad tras KILL_GRACE_SECONDS → termina el proceso con
     código 2 para que el Task Scheduler lo vea como fallo y la siguiente
     corrida no quede bloqueada.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

STALL_SECONDS = 600
KILL_GRACE_SECONDS = 180
POLL_SECONDS = 15

_last_activity = time.monotonic()


class _ActivityFilter(logging.Filter):
    """Cada línea de log cuenta como señal de vida."""

    def filter(self, record: logging.LogRecord) -> bool:
        global _last_activity
        _last_activity = time.monotonic()
        return True


def _matar_mirspiro(logger: logging.Logger) -> None:
    try:
        subprocess.run(
            ["taskkill", "/f", "/im", "MIR Spiro.exe"],
            capture_output=True, timeout=10,
        )
    except Exception as e:
        logger.error("Watchdog: no se pudo matar MirSpiro: %s", e)


def _vigilar(logger: logging.Logger) -> None:
    while True:
        time.sleep(POLL_SECONDS)
        inactivo = time.monotonic() - _last_activity
        if inactivo < STALL_SECONDS:
            continue

        logger.critical(
            "Watchdog: %.0fs sin actividad. Matando MirSpiro para desbloquear.",
            inactivo,
        )
        _matar_mirspiro(logger)

        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
            if time.monotonic() - _last_activity < STALL_SECONDS:
                break
        else:
            logger.critical(
                "Watchdog: el proceso sigue colgado tras matar MirSpiro. Terminando (código 2)."
            )
            for h in logger.handlers:
                try:
                    h.flush()
                except Exception:
                    pass
            os._exit(2)


def iniciar(logger: logging.Logger) -> None:
    """Arranca el watchdog. Llamar una vez, después de setup_logger()."""
    global _last_activity
    _last_activity = time.monotonic()
    flt = _ActivityFilter()
    for h in logger.handlers:
        h.addFilter(flt)
    threading.Thread(target=_vigilar, args=(logger,), daemon=True, name="watchdog").start()
    logger.info(
        "Watchdog activo (%ds sin actividad → matar MirSpiro; +%ds → terminar)",
        STALL_SECONDS, KILL_GRACE_SECONDS,
    )
