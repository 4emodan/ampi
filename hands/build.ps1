<#
Builds the read-only Ampi Hub test with the Android SDK's own tools, signed with the debug key.

  hands\build.ps1                                out\ampi-hub-test.apk, which looks at Wolt
  hands\build.ps1 -Target app.ampi.fakeshop      the same for the fake shop (emulator), and out\fakeshop.apk
#>
param([ValidatePattern("^[a-z0-9.]+$")][string]$Target = "com.wolt.android")
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$shared = Join-Path (Split-Path $here) "companion"
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { Join-Path $env:LOCALAPPDATA "Android\Sdk" }
$tools = Join-Path $sdk "build-tools\36.0.0"
$android = Join-Path $sdk "platforms\android-36\android.jar"
$jbr = "C:\Program Files\Android\Android Studio\jbr"
if (-not (Test-Path "$jbr\bin\javac.exe")) { $jbr = $env:JAVA_HOME }
$java = "$jbr\bin\java.exe"
$out = Join-Path $here "out"
if (Test-Path $out) { Remove-Item "$out\classes", "$out\gen", "$out\dex", "$out\*.apk", "$out\*.zip" -Recurse -Force -ErrorAction SilentlyContinue }
New-Item -ItemType Directory -Force "$out\classes", "$out\gen", "$out\dex" | Out-Null

function Step([string]$What, [scriptblock]$Do) {
    & $Do
    if ($LASTEXITCODE -ne 0) { throw "$What failed" }
}
Step "resources" { & "$tools\aapt2.exe" compile --dir "$shared\res" -o "$out\res.zip" }
Step "own resources" { & "$tools\aapt2.exe" compile --dir "$here\res" -o "$out\own.zip" }
(Get-Content "$here\AndroidManifest.xml" -Raw).Replace("@TARGET@", $Target) | Set-Content "$out\AndroidManifest.xml" -Encoding ascii
"package app.ampi.companion;  final class Target { static final String APP = `"$Target`"; }" | Set-Content "$out\gen\Target.java" -Encoding ascii
Step "manifest" { & "$tools\aapt2.exe" link -o "$out\base.apk" -I $android --rename-manifest-package app.ampi.hub --manifest "$out\AndroidManifest.xml" --java "$out\gen" "$out\res.zip" "$out\own.zip" }
$sources = @(Get-ChildItem "$here\src", "$out\gen" -Recurse -Filter *.java | ForEach-Object { $_.FullName }) + "$shared\src\app\ampi\companion\Ui.java"
Step "javac" { & "$jbr\bin\javac.exe" -encoding UTF-8 --release 17 "-Xlint:all,-classfile,-serial" -classpath $android -d "$out\classes" $sources }
$classes = @(Get-ChildItem "$out\classes" -Recurse -Filter *.class | ForEach-Object { $_.FullName })
Step "d8" { & $java -cp "$tools\lib\d8.jar" com.android.tools.r8.D8 --release --min-api 36 --lib $android --output "$out\dex" $classes }
Push-Location "$out\dex"
try { Step "packaging" { & "$jbr\bin\jar.exe" uMf "$out\base.apk" classes.dex } } finally { Pop-Location }
Step "zipalign" { & "$tools\zipalign.exe" -f -p 4 "$out\base.apk" "$out\aligned.apk" }

$sign = "$env:USERPROFILE\.android\debug.keystore"
$apk = "$out\ampi-hub-test.apk"
Step "signing" { & $java -jar "$tools\lib\apksigner.jar" sign --ks $sign --ks-pass pass:android --out $apk "$out\aligned.apk" }
if ($Target -eq "app.ampi.fakeshop") {
    Remove-Item "$out\classes", "$out\dex" -Recurse -Force
    New-Item -ItemType Directory -Force "$out\classes", "$out\dex" | Out-Null
    Step "manifest" { & "$tools\aapt2.exe" link -o "$out\fbase.apk" -I $android --manifest "$here\fake\AndroidManifest.xml" }
    $sources = @(Get-ChildItem "$here\fake\src" -Recurse -Filter *.java | ForEach-Object { $_.FullName })
    Step "javac" { & "$jbr\bin\javac.exe" -encoding UTF-8 --release 17 -classpath $android -d "$out\classes" $sources }
    $classes = @(Get-ChildItem "$out\classes" -Recurse -Filter *.class | ForEach-Object { $_.FullName })
    Step "d8" { & $java -cp "$tools\lib\d8.jar" com.android.tools.r8.D8 --release --min-api 36 --lib $android --output "$out\dex" $classes }
    Push-Location "$out\dex"
    try { Step "packaging" { & "$jbr\bin\jar.exe" uMf "$out\fbase.apk" classes.dex } } finally { Pop-Location }
    Step "zipalign" { & "$tools\zipalign.exe" -f -p 4 "$out\fbase.apk" "$out\faligned.apk" }
    Step "signing" { & $java -jar "$tools\lib\apksigner.jar" sign --ks $sign --ks-pass pass:android --out "$out\fakeshop.apk" "$out\faligned.apk" }
}
Remove-Item "$out\*base.apk", "$out\*aligned.apk", "$out\*.zip", "$out\*.idsig" -ErrorAction SilentlyContinue
Write-Host "$apk ($((Get-Item $apk).Length) bytes)"
