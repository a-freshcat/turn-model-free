$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cargo = Join-Path $env:USERPROFILE '.cargo\bin\cargo.exe'
if (-not (Test-Path $cargo)) { throw 'Rust cargo was not found. Install rustup first.' }
Push-Location (Join-Path $root 'native\codex_tls')
try {
  & $cargo build --release
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  $target = Join-Path (Get-Location) 'target\release'
  $dll = Join-Path $target 'codex_tls.dll'
  if (-not (Test-Path $dll)) { throw "Rust build did not produce $dll" }
  Copy-Item $dll (Join-Path $root 'codex_tls.pyd') -Force
  Write-Output 'Built codex_tls.pyd with reqwest/rustls 0.23.36.'
}
finally { Pop-Location }
