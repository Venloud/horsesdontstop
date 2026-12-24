# Levels lab nightly (owner 2026-12-05): refresh 5-min bars, re-test support/resistance rules. Research only, no orders.
param()
$ErrorActionPreference = 'Stop'
$folder = Join-Path $env:LOCALAPPDATA 'horsesdontstop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$python = Join-Path $repo '.venv\Scripts\python.exe'
$log = Join-Path $folder 'levels-lab.log'
function Read-Dpapi([string]$name) {
    $s = (Get-Content -LiteralPath (Join-Path $folder $name) -Raw).Trim() | ConvertTo-SecureString
    [pscredential]::new('x', $s).GetNetworkCredential().Password
}
$names = 'ALPACA_PAPER_API_KEY','ALPACA_PAPER_SECRET_KEY'
$code = 2
try {
    $env:ALPACA_PAPER_API_KEY = Read-Dpapi 'alpaca-paper-key.dpapi'
    $env:ALPACA_PAPER_SECRET_KEY = Read-Dpapi 'alpaca-paper-secret.dpapi'
    $extra = @('--refresh')
    Push-Location $repo
    try {
        $out = & $python -m bot.levels_lab @extra 2>&1 | Out-String
        $code = $LASTEXITCODE
        Write-Host $out
        Add-Content -LiteralPath $log -Value ("==== " + (Get-Date -Format o) + "`n" + $out)
    } finally { Pop-Location }
} catch {
    Write-Host "LEVELS-LAB LAUNCH FAILED ($($_.Exception.GetType().Name)); details withheld to protect credentials."
} finally { foreach ($n in $names) { Remove-Item "Env:$n" -ErrorAction SilentlyContinue } }
exit $code
