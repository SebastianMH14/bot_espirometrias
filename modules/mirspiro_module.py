"""
MirSpiro Automation Module
==========================
Automatización RPA de escritorio para MirSpiro ("Mir Spiro 2.1.11").

ESTRATEGIA:
  - uiautomation (UI Automation via COM, sin dependencia de pywin32)
  - Funciona en Python 3.12+ / 3.14+
  - Selectores configurables vía dict DEFAULT_SELECTORS
  - Esperas por existencia/habilitación, retry con backoff
  - Logging detallado por paso
  - UIA como mecanismo principal; pyautogui solo como último recurso
    para el diálogo nativo "Guardar como" de Windows (pendiente de
    confirmación mediante exploración).

FLUJO REAL CONFIRMADO POR VOLCADO UIA:
  1. Abrir MirSpiro
  2. Esperar 10s (timer interno de la app), localizar y hacer clic en
     el Banner de versión gratuita (AutoId='Banner' → TextBlock
     "¡Haga clic aquí!") para cerrarlo.
  3. Escribir cédula en input "Buscar pacientes" (AutoId='ptbSearch'),
     limpiar primero vía ClearButton (AutoId='ClearButton', hijo de
     ptbSearch).
  4. Click "Imprimir" (AutoId='printButton', dentro de
     TestMenuUserControl) → se abre modal de impresión como
     WindowControl hija de la ventana principal.
  5. Click "Guardar PDF" (AutoId='savePdfBtn', dentro del modal).
  6. Diálogo "Guardar como" de Windows (no capturado en volcado aún
     — pendiente de exploración).
  7. Click "Cancelar" en modal de impresión (DesertImagelessButton
     cuyo TextBlock hijo tiene Name='Cancelar').
  8. Siguiente paciente (misma ventana abierta).
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import uiautomation as uia
import pyautogui

# Bot desatendido (corre sin operador vigilando el mouse): el fail-safe de
# esquina de pantalla de pyautogui solo genera falsos positivos aquí (el
# cursor puede terminar en una esquina por RDP/pérdida de foco) y, al no
# poder ser confirmado por nadie, termina abortando todo el lote.
pyautogui.FAILSAFE = False

log = logging.getLogger("bot_espirometrias.mirspiro")

# ──────────────────────────────────────────────
# Bindings ctypes para detectar la pantalla de bloqueo de Windows.
#
# IMPORTANTE: sin declarar argtypes/restype explícitamente, ctypes asume
# tipos por defecto (c_int) para los HANDLE/HWND que devuelven estas
# funciones — en Windows de 64 bits un HANDLE/HWND es un puntero de 64
# bits, así que sin esta declaración el valor puede truncarse en
# silencio (sin excepción) y todas las llamadas posteriores fallan
# devolviendo 0/NULL. Esto causó que la detección de pantalla bloqueada
# fallara en silencio el 2026-09-19 pese a "funcionar" en pruebas.
try:
    import ctypes
    from ctypes import wintypes as _wt

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32

    _user32.GetForegroundWindow.restype = _wt.HWND
    _user32.GetForegroundWindow.argtypes = []

    _user32.GetWindowThreadProcessId.restype = _wt.DWORD
    _user32.GetWindowThreadProcessId.argtypes = [_wt.HWND, ctypes.POINTER(_wt.DWORD)]

    _kernel32.OpenProcess.restype = _wt.HANDLE
    _kernel32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]

    _kernel32.QueryFullProcessImageNameW.restype = _wt.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        _wt.HANDLE, _wt.DWORD, _wt.LPWSTR, ctypes.POINTER(_wt.DWORD)
    ]

    _kernel32.CloseHandle.restype = _wt.BOOL
    _kernel32.CloseHandle.argtypes = [_wt.HANDLE]
except Exception:
    _user32 = None
    _kernel32 = None

# ──────────────────────────────────────────────
# Selectores UI por defecto (confirmados por volcado UIA real)
# ──────────────────────────────────────────────
DEFAULT_SELECTORS: dict[str, Any] = {
    "main_window_title": "Mir Spiro",
    "banner_auto_id": "Banner",
    "banner_dismiss_text": "¡Haga clic aquí!",
    "startup_wait": 10,
    "continue_button_auto_id": "BtnContinue",
    "search_field_auto_id": "ptbSearch",
    "clear_button_auto_id": "ClearButton",
    "print_button_auto_id": "printButton",
    "save_pdf_auto_id": "savePdfBtn",
    "cancel_button_child_name": "Cancelar",
    "no_results_texts": [
        "No se encontraron resultados",
        "No se encontró correspondencia",
    ],
    "message_box_auto_id": "messageBox",
    "message_box_confirm_auto_id": "leftButton",
    "message_box_cancel_auto_id": "rightButton",
    "message_box_close_auto_id": "CloseButton",
    "exporting_type_combo_auto_id": "ExportingTypeComboBox",
}


def _build_pdf_filename(cedula: str, fecha: date | None = None) -> str:
    if fecha is None:
        return f"{cedula}.pdf"
    return f"{cedula}_{fecha.isoformat()}.pdf"


def es_error_savepdf(error_str: str | None) -> bool:
    """
    True si el error indica que el flujo de impresión/guardado quedó roto
    (savePdfBtn no apareció, o el diálogo nativo "Guardar como" no apareció
    tras hacer clic en savePdfBtn). Ambos dejan un modal de impresión
    colgado que se roba el foco de teclado y hace fallar como "no
    encontrado" a TODOS los pacientes siguientes (incidente 2026-09-14),
    así que ambos deben disparar la recuperación fuerte (reiniciar MirSpiro).
    """
    if not error_str:
        return False
    return "savePdfBtn" in error_str or "Guardar como" in error_str


def _dump_uia_tree(control: uia.Control, max_depth: int = 6) -> str:
    """Retorna un dump texto del árbol UIA a partir de control."""
    lines: list[str] = []

    def walk(ctrl, depth=0):
        if depth > max_depth:
            return
        indent = "  " * depth
        name = (ctrl.Name or "")[:60]
        lines.append(
            f"{indent}[{ctrl.ControlTypeName}] Name='{name}' "
            f"Class='{ctrl.ClassName}' AutoId='{ctrl.AutomationId}'"
        )
        try:
            for child in ctrl.GetChildren():
                walk(child, depth + 1)
        except Exception:
            pass

    walk(control)
    return "\n".join(lines)


class MirSpiroAutomation:
    def __init__(
        self,
        sede: str,
        output_dir: str,
        executable_path: str | None = None,
        selectors: dict | None = None,
        typing_delay: float = 0.05,
        retry_attempts: int = 2,
    ) -> None:
        self.sede = sede
        self.output_dir = Path(output_dir)
        self.executable_path = executable_path
        self.selectors = {**DEFAULT_SELECTORS, **(selectors or {})}
        self.typing_delay = typing_delay
        self.retry_attempts = retry_attempts
        self.main_window: uia.WindowControl | None = None
        self._debug_dir = Path(__file__).parent.parent / "debug"
        self._debug_dir.mkdir(parents=True, exist_ok=True)

        self.output_dir.mkdir(parents=True, exist_ok=True)

    # ── helpers ────────────────────────────────────────────

    def _diagnostic(self, tag: str) -> None:
        """Guarda screenshot + dump UIA en debug/ ante fallos."""
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{ts}_{tag}"
        try:
            import pyautogui
            ss_path = self._debug_dir / f"{name}.png"
            pyautogui.screenshot(str(ss_path))
            log.info("Screenshot guardado: %s", ss_path)
        except Exception:
            pass
        try:
            tree_path = self._debug_dir / f"{name}.txt"
            root = uia.GetRootControl()
            tree = _dump_uia_tree(root, max_depth=8)
            tree_path.write_text(tree, encoding="utf-8")
            log.info("Árbol UIA guardado: %s", tree_path)
        except Exception:
            pass

    def _retry(self, fn, *args, **kwargs):
        last_err = None
        for attempt in range(1, self.retry_attempts + 2):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                last_err = e
                log.warning("Intento %d/%d falló: %s", attempt, self.retry_attempts + 1, e)
                if attempt <= self.retry_attempts:
                    time.sleep(attempt * 1.0)
        self._diagnostic("retry_exhausted")
        raise last_err  # type: ignore[misc]

    def _find_control(
        self,
        parent: uia.Control,
        condition: dict,
        timeout: float = 5,
    ) -> uia.Control:
        """Busca un control hijo recursivamente por criterios con timeout."""
        control_type = condition.get("control_type", "")
        name = condition.get("name")
        auto_id = condition.get("auto_id")
        class_name = condition.get("class_name")

        def _match(c: uia.Control) -> bool:
            if auto_id and c.AutomationId != auto_id:
                return False
            if name and c.Name != name:
                return False
            if class_name and c.ClassName != class_name:
                return False
            if control_type and c.ControlTypeName != control_type:
                return False
            return bool(auto_id or name or class_name or control_type)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for child in self._collect_children(parent):
                if _match(child):
                    return child
            time.sleep(0.3)

        raise RuntimeError(f"Control no encontrado: {condition}")

    def _find_control_with_child(
        self,
        parent: uia.Control,
        child_criteria: dict,
        timeout: float = 5,
    ) -> uia.Control:
        """Busca un control (recursivamente) que tenga un hijo que cumpla child_criteria."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for candidate in self._collect_children(parent):
                try:
                    for child in candidate.GetChildren():
                        match = True
                        if "name" in child_criteria:
                            if child.Name != child_criteria["name"]:
                                match = False
                        if "auto_id" in child_criteria:
                            if child.AutomationId != child_criteria["auto_id"]:
                                match = False
                        if "control_type" in child_criteria:
                            if child.ControlTypeName != child_criteria["control_type"]:
                                match = False
                        if match:
                            return candidate
                except Exception:
                    continue
            time.sleep(0.3)
        raise RuntimeError(f"Control con hijo no encontrado: {child_criteria}")

    def _find_control_anywhere(
        self,
        condition: dict,
        timeout: float = 5,
    ) -> uia.Control:
        """Busca el control primero en main_window, luego en todas las ventanas top-level."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return self._find_control(self.main_window, condition, timeout=1)
            except RuntimeError:
                pass
            try:
                root = uia.GetRootControl()
                for w in root.GetChildren():
                    if w.ControlTypeName == "WindowControl":
                        try:
                            return self._find_control(w, condition, timeout=1)
                        except RuntimeError:
                            continue
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError(f"Control no encontrado en ningún nivel: {condition}")

    def _find_control_with_child_anywhere(
        self,
        child_criteria: dict,
        timeout: float = 5,
    ) -> uia.Control:
        """Busca un control con hijo que cumpla child_criteria, en main_window y root."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return self._find_control_with_child(
                    self.main_window, child_criteria, timeout=1
                )
            except RuntimeError:
                pass
            try:
                root = uia.GetRootControl()
                for w in root.GetChildren():
                    if w.ControlTypeName == "WindowControl":
                        try:
                            return self._find_control_with_child(
                                w, child_criteria, timeout=1
                            )
                        except RuntimeError:
                            continue
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError(f"Control con hijo no encontrado en ningún nivel: {child_criteria}")

    def _traer_al_frente(self, control: uia.Control | None = None) -> bool:
        """
        Pone en primer plano la ventana top-level que contiene `control`
        (por defecto la ventana principal).

        Control.Click() hace clic en coordenadas de pantalla: si otra
        ventana tapa a MirSpiro, el clic cae sobre esa otra ventana y no
        pasa nada. Además Windows no deja que un proceso lanzado en
        segundo plano (ej. desde el Programador de tareas) tome el foco
        por sí solo, así que MirSpiro puede abrir DETRÁS de lo que esté
        en pantalla. Incidente 2026-09-23: el modal de suscripción quedó
        tapado por otra ventana, los clics en BtnContinue no llegaron, el
        log dijo "cerrado" y el modal siguió bloqueando la ventana
        principal (ni siquiera cerraba la app al final).
        """
        ctrl = control or self.main_window
        if ctrl is None:
            return False
        try:
            top = ctrl.GetTopLevelControl() or ctrl
            hwnd = top.NativeWindowHandle
            for intento in range(3):
                if uia.GetForegroundWindow() == hwnd:
                    return True
                if intento == 1:
                    # SetForegroundWindow falla si nuestro proceso no tiene
                    # el foco; un toque de ALT levanta ese bloqueo de Windows.
                    pyautogui.press("alt")
                top.SetActive(waitTime=0.3)
            if uia.GetForegroundWindow() == hwnd:
                return True
            log.warning("No se pudo traer al frente la ventana '%s'", top.Name)
        except Exception as e:
            log.warning("Error al traer MirSpiro al frente: %s", e)
        return False

    @staticmethod
    def _collect_children(parent, max_depth=10, _depth=0, _results=None):
        """Recolecta todos los controles hijos recursivamente."""
        if _results is None:
            _results = []
        if _depth >= max_depth:
            return _results
        for child in parent.GetChildren():
            _results.append(child)
            MirSpiroAutomation._collect_children(child, max_depth, _depth + 1, _results)
        return _results

    # ── 1. Conexión / apertura ────────────────────────────

    def pantalla_bloqueada(self) -> bool:
        """
        Detecta si la sesión de Windows está bloqueada (pantalla de bloqueo).

        Con la sesión bloqueada, Windows no entrega input sintético
        (mouse/teclado, ni SendKeys de UIA) a las aplicaciones del
        escritorio interactivo — toda la automatización de MirSpiro
        queda inutilizada hasta que alguien desbloquee la sesión.

        Incidente 2026-09-03/04: la sesión quedó bloqueada durante la
        corrida de las 21:00 y el bot agotó 15-28 min reintentando cada
        paciente (0% éxito) antes de rendirse, sin ninguna señal clara
        de la causa real. Este chequeo permite fallar rápido y con un
        mensaje explícito en vez de agotar el lote completo en vano.

        Incidente 2026-09-15: este chequeo devolvió False mientras la
        pantalla SÍ estaba bloqueada (confirmado por screenshot), dejando
        que 5 pacientes fallaran antes de que el circuit breaker genérico
        cortara la corrida. La causa probable: la enumeración de UIA
        (uia.GetRootControl().GetChildren()) es una llamada COM pesada que
        puede fallar transitoriamente, y el try/except silencioso lo
        interpretaba como "no bloqueada". Se agregó un chequeo primario
        vía API nativa de Windows (proceso en primer plano).

        Incidente 2026-09-19: ese chequeo nativo TAMBIÉN falló en
        silencio (confirmado de nuevo por screenshot) porque las llamadas
        ctypes no declaraban argtypes/restype — en Windows de 64 bits un
        HWND/HANDLE es un puntero de 64 bits, y sin esa declaración
        ctypes asume el default de 32 bits y trunca el valor sin lanzar
        excepción, así que OpenProcess terminaba recibiendo un handle
        basura y fallando silenciosamente. Los bindings ahora declaran
        argtypes/restype explícitamente a nivel de módulo (_user32/_kernel32).
        """
        try:
            if _user32 is not None and _kernel32 is not None:
                hwnd = _user32.GetForegroundWindow()
                if hwnd:
                    pid = _wt.DWORD()
                    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                    hproc = _kernel32.OpenProcess(
                        PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
                    )
                    if hproc:
                        try:
                            buf = ctypes.create_unicode_buffer(260)
                            size = _wt.DWORD(260)
                            ok = _kernel32.QueryFullProcessImageNameW(
                                hproc, 0, buf, ctypes.byref(size)
                            )
                            if ok:
                                exe_name = buf.value.lower()
                                if "lockapp.exe" in exe_name or "logonui.exe" in exe_name:
                                    return True
                        finally:
                            _kernel32.CloseHandle(hproc)
        except Exception:
            pass

        # Respaldo: método anterior por UIA, con reintentos por si la
        # enumeración falla transitoriamente (COM/threading).
        #
        # Incidente 2026-09-30: aparece otra variante más, 'LockScreenBackstopFrame'
        # (una ventana de respaldo/transición, probablemente ligada a
        # desconexiones de la sesión de AnyDesk visible en la barra de
        # tareas de esta máquina), distinta de 'Windows.UI.Core.CoreWindow'.
        # Con ella presente, el input tampoco llega a MirSpiro aunque esta
        # ventana en particular no sea la que tiene el foco — así que
        # cualquier clase que contenga "lockscreen" cuenta como bloqueo,
        # sin exigir además que tenga el foco.
        for intento in range(3):
            try:
                for w in uia.GetRootControl().GetChildren():
                    class_name = (w.ClassName or "")
                    if class_name == "Windows.UI.Core.CoreWindow":
                        name = (w.Name or "").lower()
                        if "bloqueo" in name or "lock" in name:
                            return True
                    elif "lockscreen" in class_name.lower():
                        return True
                return False
            except Exception:
                time.sleep(0.3)
        return False

    def conectar(self, timeout: float = 30) -> None:
        """Inicia MirSpiro, cierra el modal de suscripción y localiza la ventana principal."""
        if self.pantalla_bloqueada():
            raise RuntimeError(
                "La sesión de Windows está bloqueada (pantalla de bloqueo). "
                "No es posible automatizar MirSpiro (mouse/teclado) hasta "
                "que alguien desbloquee la sesión."
            )

        title_re = self.selectors["main_window_title"]

        if self.executable_path:
            # Si alguien dejó MirSpiro abierto, lanzar otra instancia encima
            # deja al bot agarrado a la ventana vieja mientras el modal de
            # suscripción de la nueva aparece y desaparece: el clic en
            # BtnContinue revienta con un COMError y se pierde la corrida
            # entera (incidente 2026-09-29: 31 pacientes sin procesar).
            # Se cierra la instancia previa para arrancar siempre limpio.
            if self._mirspiro_en_ejecucion():
                log.warning(
                    "MirSpiro ya estaba abierto al iniciar; cerrándolo para arrancar limpio"
                )
                self.main_window = self._buscar_ventana_principal(title_re, timeout=3)
                self.cerrar_app()
                self.main_window = None
                time.sleep(2)

            log.info("Iniciando MirSpiro desde %s", self.executable_path)
            import subprocess
            subprocess.Popen(self.executable_path)
        else:
            log.info("Conectando a MirSpiro ya en ejecución…")

        # ── Localizar ventana principal primero ──
        self.main_window = self._buscar_ventana_principal(title_re, timeout)

        if not self.main_window:
            raise RuntimeError(f"No se encontró ventana con título '{title_re}'")
        log.info("Ventana principal: '%s'", self.main_window.Name)
        self._traer_al_frente()

        # ── Cerrar Banner de versión gratuita (UIA) ──
        log.info("Cerrando banner de versión gratuita…")
        self._cerrar_startup_modal()
        log.info("Banner procesado, continuando…")

    @staticmethod
    def _buscar_ventana_principal(title_re: str, timeout: float) -> uia.Control | None:
        """Espera hasta `timeout` s a que exista la ventana principal de MirSpiro."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                for w in uia.GetRootControl().GetChildren():
                    if w.ControlTypeName == "WindowControl" and title_re in (w.Name or ""):
                        return w
            except Exception:
                pass
            time.sleep(0.5)
        return None

    # ── 1a. Cierre del Banner de versión gratuita ────────

    def _cerrar_startup_modal(self) -> None:
        """
        Cierra el modal de suscripción inicial usando UIA.

        La app renderiza el modal como una WindowControl hija de la
        ventana principal, con un botón DesertImagelessButton
        AutoId='BtnContinue' (TextBlock hijo 'Continuar').
        El timer interno de ~10s impide interactuar antes.

        Busca en TODAS las ventanas top-level como respaldo si el modal
        no aparece como hijo de main_window.
        """
        sel = self.selectors
        wait_time = sel.get("startup_wait", 10)
        log.info("Esperando %ds a que el modal sea interactuable…", wait_time)
        time.sleep(wait_time)

        # Buscar en main_window y root simultáneamente (el modal puede estar en cualquier nivel)
        self._cerrar_modal_suscripcion()

    def _cerrar_modal_suscripcion(self) -> None:
        """Cierra el modal de suscripción (BtnContinue) si está presente."""
        sel = self.selectors
        try:
            btn = self._find_control_anywhere(
                {"auto_id": sel["continue_button_auto_id"]},
                timeout=8,
            )
            log.info("Click en 'Continuar' (BtnContinue)")
            self._traer_al_frente(btn)
            btn.Click()
            time.sleep(1)

            # Verificar que desapareció — reintentar si sigue abierto
            for _ in range(2):
                try:
                    btn = self._find_control_anywhere(
                        {"auto_id": sel["continue_button_auto_id"]},
                        timeout=3,
                    )
                except RuntimeError:
                    log.info("Modal de suscripción cerrado")
                    return
                log.warning("BtnContinue sigue presente, reintentando clic…")
                self._traer_al_frente(btn)
                btn.Click()
                time.sleep(1)
            try:
                self._find_control_anywhere(
                    {"auto_id": sel["continue_button_auto_id"]},
                    timeout=2,
                )
            except RuntimeError:
                log.info("Modal de suscripción cerrado")
                return
            log.error("El modal de suscripción sigue abierto tras 3 clics en BtnContinue")
            self._diagnostic("modal_suscripcion_no_cierra")
            return
        except RuntimeError:
            log.info("BtnContinue no encontrado por UIA")
        except Exception as e:
            # El botón puede desaparecer entre encontrarlo y hacer clic; UIA
            # lanza entonces un COMError, que no debe tumbar todo el módulo.
            log.warning("Error de UIA al cerrar el modal de suscripción: %s", e)

        # Último recurso: pyautogui sobre coordenadas del modal (top-level window)
        import pyautogui
        try:
            root = uia.GetRootControl()
            for w in root.GetChildren():
                if w.ControlTypeName == "WindowControl" and not w.Name:
                    try:
                        btn = self._find_control(
                            w, {"auto_id": sel["continue_button_auto_id"]}, timeout=1
                        )
                        rect = btn.BoundingRectangle
                        if rect and rect.width() > 0 and rect.height() > 0:
                            cx = (rect.left + rect.right) // 2
                            cy = (rect.top + rect.bottom) // 2
                            pyautogui.click(cx, cy)
                            time.sleep(1)
                            log.info("Modal cerrado (fallback coordenadas de BtnContinue)")
                        else:
                            log.debug(
                                "BtnContinue encontrado pero sin tamaño visible (rect=%s), "
                                "ignorando para no hacer clic en (0,0)",
                                rect,
                            )
                        return
                    except RuntimeError:
                        continue
        except Exception:
            pass
        log.warning("No se pudo cerrar el modal de suscripción")

    # ── 2. Búsqueda de paciente ───────────────────────────

    def buscar_paciente(self, cedula: str) -> None:
        """Escribe la cédula en el campo 'Buscar pacientes' y presiona Enter.

        Limpia el campo usando el ClearButton (AutoId='ClearButton', hijo
        de ptbSearch) en vez de coordenadas fijas.
        """
        sel = self.selectors
        log.info("Buscando paciente %s…", cedula)

        # 1. Traer MirSpiro al frente y enfocar el campo de búsqueda
        import pyautogui
        self._traer_al_frente()
        try:
            self.main_window.SetFocus()
            time.sleep(0.2)
        except Exception:
            pass
        self._asegurar_pantalla_inicio()
        search = self._retry(self._find_search_field, sel)
        try:
            search.SetFocus()
        except Exception:
            search.Click()
        time.sleep(0.2)

        # 2. Limpiar vía ClearButton (UIA)
        try:
            clear_btn = self._find_control(
                search,
                {"auto_id": sel["clear_button_auto_id"]},
                timeout=2,
            )
            log.debug("Click en ClearButton")
            clear_btn.Click()
            time.sleep(0.1)
        except RuntimeError:
            log.debug("ClearButton no encontrado, campo posiblemente vacío")

        # 3. Doble limpieza por teclado (por si ClearButton falla o el foco se perdió)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.05)
        pyautogui.press("delete")
        time.sleep(0.1)

        # 4. Enviar cédula carácter por carácter (MirSpiro necesita pausa entre teclas)
        for ch in cedula:
            search.SendKeys(ch, waitTime=self.typing_delay)

        search.SendKeys("{ENTER}")
        time.sleep(0.3)
        log.info("Búsqueda ejecutada para %s", cedula)

    def _asegurar_pantalla_inicio(self) -> None:
        """Garantiza que la app esté en 'Inicio' (donde vive ptbSearch).

        El 2026-10-14 el cierre del banner falló y la app quedó en 'Ajustes':
        ptbSearch no existe allí y todos los reintentos fallaron. Si el campo
        de búsqueda no está, se pulsa el botón 'Inicio' del menú principal.
        """
        aid = self.selectors["search_field_auto_id"]
        try:
            self._find_control(self.main_window, {"auto_id": aid}, timeout=2)
            return
        except RuntimeError:
            pass

        log.warning("ptbSearch no visible; navegando a 'Inicio'…")
        self._cerrar_modal_suscripcion()
        try:
            inicio = self._find_control_with_child(
                self.main_window, {"name": "Inicio"}, timeout=3
            )
            inicio.Click()
            time.sleep(1.5)
            self._find_control(self.main_window, {"auto_id": aid}, timeout=5)
            log.info("Pantalla 'Inicio' restablecida")
        except RuntimeError:
            log.warning("No se pudo restablecer la pantalla 'Inicio'")

    def _find_search_field(self, sel: dict) -> uia.Control:
        aid = sel.get("search_field_auto_id")
        if aid:
            return self._find_control(self.main_window, {"auto_id": aid})
        return self._find_control(self.main_window, {"control_type": "EditControl"})

    # ── 3. Imprimir → Guardar PDF ─────────────────────────

    def exportar_pdf(self, cedula: str, fecha: date | None = None) -> str:
        sel = self.selectors
        pdf_name = _build_pdf_filename(cedula, fecha)
        pdf_path = self.output_dir / pdf_name
        log.info("Exportando PDF: %s", pdf_path)

        self._click_imprimir(sel)
        self._esperar_modal_impresion()
        self._click_guardar_pdf()
        self._guardar_como(pdf_path, sel)
        self._cerrar_modal_impresion()

        if not pdf_path.exists():
            raise RuntimeError(f"No se generó el PDF: {pdf_path}")
        if pdf_path.stat().st_size == 0:
            pdf_path.unlink(missing_ok=True)
            raise RuntimeError(f"PDF vacío: {pdf_path}")

        log.info("PDF OK: %s (%d bytes)", pdf_path, pdf_path.stat().st_size)
        return str(pdf_path.resolve())

    def _click_imprimir(self, sel: dict) -> None:
        """Click en 'Imprimir' (printButton) — Invoke si disponible, fallback a Click."""
        # Asegurar que ningún modal esté bloqueando la ventana principal
        self._cerrar_modal_suscripcion()

        btn = self._retry(
            self._find_control,
            self.main_window,
            {"auto_id": sel["print_button_auto_id"]},
        )
        # Intentar Invoke pattern primero (más fiable para controles custom)
        try:
            import uiautomation as uia
            pattern = btn.GetPattern(uia.PatternID.Invoke)
            if pattern:
                pattern.Invoke()
                log.info("Invoke en 'Imprimir' (printButton)")
            else:
                btn.Click()
                log.info("Click en 'Imprimir' (printButton)")
        except Exception:
            btn.Click()
            log.info("Click en 'Imprimir' (printButton)")
        time.sleep(2)

        # Volcado diagnóstico para ver qué abrió el clic
        self._dump_arbol_actual("post_click_imprimir")

    def _dump_arbol_actual(self, tag: str) -> None:
        """Guarda volcado UIA del escritorio para diagnóstico."""
        try:
            root = uia.GetRootControl()
            ts = time.strftime("%Y%m%d_%H%M%S")
            tree = _dump_uia_tree(root, max_depth=6)
            path = self._debug_dir / f"{ts}_{tag}.txt"
            path.write_text(tree, encoding="utf-8")
            log.debug("Volcado UIA guardado: %s", path)
        except Exception as exc:
            log.debug("No se pudo guardar volcado UIA: %s", exc)

    def _esperar_modal_impresion(self) -> None:
        """Espera a que el modal de impresión esté presente (savePdfBtn visible)."""
        log.info("Esperando modal de impresión…")
        self._find_control_anywhere(
            {"auto_id": self.selectors["save_pdf_auto_id"]},
            timeout=15,
        )
        log.debug("Modal de impresión detectado (savePdfBtn visible)")

    def _click_guardar_pdf(self) -> None:
        """Click en 'Guardar PDF' (AutoId='savePdfBtn') dentro del modal de impresión vía UIA.

        El botón existe en el árbol UIA desde que se abre el modal, pero
        queda deshabilitado (IsEnabled=False) mientras la vista previa del
        examen todavía está cargando (spinner visible); un clic en ese
        estado no hace nada y el diálogo "Guardar como" nunca aparece.
        Hay que esperar a que se habilite, no solo a que exista.
        """
        deadline = time.monotonic() + 15
        btn = self._find_control_anywhere(
            {"auto_id": self.selectors["save_pdf_auto_id"]},
            timeout=5,
        )
        while not btn.IsEnabled and time.monotonic() < deadline:
            time.sleep(0.3)
            btn = self._find_control_anywhere(
                {"auto_id": self.selectors["save_pdf_auto_id"]},
                timeout=2,
            )
        if not btn.IsEnabled:
            raise RuntimeError(
                "savePdfBtn siguió deshabilitado tras esperar "
                "(vista previa del examen no terminó de cargar)"
            )
        btn.Click()
        log.info("Click en 'Guardar PDF' (savePdfBtn)")

        # Verificación post-clic: esperar que el diálogo nativo aparezca
        # (se confirma en _guardar_como)
        time.sleep(1)

    def _guardar_como(self, pdf_path: Path, sel: dict) -> None:
        """
        Maneja el diálogo "Guardar como" de Windows.

        1. Elimina PDF existente para evitar diálogo de sobrescritura.
        2. Espera a que aparezca el diálogo (busca en main_window y root).
        3. Trae el diálogo al frente antes de escribir.
        4. Escribe la ruta completa vía pyautogui (el EditControl del nombre
           de archivo está muy anidado dentro del diálogo nativo de Windows).
        5. Hace clic en "Guardar" (ButtonControl AutoId='1') vía UIA.
        6. Si aparece confirmación de sobrescritura, la acepta automáticamente.
        """
        import pyautogui
        import ctypes

        # Eliminar PDF existente para evitar diálogo de sobrescritura
        if pdf_path.exists():
            pdf_path.unlink()
            log.debug("PDF existente eliminado: %s", pdf_path)

        log.info("Esperando diálogo Guardar como…")

        # Buscar el diálogo en main_window y root (es una ventana top-level)
        dlg = self._find_control_anywhere(
            {"name": "Guardar como", "control_type": "WindowControl"},
            timeout=10,
        )
        log.debug("Diálogo Guardar como detectado")

        # Traer el diálogo al frente usando la HWND nativa
        try:
            handle = dlg.NativeWindowHandle
            if handle:
                ctypes.windll.user32.SetForegroundWindow(handle)
                time.sleep(0.3)
        except Exception:
            pass

        time.sleep(0.5)

        # Escribir ruta (pyautogui — el EditControl del nombre está dentro
        # de DUIViewWndClassName → HWNDView → ... difícil de localizar)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.2)
        pyautogui.typewrite(str(pdf_path.resolve()), interval=0.02)
        time.sleep(0.3)

        # Click "Guardar" vía UIA (AutoId='1'), buscar en root como fallback
        try:
            guardar_btn = self._find_control_anywhere(
                {"auto_id": "1", "control_type": "ButtonControl"},
                timeout=3,
            )
            guardar_btn.Click()
            log.debug("Click en Guardar vía UIA")
        except RuntimeError:
            log.warning("Botón Guardar no encontrado por UIA, fallback a Enter")
            pyautogui.press("enter")

        time.sleep(1)

        # Si aparece diálogo de confirmación de sobrescritura, aceptarlo
        try:
            confirm = self._find_control_anywhere(
                {"name": "Confirmar guardar como", "control_type": "WindowControl"},
                timeout=2,
            )
            log.info("Diálogo de sobrescritura detectado, aceptando…")
            si_btn = self._find_control_anywhere(
                {"auto_id": "6", "control_type": "ButtonControl"},
                timeout=2,
            )
            si_btn.Click()
            time.sleep(1)
        except RuntimeError:
            pass

    def _cerrar_modal_impresion(self) -> None:
        """
        Cierra el modal de impresión haciendo clic en 'Cancelar' vía UIA.

        Localiza el DesertImagelessButton cuyo TextBlock hijo tiene
        Name='Cancelar', en main_window o ventanas top-level.
        Verifica que el modal desaparezca del árbol tras el clic.
        """
        sel = self.selectors

        cancel_btn = self._find_control_with_child_anywhere(
            {"name": sel["cancel_button_child_name"]},
            timeout=5,
        )
        log.info("Click en 'Cancelar' del modal de impresión")
        cancel_btn.Click()
        time.sleep(1)

        # Verificar que savePdfBtn ya no esté visible (modal cerrado)
        try:
            self._find_control_anywhere(
                {"auto_id": sel["save_pdf_auto_id"]},
                timeout=3,
            )
            raise RuntimeError(
                "El modal de impresión sigue presente tras hacer clic en Cancelar"
            )
        except RuntimeError as e:
            if "sigue presente" in str(e):
                self._diagnostic("modal_no_cerrado")
                raise
            pass

        log.info("Modal de impresión cerrado correctamente")

    # ── 4. Mensajes y diálogos internos (MirMessageBox) ────

    def _confirmar_message_box(self) -> None:
        """Hace clic en CONFIRMAR (leftButton) del MirMessageBox global."""
        sel = self.selectors
        msgbox = self._find_control(
            self.main_window,
            {"auto_id": sel["message_box_auto_id"]},
            timeout=3,
        )
        confirm = self._find_control(
            msgbox,
            {"auto_id": sel["message_box_confirm_auto_id"]},
            timeout=2,
        )
        confirm.Click()
        log.debug("MirMessageBox: clic en CONFIRMAR")

    def _cancelar_message_box(self) -> None:
        """Hace clic en CANCELAR (rightButton) del MirMessageBox global."""
        sel = self.selectors
        msgbox = self._find_control(
            self.main_window,
            {"auto_id": sel["message_box_auto_id"]},
            timeout=3,
        )
        cancel = self._find_control(
            msgbox,
            {"auto_id": sel["message_box_cancel_auto_id"]},
            timeout=2,
        )
        cancel.Click()
        log.debug("MirMessageBox: clic en CANCELAR")

    # ── 5. Verificaciones ─────────────────────────────────

    def _paciente_encontrado(self) -> bool:
        """
        Verifica si la búsqueda encontró un paciente.

        Estrategias (cualquiera indica éxito):
        A. El botón printButton está habilitado.
        B. NO aparece ninguno de los textos de "sin resultados"
           Y el search field está vacío (indicando que se limpió tras búsqueda exitosa).
        """
        sel = self.selectors

        # Estrategia A: printButton habilitado
        try:
            btn = self._find_control(
                self.main_window,
                {"auto_id": sel["print_button_auto_id"]},
                timeout=3,
            )
            if btn.IsEnabled:
                return True
        except Exception:
            pass

        # Estrategia B: verificar que NO haya textos de "sin resultados"
        #               y que el campo de búsqueda tenga contenido
        try:
            for no_result_text in sel.get("no_results_texts", []):
                try:
                    self._find_control(
                        self.main_window,
                        {"name": no_result_text},
                        timeout=1,
                    )
                    return False
                except RuntimeError:
                    continue

            # Confirmación adicional: el search field debería tener texto
            try:
                search = self._find_search_field(sel)
                if search.Name or search.GetValuePattern().Value:
                    return True
            except Exception:
                pass

            return False
        except Exception:
            return False

    # ── 6. Flujo completo ─────────────────────────────────

    def procesar_paciente(self, cedula: str, fecha: date | None = None) -> dict:
        """Busca paciente, exporta PDF y cierra modal. Requiere conectar() antes."""
        result: dict = {"success": False, "pdf_path": None, "error": None}
        try:
            self.buscar_paciente(cedula)
            time.sleep(0.5)
            if not self._paciente_encontrado():
                raise RuntimeError("Paciente no encontrado en MirSpiro")
            pdf_path = self.exportar_pdf(cedula, fecha)
            result["success"] = True
            result["pdf_path"] = pdf_path
        except Exception as e:
            log.exception("Error con paciente %s: %s", cedula, e)
            self._diagnostic(f"error_{cedula}")
            result["error"] = str(e)
        return result

    def limpiar_estado(self) -> None:
        """Intenta cerrar modales abiertos para dejar la app en estado base.

        Es limpieza de "mejor esfuerzo" entre reintentos: nunca debe
        propagar una excepción, o abortaría el lote completo de pacientes
        por un fallo aislado al cerrar un modal.
        """
        try:
            self._limpiar_estado_impl()
        except Exception as e:
            log.warning("limpiar_estado falló (ignorado): %s", e)

    def _limpiar_estado_impl(self) -> None:
        time.sleep(0.5)

        presses = 3
        while presses > 0:
            pyautogui.press("escape")
            time.sleep(0.5)
            presses -= 1

        try:
            cancel_btn = self._find_control_with_child(
                self.main_window,
                {"name": self.selectors["cancel_button_child_name"]},
                timeout=2,
            )
            cancel_btn.Click()
            time.sleep(0.5)
        except RuntimeError:
            pass

        try:
            msgbox = self._find_control(
                self.main_window,
                {"auto_id": self.selectors["message_box_auto_id"]},
                timeout=1,
            )
            cancel = self._find_control(
                msgbox,
                {"auto_id": self.selectors["message_box_cancel_auto_id"]},
                timeout=1,
            )
            cancel.Click()
            time.sleep(0.3)
        except RuntimeError:
            pass

        # Cerrar diálogo "Guardar como" colgado (top-level)
        try:
            dlg = self._find_control_anywhere(
                {"name": "Guardar como", "control_type": "WindowControl"},
                timeout=2,
            )
            cerrar = self._find_control_anywhere(
                {"auto_id": "2", "control_type": "ButtonControl"},
                timeout=1,
            )
            cerrar.Click()
            time.sleep(0.5)
            log.info("Diálogo Guardar como colgado cerrado")
        except RuntimeError:
            pass

        log.info("Estado limpiado después de fallo")

    def _matar_mirspiro(self) -> None:
        """Mata todos los procesos de MirSpiro vía taskkill."""
        import subprocess
        log.info("Matando procesos de MirSpiro…")
        try:
            subprocess.run(
                ["taskkill", "/f", "/im", "MIR Spiro.exe"],
                capture_output=True, timeout=10,
            )
        except subprocess.TimeoutExpired:
            log.warning("taskkill agotó tiempo de espera")
        except Exception as e:
            log.warning("Error al matar MirSpiro: %s", e)
        time.sleep(2)

    def reiniciar(self) -> bool:
        """
        Mata MirSpiro, lo relanza desde cero y reconecta.
        Retorna True si se recuperó exitosamente.
        """
        log.info("=== REINICIANDO MirSpiro ===")
        self._matar_mirspiro()
        self.main_window = None
        time.sleep(2)
        try:
            self.conectar()
            log.info("MirSpiro reiniciado exitosamente")
            return True
        except Exception as e:
            log.error("Error al reiniciar MirSpiro: %s", e)
            self._diagnostic("reinicio_fail")
            return False

    @staticmethod
    def _mirspiro_en_ejecucion() -> bool:
        import subprocess
        # Se compara en bytes: tasklist responde en el codepage OEM de la
        # consola ("INFORMACIÓN: no hay tareas…"), que no es UTF-8 y rompía
        # la decodificación con PYTHONUTF8=1.
        try:
            out = subprocess.run(
                ["tasklist", "/fi", "imagename eq MIR Spiro.exe", "/nh"],
                capture_output=True, timeout=10,
            ).stdout
            return b"MIR Spiro.exe" in (out or b"")
        except Exception:
            return False

    def cerrar_app(self) -> None:
        """
        Cierra MirSpiro y verifica que el proceso terminó.

        En la versión gratuita, cerrar la ventana vuelve a mostrar el modal
        de suscripción y la app no sale hasta pulsar "Continuar". Si
        MirSpiro queda abierto, la corrida del día siguiente arranca sobre
        esa instancia vieja con el modal encima, así que como último
        recurso se fuerza el cierre.
        """
        if self.main_window:
            try:
                self._traer_al_frente()
                self.main_window.GetWindowPattern().Close()
            except Exception:
                pass

            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if not self._mirspiro_en_ejecucion():
                    log.info("MirSpiro cerrado")
                    return
                try:
                    btn = self._find_control_anywhere(
                        {"auto_id": self.selectors["continue_button_auto_id"]},
                        timeout=1,
                    )
                    log.info("Modal de suscripción al cerrar: click en 'Continuar'")
                    self._traer_al_frente(btn)
                    btn.Click()
                except Exception:
                    # Sin modal a la vista y la app sigue viva: el Close
                    # anterior lo bloqueó un modal que ya se cerró; repetirlo.
                    try:
                        self.main_window.GetWindowPattern().Close()
                    except Exception:
                        pass
                time.sleep(1)

        if self._mirspiro_en_ejecucion():
            log.warning("MirSpiro no se cerró por las buenas; forzando cierre")
            self._matar_mirspiro()
