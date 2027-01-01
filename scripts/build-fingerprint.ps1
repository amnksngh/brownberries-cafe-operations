$ErrorActionPreference='Stop'
$lib='C:\Program Files\Mantra\MFS100\Driver\MFS100Test'
$out=Join-Path $env:LOCALAPPDATA 'Brownberries\Scanner'
New-Item -Path $out -ItemType Directory -Force | Out-Null
foreach($name in 'MANTRA.MFS100.dll','MFS100Dll.dll','iengine_ansi_iso.dll'){
    Copy-Item -LiteralPath (Join-Path $lib $name) -Destination $out -Force
}
$exe=Join-Path $out 'BrownberriesAttendance.exe'
& "$env:windir\Microsoft.NET\Framework\v4.0.30319\csc.exe" /nologo /target:winexe /platform:x86 /r:System.Windows.Forms.dll /r:System.Security.dll /r:System.Web.Extensions.dll /r:System.Drawing.dll "/r:$out\MANTRA.MFS100.dll" "/out:$exe" "$PSScriptRoot\FingerprintStation.cs"
if($LASTEXITCODE){throw 'Build failed'}
$probe=Start-Process -FilePath $exe -ArgumentList '--probe' -WorkingDirectory $out -WindowStyle Hidden -Wait -PassThru
if($probe.ExitCode){throw 'Scanner probe failed. Check the driver and close other scanner apps.'}
Write-Output "Scanner ready. $exe"
