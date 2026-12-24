param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "stop", "restart", "status", "logs", "uninstall")]
    [string]$Action = "status"
)

$ErrorActionPreference = "SilentlyContinue"
$TaskName = "JARVIS-API-Daemon"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectDir ".env"
$LogFile = Join-Path $ProjectDir "logs\daemon.log"
$PidFile = Join-Path $ProjectDir "logs\daemon.pid"

function Get-JarvisPort {
    if (Test-Path $EnvFile) {
        foreach ($line in (Get-Content $EnvFile)) {
            if ($line -match '^JARVIS_API_PORT=(\d+)\s*$') {
                return [int]$Matches[1]
            }
        }
    }
    return 8000
}

function Get-PortOwnerPid {
    param([int]$Port)
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { return [int]$conn.OwningProcess }
    return $null
}

function Stop-IfJarvisProcess {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
    if ($proc -and ($proc.CommandLine -match 'run_daemon\.py|src\.api\.server')) {
        Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Processo J.A.R.V.I.S. encerrado (PID=$ProcessId)."
    }
}

$Port = Get-JarvisPort

switch ($Action) {
    "start" {
        $owner = Get-PortOwnerPid -Port $Port
        if ($owner) {
            Write-Host "Porta $Port ja esta ocupada pelo PID=$owner. Use 'stop' ou feche o terminal manual antes."
            exit 1
        }
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $task) {
            Write-Host "Tarefa '$TaskName' nao encontrada. Execute scripts\install_daemon.ps1 primeiro."
            exit 1
        }
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 3
        & $MyInvocation.MyCommand.Path "status"
    }
    "stop" {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
        if (Test-Path $PidFile) {
            $savedPid = 0
            if ([int]::TryParse((Get-Content $PidFile -Raw).Trim(), [ref]$savedPid)) {
                Stop-IfJarvisProcess -ProcessId $savedPid
            }
        }
        $owner = Get-PortOwnerPid -Port $Port
        if ($owner) {
            Stop-IfJarvisProcess -ProcessId $owner
        }
        Start-Sleep -Seconds 1
        $stillBusy = Get-PortOwnerPid -Port $Port
        if ($stillBusy) {
            Write-Host "Aviso: porta $Port ainda ocupada por PID=$stillBusy (pode nao ser o daemon)."
            exit 1
        }
        if (Test-Path $PidFile) {
            Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        }
        Write-Host "J.A.R.V.I.S. daemon parado (porta $Port livre)."
    }
    "restart" {
        & $MyInvocation.MyCommand.Path "stop"
        Start-Sleep -Seconds 1
        & $MyInvocation.MyCommand.Path "start"
    }
    "status" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        $taskState = if ($task) { $task.State } else { "Nao instalada" }
        $owner = Get-PortOwnerPid -Port $Port
        Write-Host "Tarefa: $TaskName ($taskState)"
        if ($owner) {
            $p = Get-Process -Id $owner -ErrorAction SilentlyContinue
            $ramMb = if ($p) { [math]::Round($p.WorkingSet64 / 1MB, 1) } else { 0 }
            Write-Host "Porta $Port : ATIVA (PID=$owner, RAM=${ramMb} MB)"
        } else {
            Write-Host "Porta $Port : PARADA"
        }
        if (Test-Path $LogFile) {
            Write-Host "Log: $LogFile"
        }
    }
    "logs" {
        if (-not (Test-Path $LogFile)) {
            Write-Host "Nenhum log encontrado ainda em $LogFile"
            exit 0
        }
        Get-Content -Path $LogFile -Tail 40 -Wait
    }
    "uninstall" {
        & $MyInvocation.MyCommand.Path "stop"
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
        Write-Host "Tarefa '$TaskName' removida do Agendador."
    }
}
