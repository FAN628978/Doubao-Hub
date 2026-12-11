$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$guard = [IO.File]::Open((Join-Path $PSScriptRoot 'launcher.lock'),'OpenOrCreate','ReadWrite','None')
$agent = $null
try {
  $log = Join-Path $PSScriptRoot 'startup-error.log'
  if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) { Move-Item -LiteralPath $log -Destination ($log+'.1') -Force }
  $agent = Start-Process (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') -WorkingDirectory $PSScriptRoot -ArgumentList '-u agent.py --config agent.json' -WindowStyle Hidden -PassThru -RedirectStandardError $log
  $agent.WaitForExit()
  $code = $agent.ExitCode
} finally {
  if ($agent -and !$agent.HasExited) { Stop-Process -Id $agent.Id }
  $guard.Dispose()
}
exit $code
