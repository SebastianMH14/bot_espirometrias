# Bot Espirometrías — guía para agentes

RPA de CEMDE: descarga reporte de Sunu → genera PDFs en MirSpiro (app de escritorio, UI Automation + pyautogui) → sube los PDFs a Sunu (Selenium). Una instancia por sede (`SEDE_LOCAL`). Detalles de módulos en `README.md`.

## Instalar en un equipo nuevo

Requiere Windows, sesión del usuario iniciada, MirSpiro y Chrome instalados. Pasos:

1. Clonar el repo y, en su raíz:
   ```powershell
   python -m venv venv
   .\venv\Scripts\pip install -r requirements.txt
   copy .env.example .env
   ```
2. Completar `.env` (pedir credenciales al usuario; **nunca** commitearlo ni imprimirlo). Claves por sede: `SEDE_LOCAL` debe coincidir **exactamente** con la columna "SEDE CEMDE" del Excel de Sunu (p. ej. `BELLO`, `SABANETA`, `LAURELES, ANTIOQUIA`, `ALMACENTRO, ANTIOQUIA`). `MIRSPIRO_EXE` es la ruta al `MIR Spiro.exe` de ese equipo.
3. Verificar el equipo (solo lectura): `powershell -ExecutionPolicy Bypass -File deploy\verificar_equipo.ps1`. Corregir todo `FALLO`; los `AVISO` de bloqueo de pantalla/suspensión importan (ver abajo).
4. Instalar la tarea programada (PowerShell **como Administrador**): `powershell -ExecutionPolicy Bypass -File deploy\instalar_tarea.ps1`.
5. Correr los tests: `python -m unittest discover tests`.

## Tarea programada (configuración fija)

- Nombre `Bot Espirometrias`, diaria a las **21:00**, logon Interactive del usuario actual, RunLevel Highest, `python main.py` con directorio de trabajo = raíz del repo, una sola instancia a la vez, límite de 3 h.
- Se define en `deploy/instalar_tarea.ps1` (idempotente: reemplaza la tarea existente). No editar la tarea a mano; cambiar el script.
- **A las 21:00 la sesión debe estar iniciada y desbloqueada y el equipo despierto**: el bot controla mouse y teclado. Una tarea Interactive no arranca (o falla con pantalla bloqueada) si no hay sesión activa. Evitar protector de pantalla con contraseña, bloqueo por inactividad y suspensión.

## Operación

- Ejecución manual: `python main.py` (`--fecha YYYY-MM-DD`, `--desde/--hasta`, `--solo-subir`). Toma el mouse/teclado durante el Módulo 2: no usar el equipo mientras corre.
- Resultados en `data/`, logs en `logs/bot_*.txt`, fallos en `debug/`. El resumen llega por correo.
- Si el Excel trae 0 pacientes para la sede, el bot termina limpio y lo informa: no es un error.
- Si la tarea falla sin generar log, mirar `Get-ScheduledTaskInfo -TaskName "Bot Espirometrias"` (LastTaskResult) antes de tocar el código.
- Diagnóstico de MirSpiro: `explorar_mirspiro.py` vuelca el árbol UIA.
