$ErrorActionPreference = 'Stop'
$mutex = New-Object System.Threading.Mutex($false, 'Local\CoyotePowerPointPreview')
$locked = $false
$app = $null
$deck = $null
$owned = $false
$security = $null
$alerts = $null
try {
    $locked = $mutex.WaitOne(0)
    if (-not $locked -or (Get-Process POWERPNT -ErrorAction SilentlyContinue)) {
        throw 'preview_powerpoint_busy'
    }
    $app = New-Object -ComObject PowerPoint.Application
    # A new application must have no user documents/windows. Never use GetActiveObject.
    if ($app.Presentations.Count -ne 0 -or $app.Windows.Count -ne 0) {
        throw 'preview_powerpoint_busy'
    }
    $owned = $true
    $security = $app.AutomationSecurity
    $alerts = $app.DisplayAlerts
    $app.AutomationSecurity = 3 # msoAutomationSecurityForceDisable
    $app.DisplayAlerts = 1 # ppAlertsNone
    $deck = $app.Presentations.Open($env:COYOTE_PREVIEW_SOURCE, -1, 0, 0)
    if ($deck.Slides.Count -ne [int]$env:COYOTE_PREVIEW_COUNT) { throw 'preview_page_mismatch' }
    $width = 2400
    $height = [int]($width * $deck.PageSetup.SlideHeight / $deck.PageSetup.SlideWidth)
    if ($height -gt 4096) {
        $width = [int]($width * 4096 / $height)
        $height = 4096
    }
    for ($index = 1; $index -le $deck.Slides.Count; $index++) {
        $path = Join-Path $env:COYOTE_PREVIEW_TARGET ($index.ToString() + '.png')
        $deck.Slides.Item($index).Export($path, 'PNG', $width, $height)
    }
} catch {
    if ($_.Exception.Message -like '*preview_powerpoint_busy*') { Write-Output 'preview_powerpoint_busy' }
    elseif ($_.Exception.Message -like '*preview_page_mismatch*') { Write-Output 'preview_page_mismatch' }
    else { Write-Output 'preview_render_failed' }
    exit 1
} finally {
    try { if ($null -ne $deck) { $deck.Close() } } catch {}
    try { if ($owned -and $null -ne $security) { $app.AutomationSecurity = $security } } catch {}
    try { if ($owned -and $null -ne $alerts) { $app.DisplayAlerts = $alerts } } catch {}
    # A user may have opened a document while rendering: leave that application alone.
    try { if ($owned -and $null -ne $app -and $app.Presentations.Count -eq 0) { $app.Quit() } } catch {}
    try { if ($null -ne $deck) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($deck) } } catch {}
    try { if ($null -ne $app) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($app) } } catch {}
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
