$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
  python -m PyInstaller --noconfirm --clean --windowed --onefile `
    --name MarsDesk `
    --icon 'src/marsdesk/web/brand/layerdock.ico' `
    --version-file 'windows-version.txt' `
    --paths 'src' `
    --add-data 'src/marsdesk/web;marsdesk/web' `
    --add-data 'src/marsdesk/messages.en.json;marsdesk' `
    --collect-all webview `
    --collect-all av `
    --exclude-module PyQt5 --exclude-module PyQt6 --exclude-module PySide2 --exclude-module PySide6 `
    --exclude-module playwright `
    'src/marsdesk_launcher.py'

  if ($LASTEXITCODE -ne 0) { throw 'LayerDock build failed' }

  Write-Host "Built dist/MarsDesk.exe"
}
finally {
  Pop-Location
}
