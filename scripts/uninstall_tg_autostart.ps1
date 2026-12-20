param(
    [string]$TaskName = "ShafaParserTgBot"
)

$ErrorActionPreference = "Stop"

$ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if ($null -ne $ExistingTask) {
    try {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    catch {
    }

    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[OK] Scheduled task '$TaskName' removed from Windows Task Scheduler." -ForegroundColor Green
    }
    catch {
        Write-Host "[ERROR] Failed to unregister task '$TaskName': $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "Tip: Run PowerShell as Administrator if task removal requires elevation." -ForegroundColor Yellow
        exit 1
    }
}
else {
    Write-Host "[INFO] Scheduled task '$TaskName' was not found." -ForegroundColor Yellow
}

try {
    $BotProcesses = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue
    foreach ($Proc in $BotProcesses) {
        if ($null -ne $Proc.CommandLine -and $Proc.CommandLine -match "tg_bot\.py") {
            Stop-Process -Id $Proc.ProcessId -Force -ErrorAction SilentlyContinue
            Write-Host "[OK] Stopped running tg_bot.py process (PID=$($Proc.ProcessId))." -ForegroundColor Green
        }
    }
}
catch {
}
