$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPath = Join-Path $ProjectRoot ".venv"
$PythonPath = Join-Path $VenvPath "Scripts\python.exe"

if (-not (Test-Path $PythonPath)) {
    python -m venv $VenvPath
}

& $PythonPath -m pip install --upgrade pip
& $PythonPath -m pip install "qrcode[pil]==8.2" "pyinstaller==6.16.0"

Push-Location $ProjectRoot
try {
    & $PythonPath -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --windowed `
        --name PhotoBridge `
        --add-data "web;web" `
        "app.py"
}
finally {
    Pop-Location
}

Write-Host ""
Write-Host "构建完成: $ProjectRoot\dist\PhotoBridge.exe"
