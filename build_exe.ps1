<#
.SYNOPSIS
    Сборка DOTA Mini Arena.exe для Windows.

.USAGE
    powershell -ExecutionPolicy Bypass -File build_exe.ps1
    powershell -ExecutionPolicy Bypass -File build_exe.ps1 -SkipTests

По умолчанию сначала проходят проверки без запуска игры (самопроверка и три
теста), затем PyInstaller собирает один файл в dist\, затем tools\check_build.py
разбирает его и подтверждает, что внутри есть всё нужное и нет лишнего.
#>
param(
    [string]$Python = "",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not $Python) {
    $venv = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    $Python = if (Test-Path $venv) { $venv } else { "python" }
}
Write-Host "Python: $Python"

function Invoke-Step($name, $argv) {
    Write-Host "`n--- $name ---"
    # Нативные команды пишут служебное в stderr; не даём этому считаться ошибкой,
    # смотрим только на код возврата.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $Python @argv
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    if ($code) { throw "$name : код выхода $code" }
}

if (-not $SkipTests) {
    Invoke-Step "Самопроверка логики" @("main_pygame.py", "--selfcheck")
    Invoke-Step "Тесты синхронизации" @("tests\test_sync.py")
    Invoke-Step "Тесты сети без окна" @("tests\test_net_play.py")
    Invoke-Step "Тесты игры без окна" @("tests\test_game_headless.py")
}

Invoke-Step "Сборка одного файла" @(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "DOTA Mini Arena", "--specpath", "build", "--distpath", "dist",
    "--workpath", "build\work", "main_pygame.py"
)

Invoke-Step "Проверка собранного файла" @("tools\check_build.py")

$exe = Join-Path $PSScriptRoot "dist\DOTA Mini Arena.exe"
$mb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host "`nГотово: $exe ($mb МБ)." -ForegroundColor Green
Write-Host "Проверьте игру руками: запустите файл и попросите второго игрока запустить его же с --connect."
exit 0
