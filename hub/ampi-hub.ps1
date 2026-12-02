<#
The hub on a Windows computer (docs/DEVICE.md): keeps Ampi's phone forwarded over USB (adb) and offers it to the server
over SSH, so ampi-tools there reaches it at /run/ampi-device/device.sock. Opens no port.

  hub\ampi-hub.ps1 -Server ampidevice@your.server [-Serial PHONE-SERIAL] [-Key ~\.ssh\ampi-hub] [-Port 7310]

The server's host key must already be in known_hosts: it never accepts a new one.
-Serial is the phone's own serial number (ro.serialno): the phone is found by it over USB or over Wi-Fi, whichever adb
has connected. -Address IP:PORT (adb over Wi-Fi on a fixed port, after `adb tcpip 5555` over USB): connected again
whenever the phone isn't there. A phone restart turns that mode off: the cable and `adb tcpip 5555` once more.
#>
param(
    [Parameter(Mandatory = $true)][ValidatePattern("^[a-z_][a-z0-9_-]*@[A-Za-z0-9.-]+$")][string]$Server,
    [string]$Serial = "",
    [ValidatePattern("^$|^[0-9.]+:[0-9]+$")][string]$Address = "",
    [string]$Key = (Join-Path $env:USERPROFILE ".ssh\ampi-hub"),
    [ValidateRange(1024, 65535)][int]$Port = 7310
)
$adb = Join-Path $env:LOCALAPPDATA "Android\Sdk\platform-tools\adb.exe"
if (-not (Test-Path $adb)) { $adb = "adb" }
# adb drops its forward when the phone is unplugged, changes network or restarts: put it back every 15 s, on whichever
# connection (USB or Wi-Fi) adb has to the phone with this serial; USB first.
$fwd = Start-Job -ScriptBlock {
    param($adb, $Serial, $Port, $Address)
    $last = ""
    while ($true) {
        $ids = @(& $adb devices 2>$null | Select-String "^(\S+)\s+device$" | ForEach-Object { $_.Matches[0].Groups[1].Value })
        if ($Address -and $ids -notcontains $Address) {
            & $adb disconnect $Address *> $null  # (an "offline" leftover blocks connecting again)
            & $adb connect $Address *> $null
            $ids = @(& $adb devices 2>$null | Select-String "^(\S+)\s+device$" | ForEach-Object { $_.Matches[0].Groups[1].Value })
        }
        $ids = @($ids | Sort-Object { if ($_ -match ":|_adb") { 1 } else { 0 } })
        $use = $null
        foreach ($id in $ids) {
            if (-not $Serial -or $id -eq $Serial -or (& $adb -s $id shell getprop ro.serialno 2>$null) -eq $Serial) { $use = $id; break }
        }
        if ($use) {
            if ($use -ne $last) { & $adb forward --remove "tcp:$Port" *> $null; $last = $use }
            & $adb -s $use forward "tcp:$Port" localabstract:ampi-device *> $null
        }
        Start-Sleep 15
    }
} -ArgumentList $adb, $Serial, $Port, $Address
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
