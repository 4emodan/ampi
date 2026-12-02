<#
Builds a release of the companion app and offers it to the paired phone through the server (docs/COMPANION.md, App updates).

  companion\publish.ps1 -Server root@your-server

Needs the key's password kept once (companion\build.ps1 -Release -SavePassword). The server only passes the file on: the
phone checks it is this app, newer, and signed with the same key, and the owner taps Install (Android asks once more).
Raise versionCode in AndroidManifest.xml first: an app that isn't newer isn't offered.
#>
param([Parameter(Mandatory)][string]$Server)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
if (-not (Test-Path (Join-Path $env:USERPROFILE ".ampi-companion\password.dpapi"))) {
    throw "no kept password: run companion\build.ps1 -Release -SavePassword once (at the PC)"
}
$manifest = Get-Content (Join-Path $here "AndroidManifest.xml") -Raw
$code = [regex]::Match($manifest, 'android:versionCode="(\d+)"').Groups[1].Value
$name = [regex]::Match($manifest, 'android:versionName="([^"]+)"').Groups[1].Value
if (-not $code -or -not $name) { throw "no versionCode / versionName in AndroidManifest.xml" }
& (Join-Path $here "build.ps1") -Release
$apk = Join-Path $here "out\ampi-companion.apk"
$remote = "/tmp/ampi-companion-$code.apk"
scp -q $apk "${Server}:$remote"
if ($LASTEXITCODE -ne 0) { throw "copying to $Server failed" }
ssh $Server "ampi-phone update $remote --code $code --name '$name'; rc=`$?; rm -f $remote; exit `$rc"
if ($LASTEXITCODE -ne 0) { throw "ampi-phone update failed on $Server" }
Write-Host "App $name ($code) offered; the phone shows a notification to install it."
