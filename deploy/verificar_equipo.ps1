<#
.SYNOPSIS
  Chequeo de solo lectura de que este equipo puede correr el bot.
  No modifica nada. Termina con código 1 si hay algún chequeo en FALLO.

  Uso: powershell -ExecutionPolicy Bypass -File deploy\verificar_equipo.ps1
#>

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$fallos = 0

function Resultado($estado, $mensaje) {
    $color = @{ OK = "Green"; AVISO = "Yellow"; FALLO = "Red" }[$estado]
    Write-Host ("[{0,-5}] {1}" -f $estado, $mensaje) -ForegroundColor $color
    if ($estado -eq "FALLO") { $script:fallos++ }
}

# ── Python ──
$python = Join-Path $repo "venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $python) {
    Resultado FALLO "Python no encontrado (ni venv\ ni PATH)"
} else {
    $ver = & $python -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ([version]$ver -ge [version]"3.10") { Resultado OK "Python $ver ($python)" }
    else { Resultado FALLO "Python $ver; se requiere 3.10+" }

    $faltan = & $python -c @"
import importlib.util
mods = ['selenium','pandas','openpyxl','python_calamine','dotenv','uiautomation','pyautogui']
print(','.join(m for m in mods if importlib.util.find_spec(m) is None))
"@
    if ($LASTEXITCODE -ne 0) { Resultado FALLO "No se pudo verificar los paquetes de Python" }
    elseif ($faltan) { Resultado FALLO "Faltan paquetes: $faltan (pip install -r requirements.txt)" }
    else { Resultado OK "Dependencias de requirements.txt instaladas" }
}

# ── Chrome ──
$chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($chrome) { Resultado OK "Chrome: $chrome" } else { Resultado FALLO "Chrome no instalado" }

# ── .env ──
$envPath = Join-Path $repo ".env"
if (-not (Test-Path $envPath)) {
    Resultado FALLO ".env no existe (copiar .env.example y completar)"
} else {
    $vars = @{}
    Get-Content $envPath | ForEach-Object {
        if ($_ -match '^\s*([A-Z_]+)\s*=\s*(.*)$') { $vars[$Matches[1]] = $Matches[2].Trim() }
    }
    $req = "URL_NUBE","URL_REPORTE","USUARIO","PASSWORD","SEDE_LOCAL","MIRSPIRO_EXE",
           "EMAIL_REMITENTE","EMAIL_PASSWORD","EMAIL_DESTINATARIOS"
    $vacias = $req | Where-Object { -not $vars[$_] }
    if ($vacias) { Resultado FALLO ".env con variables vacías: $($vacias -join ', ')" }
    else { Resultado OK ".env completo (SEDE_LOCAL=$($vars['SEDE_LOCAL']))" }

    if ($vars["MIRSPIRO_EXE"]) {
        if (Test-Path $vars["MIRSPIRO_EXE"]) { Resultado OK "MirSpiro: $($vars['MIRSPIRO_EXE'])" }
        else { Resultado FALLO "MIRSPIRO_EXE no existe: $($vars['MIRSPIRO_EXE'])" }
    }
}

# ── Bloqueo de pantalla / suspensión (el bot necesita sesión desbloqueada) ──
$desk = Get-ItemProperty "HKCU:\Control Panel\Desktop" -ErrorAction SilentlyContinue
if ($desk.ScreenSaveActive -eq "1" -and $desk.ScreenSaverIsSecure -eq "1") {
    Resultado AVISO "Protector de pantalla con contraseña activo: bloqueará la sesión"
} else { Resultado OK "Sin protector de pantalla con bloqueo" }

$pol = Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System" -ErrorAction SilentlyContinue
if ($pol.InactivityTimeoutSecs) {
    Resultado AVISO "Política de bloqueo por inactividad: $($pol.InactivityTimeoutSecs)s"
} else { Resultado OK "Sin política de bloqueo por inactividad" }

# Salida de powercfg dependiente del idioma: las dos últimas líneas son AC y DC.
$sal = powercfg /query SCHEME_CURRENT SUB_SLEEP 29f6c1db-86da-48c5-9fdb-f2b67b1f44da
$ac = $sal | Where-Object { $_ -match "0x[0-9a-fA-F]{8}\s*$" } | Select-Object -Last 2 | Select-Object -First 1
if ($ac -match "0x([0-9a-fA-F]{8})\s*$") {
    $seg = [Convert]::ToInt64($Matches[1], 16)
    if ($seg -eq 0) { Resultado OK "Suspensión en corriente: nunca" }
    else { Resultado AVISO "El equipo se suspende tras ${seg}s en corriente; debe estar despierto a las 21:00" }
} else { Resultado AVISO "No se pudo leer la configuración de suspensión (revisar manualmente)" }

# ── Tarea programada ──
$t = Get-ScheduledTask -TaskName "Bot Espirometrias" -ErrorAction SilentlyContinue
if ($t) {
    $i = Get-ScheduledTaskInfo -TaskName "Bot Espirometrias"
    Resultado OK "Tarea registrada. Última ejecución: $($i.LastRunTime), resultado: $($i.LastTaskResult)"
    if ($i.LastTaskResult -notin 0, 267009, 267011) {
        Resultado AVISO "Último resultado distinto de 0; revisar logs\ de esa fecha"
    }
} else {
    Resultado AVISO "Tarea 'Bot Espirometrias' no registrada (deploy\instalar_tarea.ps1)"
}

Write-Host ""
if ($fallos) { Write-Host "$fallos chequeo(s) en FALLO." -ForegroundColor Red; exit 1 }
Write-Host "Equipo listo (revisa los AVISO si los hay)." -ForegroundColor Green
