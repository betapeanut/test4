$ErrorActionPreference = 'Stop'
$account = 'PinokioTrial'
$password = ConvertTo-SecureString (([guid]::NewGuid().ToString()) + '!Px9') -AsPlainText -Force
$user = New-LocalUser -Name $account -Password $password -AccountNeverExpires
$login = [System.Management.Automation.PSCredential]::new(('{0}\{1}' -f $env:COMPUTERNAME, $account), $password)
$work = Join-Path (Split-Path $env:RUNNER_TEMP -Qualifier) "\pinokio-receiver-$env:GITHUB_RUN_ID"
$other = Join-Path $env:PUBLIC "Documents\pinokio-receiver-$env:GITHUB_RUN_ID"
New-Item -ItemType Directory -Path $work,$other | Out-Null
Copy-Item -Recurse ".\scripts" "$work\scripts"
Copy-Item ".\package.json" "$work\package.json"
Move-Item "$env:RUNNER_TEMP\native-receiver\asset" "$work\asset"
$python = (Get-Command python.exe).Source
$node = Split-Path (Get-Command node.exe).Source
$body = @"
`$ErrorActionPreference = 'Stop'
`$env:PATH = '$node;' + `$env:PATH
`$env:PINOKIONET_VERSION = '$env:PINOKIONET_VERSION'
`$env:NATIVE_PROBE_ROOT = '$work'
`$env:NATIVE_SECOND_DRIVE_ROOT = '$other'
`$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (`$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Expected a standard Windows account' }
Write-Output ('Receiver account ' + [Security.Principal.WindowsIdentity]::GetCurrent().Name)
& '$python' '$work\scripts\probe-native.py' receiver
if (`$LASTEXITCODE) { exit `$LASTEXITCODE }
& '$python' '$work\scripts\probe-bundle.py' benchmark
if (`$LASTEXITCODE) { exit `$LASTEXITCODE }
Set-Content '$work\verified.txt' 'passed'
exit 0
"@
$body | Set-Content "$work\receive.ps1"
foreach ($folder in @($work,$other)) {
    & icacls $folder /grant "*$($user.SID):(OI)(CI)M" | Out-Null
    if ($LASTEXITCODE) { throw "Could not grant the test account access to its own home" }
}
$exe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$proc = Start-Process $exe -PassThru -LoadUserProfile -Credential $login -WorkingDirectory $work -ArgumentList '-NoProfile','-NonInteractive','-File',"$work\receive.ps1" -RedirectStandardOutput "$work\out.log" -RedirectStandardError "$work\err.log"
while (-not $proc.WaitForExit(30000)) {
    Get-Content "$work\out.log" -Tail 2
    $latest = Get-ChildItem "$work\live-*.log" | Sort-Object LastWriteTime | Select-Object -Last 1
    if ($latest) { Select-String -Path $latest.FullName -Pattern 'NATIVE_STAGE|Verified all' | Select-Object -Last 2 | ForEach-Object { $_.Line } }
}
$proc.Refresh()
Get-Content "$work\out.log" -Tail 90
Get-Content "$work\err.log" -Tail 35
if (!(Test-Path "$work\verified.txt")) { throw 'The standard-account process did not complete both setup tests' }
$receipts = @(Select-String -Path "$work\out.log" -Pattern '^NATIVE_RESTORE_OK ')
if ($receipts.Count -ne 2) { throw "Expected two successful setup checks; saw $($receipts.Count)" }
Copy-Item "$work\timings.md" "$env:RUNNER_TEMP\native-receiver\timings.md"
