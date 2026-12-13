$ErrorActionPreference = 'Stop'
$station = 'C:\BrownberriesKitchen'
$task = Get-ScheduledTask -TaskName 'Brownberries Kitchen KOT'
$files = @('kitchen_print_agent.py','kot_windows_raster.py')
foreach ($file in $files) {
    if (!(Test-Path -LiteralPath (Join-Path $station $file)) -or !(Test-Path -LiteralPath (Join-Path $PSScriptRoot $file))) { throw "Missing $file" }
}
$backup = Join-Path $station ('backup-' + (Get-Date -Format yyyyMMdd-HHmmss))
New-Item -ItemType Directory -Path $backup | Out-Null
foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $station $file) -Destination $backup }
Write-Output "Previous scripts saved in $backup"
$running = $task.State -eq 'Running'
if ($running) { Stop-ScheduledTask -InputObject $task }
try {
    foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $station -Force }
    & "$station\.venv\Scripts\python.exe" -m py_compile "$station\kitchen_print_agent.py" "$station\kot_windows_raster.py"
    if ($LASTEXITCODE -ne 0) { throw 'Python validation failed' }
} catch {
    foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $backup $file) -Destination $station -Force }
    throw
} finally {
    if ($running) { Start-ScheduledTask -InputObject $task }
}
Write-Output 'Kitchen scripts updated.'
