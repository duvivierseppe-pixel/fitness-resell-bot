param(
    [switch]$Remove,
    [int]$IntervalMinutes = 60
)

$ErrorActionPreference = "Stop"

$TaskName = "FitnessResellBot"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BotScript = Join-Path $ScriptDir "bot.py"

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Geplande taak '$TaskName' is verwijderd." -ForegroundColor Yellow
    } else {
        Write-Host "Geplande taak '$TaskName' bestaat niet." -ForegroundColor Gray
    }
    exit 0
}

# Zoek python.exe (eerst op PATH, daarna standaard gebruikerslocatie)
$PythonExe = $null
$Cmd = Get-Command python -ErrorAction SilentlyContinue
if ($Cmd -and $Cmd.Source -notlike "*WindowsApps*") {
    $PythonExe = $Cmd.Source
}
if (-not $PythonExe) {
    $Found = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Filter "python.exe" -Recurse -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending |
        Select-Object -First 1
    if ($Found) {
        $PythonExe = $Found.FullName
    }
}

if (-not $PythonExe) {
    Write-Error "Python is niet gevonden. Installeer eerst Python 3.12 (bijv. via: winget install Python.Python.3.12)."
    exit 1
}

# Gebruik pythonw.exe zodat er elk uur geen zwart terminalvenster opent
$PythonW = Join-Path (Split-Path -Parent $PythonExe) "pythonw.exe"
$RunnerExe = if (Test-Path $PythonW) { $PythonW } else { $PythonExe }

$Action = New-ScheduledTaskAction `
    -Execute $RunnerExe `
    -Argument "`"$BotScript`"" `
    -WorkingDirectory $ScriptDir

$Trigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Controleert elk uur Marktplaats.nl en 2dehands.be op goede fitness resell deals en stuurt Telegram-meldingen." `
    -Force | Out-Null

Write-Host ""
Write-Host "Klaar! Windows Taakplanner-taak '$TaskName' is ingesteld." -ForegroundColor Green
Write-Host "  Runner   : $RunnerExe"
Write-Host "  Script   : $BotScript"
Write-Host "  Interval : elke $IntervalMinutes minuten"
Write-Host "  Logboek  : $(Join-Path $ScriptDir 'bot.log')"
Write-Host ""
Write-Host "Wil je hem later uitzetten? Run:" -ForegroundColor Cyan
Write-Host "  powershell -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`" -Remove"
