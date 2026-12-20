param(
    [string]$TaskName = "ShafaParserTgBot",
    [switch]$StartNow
)

$ErrorActionPreference = "Stop"

$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BotScript = Join-Path $ProjectDir "tg_bot.py"

if (-not (Test-Path -LiteralPath $BotScript)) {
    throw "Bot script not found: $BotScript"
}

function Resolve-PythonwPath {
    param([string]$RootDir)

    $VenvCandidates = @(
        (Join-Path $RootDir "venv\Scripts\pythonw.exe"),
        (Join-Path $RootDir ".venv\Scripts\pythonw.exe"),
        (Join-Path $RootDir "env\Scripts\pythonw.exe")
    )

    foreach ($Candidate in $VenvCandidates) {
        if (Test-Path -LiteralPath $Candidate) {
            return (Resolve-Path -LiteralPath $Candidate).Path
        }
    }

    $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -ne $PythonCmd) {
        try {
            $ResolvedFromPython = & python -c "import os, sys; print(os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'))" 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($ResolvedFromPython)) {
                $Trimmed = $ResolvedFromPython.Trim()
                if (Test-Path -LiteralPath $Trimmed) {
                    return $Trimmed
                }
            }
        }
        catch {
        }
    }

    $PythonwCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($null -ne $PythonwCmd) {
        return $PythonwCmd.Source
    }

    throw "pythonw.exe not found. Make sure Python for Windows is installed."
}

$PythonwPath = Resolve-PythonwPath -RootDir $ProjectDir
$CurrentUser = "$env:USERDOMAIN\$env:USERNAME"

Write-Host "Project directory : $ProjectDir"
Write-Host "Pythonw executable: $PythonwPath"
Write-Host "Task name         : $TaskName"
Write-Host "Target user       : $CurrentUser"

$Action = New-ScheduledTaskAction `
    -Execute $PythonwPath `
    -Argument "`"$BotScript`"" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

try {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Principal $Principal `
        -Description "Background Telegram bot (tg_bot.py) for shafa-parser without console window" `
        -Force | Out-Null

    Write-Host "[OK] Scheduled task '$TaskName' registered successfully (AtLogOn, auto-restart on crash)." -ForegroundColor Green
}
catch {
    Write-Host "[ERROR] Failed to register scheduled task '$TaskName': $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Tip: Run PowerShell as Administrator to register an AtLogOn scheduled task." -ForegroundColor Yellow
    exit 1
}

if ($StartNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "[OK] Scheduled task '$TaskName' started in background." -ForegroundColor Green
}
