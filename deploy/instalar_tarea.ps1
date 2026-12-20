<#
.SYNOPSIS
  Registra (o reemplaza) la tarea programada "Bot Espirometrias".

.DESCRIPTION
  Configuración fija:
    - Nombre:    Bot Espirometrias
    - Horario:   todos los días a las 21:00
    - Logon:     Interactive (el usuario que ejecuta este script, con sesión
                 iniciada y DESBLOQUEADA: el bot controla mouse y teclado)
    - Nivel:     Highest (requiere ejecutar este script como Administrador)
    - Comando:   <python> main.py, directorio de trabajo = raíz del repo
  Es idempotente: si la tarea ya existe, se reemplaza.

  La ruta del repo se detecta sola (carpeta padre de deploy/). Usa el python
  de .\venv si existe; si no, el `python` del PATH.

  Uso (PowerShell como Administrador):
    powershell -ExecutionPolicy Bypass -File deploy\instalar_tarea.ps1
#>

$ErrorActionPreference = "Stop"

$TaskName = "Bot Espirometrias"
$Hora     = "21:00"

$esAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $esAdmin) {
    throw "Ejecuta este script como Administrador (la tarea usa RunLevel Highest)."
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not (Test-Path (Join-Path $repo "main.py"))) {
    throw "No se encontró main.py en $repo"
}
if (-not (Test-Path (Join-Path $repo ".env"))) {
    throw "Falta $repo\.env. Copia .env.example a .env y complétalo antes de instalar la tarea."
}

$python = Join-Path $repo "venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw "No se encontró Python (ni venv\ ni en el PATH)." }
    $python = $cmd.Source
}

$usuario = "$env:USERDOMAIN\$env:USERNAME"

$accion = New-ScheduledTaskAction -Execute $python -Argument "main.py" -WorkingDirectory $repo
$disparador = New-ScheduledTaskTrigger -Daily -At $Hora
$principal = New-ScheduledTaskPrincipal -UserId $usuario -LogonType Interactive -RunLevel Highest
$config = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3)

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Tarea existente reemplazada."
}

Register-ScheduledTask -TaskName $TaskName -Action $accion -Trigger $disparador `
    -Principal $principal -Settings $config | Out-Null

Write-Host "Tarea '$TaskName' registrada:"
Write-Host "  Usuario : $usuario"
Write-Host "  Horario : todos los días a las $Hora"
Write-Host "  Comando : $python main.py"
Write-Host "  Carpeta : $repo"
Write-Host ""
Write-Host "Recordatorio: a las $Hora la sesión debe estar iniciada y desbloqueada."
Write-Host "Verifica el equipo con: powershell -File deploy\verificar_equipo.ps1"
