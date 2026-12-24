$ErrorActionPreference = "Stop"

$TaskName = "JARVIS-API-Daemon"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonW = Join-Path $ProjectDir "venv\Scripts\pythonw.exe"
$Runner = Join-Path $ProjectDir "scripts\run_daemon.py"

if (-not (Test-Path $PythonW)) {
    throw "pythonw.exe nao encontrado em: $PythonW"
}
if (-not (Test-Path $Runner)) {
    throw "run_daemon.py nao encontrado em: $Runner"
}

$UserId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
$QuotedRunner = "`"$Runner`""

$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument $QuotedRunner `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew `
    -RestartCount 5 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$Principal = New-ScheduledTaskPrincipal `
    -UserId $UserId `
    -LogonType Interactive `
    -RunLevel Limited

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Servidor FastAPI headless do J.A.R.V.I.S. (inicia no logon com reinicio automatico)." | Out-Null

Write-Host "Tarefa '$TaskName' registrada com sucesso."
Write-Host "Usuario: $UserId (RunLevel: Limited / Sessao Interativa)"
Write-Host "Executavel: $PythonW $QuotedRunner"
Write-Host "Use: powershell -ExecutionPolicy Bypass -File scripts\jarvis-ctl.ps1 start"
