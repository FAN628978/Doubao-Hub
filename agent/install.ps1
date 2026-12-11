param(
  [Parameter(Mandatory=$true)][Alias('Hub')][uri]$HubUrl,
  [string]$Name = $env:COMPUTERNAME,
  [switch]$ObserveOnly,
  [switch]$AtBoot,
  [switch]$LocalKey
)
$ErrorActionPreference = 'Stop'
$dest = Join-Path $env:LOCALAPPDATA 'DoubaoHubStandaloneAgent'
New-Item -ItemType Directory -Force -Path $dest | Out-Null
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls $dest /inheritance:r /grant:r "*${me}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE) { throw 'Cannot protect Agent configuration directory' }
if (!$HubUrl.IsAbsoluteUri -or $HubUrl.Scheme -notin 'http','https' -or $HubUrl.UserInfo -or $HubUrl.Query -or $HubUrl.Fragment) { throw 'Enter a valid HTTP or HTTPS Hub URL' }
function Read-SecretText($caption) {
  $secret = Read-Host $caption -AsSecureString
  return [System.Net.NetworkCredential]::new('', $secret).Password
}
$local = if ($LocalKey) { Read-SecretText 'Local manager API key' } else { '' }
$config = @{}
$configPath = Join-Path $dest 'agent.json'
if (Test-Path $configPath) {
  $old = Get-Content -Raw -Encoding UTF8 $configPath | ConvertFrom-Json
  foreach ($entry in $old.PSObject.Properties) { $config[$entry.Name]=$entry.Value }
  if (!$config.journal_hub) { $config.journal_hub = if ($config.hub_url) {$config.hub_url} else {$config.hub} }
}
$config.Remove('hub')
$config.Remove('ssh_target')
$config.hub_url=$HubUrl.AbsoluteUri.TrimEnd('/')
$config.name=$Name
if ($config.journal_hub -ne $config.hub_url) { $config.journal_scope=$config.hub_url }
$config.Remove('key')
if ($LocalKey) { $config.local_key=$local }
if ($ObserveOnly) { $config.auto_accept=$false }
$config.observe_only=$false
foreach ($file in 'agent.py','start.ps1','requirements.txt') {
  $source = Join-Path $PSScriptRoot $file
  if ([IO.Path]::GetFullPath($source) -ne (Join-Path $dest $file)) { Copy-Item -LiteralPath $source -Destination $dest -Force }
}
$uv = (Get-Command uv -CommandType Application).Source
$py = Join-Path $dest '.venv\Scripts\python.exe'
& $uv venv --allow-existing --python '>=3.11' (Join-Path $dest '.venv')
if ($LASTEXITCODE) { throw 'uv venv failed' }
& $uv pip install --python $py -r (Join-Path $dest 'requirements.txt')
if ($LASTEXITCODE) { throw 'uv pip install failed' }
[IO.File]::WriteAllText((Join-Path $dest 'agent.json'),($config | ConvertTo-Json),[Text.UTF8Encoding]::new($false))
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'start.ps1') + '"')
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero) -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$taskArgs = @{ TaskName='Doubao Hub Standalone Agent'; Action=$action; Trigger=$trigger; User=$user; RunLevel='Limited'; Settings=$settings; Force=$true }
if ($AtBoot) {
  $credential = Get-Credential -UserName $user -Message 'Windows account password for unattended Agent startup'
  $taskArgs.Password = $credential.GetNetworkCredential().Password
  $taskArgs.Trigger = New-ScheduledTaskTrigger -AtStartup
}
Register-ScheduledTask @taskArgs | Out-Null
Start-ScheduledTask -TaskName 'Doubao Hub Standalone Agent'
Write-Output "Installed in $dest. Task: Doubao Hub Standalone Agent"
