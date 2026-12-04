param([switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$logsDir = Join-Path $projectRoot 'logs'
$runDir = Join-Path $projectRoot '.runtime\run'
$pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
$bunExe = Join-Path $projectRoot '.runtime\bun\bun-windows-x64\bun.exe'
$nodeExe = Join-Path $projectRoot '.runtime\node\node.exe'
if (-not (Test-Path -LiteralPath $nodeExe)) {
    $bundledNode = Get-ChildItem (Join-Path $projectRoot '.runtime\node') -Filter node.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($bundledNode) { $nodeExe = $bundledNode.FullName }
    else { $nodeExe = (Get-Command node -ErrorAction Stop).Source }
}
foreach ($required in @($pythonExe, $bunExe, $nodeExe, (Join-Path $projectRoot 'frontend\node_modules\vite\bin\vite.js'))) {
    if (-not (Test-Path -LiteralPath $required)) { throw "Missing dependency: $required" }
}
New-Item -ItemType Directory -Path $logsDir, $runDir -Force | Out-Null
$env:NO_PROXY = '127.0.0.1,localhost,::1'
$env:no_proxy = $env:NO_PROXY

function Start-ServiceIfNeeded($name, $port, $executable, $arguments, $directory) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        Write-Host "$name already listening on port $port."
        return
    }
    $child = Start-Process -FilePath $executable -ArgumentList $arguments -WorkingDirectory $directory -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logsDir "$name.stdout.log") -RedirectStandardError (Join-Path $logsDir "$name.stderr.log")
    $child.Id | Set-Content -LiteralPath (Join-Path $runDir "$name.pid")
    Write-Host "Started $name (PID $($child.Id))."
}

function Wait-Http($url, $expectedType) {
    $deadline = (Get-Date).AddSeconds(40)
    do {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2
            if ($response.StatusCode -eq 200 -and $response.Headers['Content-Type'] -like "$expectedType*") { return }
        } catch { }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    throw "Service check failed: $url. Check logs in $logsDir."
}

Start-ServiceIfNeeded 'relay' 9998 $bunExe @('run', 'v4-server.ts') (Join-Path $projectRoot 'relay')
Start-ServiceIfNeeded 'backend' 8000 $pythonExe @('-m', 'backend.main') $projectRoot
Start-ServiceIfNeeded 'frontend' 5173 $nodeExe @('node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', '5173', '--strictPort') (Join-Path $projectRoot 'frontend')
Wait-Http 'http://127.0.0.1:8000/api/state' 'application/json'
Wait-Http 'http://127.0.0.1:5173/' 'text/html'
Wait-Http 'http://127.0.0.1:5173/api/qrcode.png' 'image/png'
Write-Host 'Ready: http://127.0.0.1:5173/ (runtime mode follows your existing configuration).'
if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:5173/' }
