<#
The hub on a Windows computer (docs/DEVICE.md): keeps Ampi's phone forwarded over USB (adb) and offers it to the server
over SSH, so ampi-tools there reaches it at /run/ampi-device/device.sock. Opens no port.

  hub\ampi-hub.ps1 -Server ampidevice@your.server [-Serial EMULATOR-OR-PHONE] [-Key ~\.ssh\ampi-hub] [-Port 7310]

The server's host key must already be in known_hosts: it never accepts a new one.
#>
param(
    [Parameter(Mandatory = $true)][ValidatePattern("^[a-z_][a-z0-9_-]*@[A-Za-z0-9.-]+$")][string]$Server,
    [string]$Serial = "",
    [string]$Key = (Join-Path $env:USERPROFILE ".ssh\ampi-hub"),
    [ValidateRange(1024, 65535)][int]$Port = 7310
)
$adb = Join-Path $env:LOCALAPPDATA "Android\Sdk\platform-tools\adb.exe"
if (-not (Test-Path $adb)) { $adb = "adb" }
$sel = if ($Serial) { @("-s", $Serial) } else { @() }

# adb drops its forward when the phone is unplugged or restarts: put it back every 15 s.
$fwd = Start-Job -ScriptBlock {
    param($adb, $sel, $Port)
    while ($true) { & $adb @sel forward "tcp:$Port" localabstract:ampi-device *> $null; Start-Sleep 15 }
} -ArgumentList $adb, $sel, $Port
try {
    while ($true) {
        & ssh -N -i $Key -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes `
            -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 `
            -R "/run/ampi-device/device.sock:127.0.0.1:$Port" $Server
        Write-Host "ampi-hub: the link to $Server ended ($LASTEXITCODE); again in 20 s"
        Start-Sleep 20
    }
} finally {
    Stop-Job $fwd; Remove-Job $fwd
}
