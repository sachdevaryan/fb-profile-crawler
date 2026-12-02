param(
    [string]$UrlsFile = "urls.txt",
    [string]$Config = "config.yaml",
    [int]$MaxItems = 0,
    [string]$Sections = "all",
    [string]$DryRunUrl = "",
    [switch]$SkipMedia,
    [switch]$NoResume,
    [switch]$RepairMedia,
    [switch]$AllowFast
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Error "Virtual environment Python not found at $VenvPython"
    exit 2
}

Write-Host "=== Pre-flight: Batch Runtime & Budget Estimate ==="
$estArgs = @("scripts/estimate_runtime.py", "--config", $Config, "--sections", $Sections)
if ($DryRunUrl -ne "") {
    $estArgs += @("--profiles", "1")
} else {
    $estArgs += @("--urls-file", $UrlsFile)
}
if ($MaxItems -gt 0) {
    $estArgs += @("--max-items", "$MaxItems")
}
if ($SkipMedia) {
    $estArgs += "--skip-media"
}
& $VenvPython @estArgs
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

$crawlArgs = @("-m", "crawler.main", "--config", $Config, "--sections", $Sections)
if ($DryRunUrl -ne "") {
    $crawlArgs += @("--url", $DryRunUrl)
} else {
    $crawlArgs += @("--urls-file", $UrlsFile)
}
if (-not $NoResume -and -not $RepairMedia) {
    $crawlArgs += "--resume"
}
if ($MaxItems -gt 0) {
    $crawlArgs += @("--max-items", "$MaxItems")
}
if ($SkipMedia) {
    $crawlArgs += "--skip-media"
}
if ($RepairMedia) {
    $crawlArgs += "--repair-media"
}
if ($AllowFast) {
    $crawlArgs += "--allow-fast"
}

Write-Host "=== Starting Sequential Crawl ==="
& $VenvPython @crawlArgs
$crawlExit = $LASTEXITCODE

Write-Host "=== Post-Crawl Validation & Consistency ==="
& $VenvPython scripts/validate_output.py output/
$valExit = $LASTEXITCODE

& $VenvPython scripts/check_consistency.py output/
$consExit = $LASTEXITCODE

if (Get-ChildItem -Path "output" -Filter "*.mp4" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1) {
    & $VenvPython scripts/check_media.py output/
    $mediaExit = $LASTEXITCODE
} else {
    Write-Host "No .mp4 files under output/; skipping check_media.py."
    $mediaExit = 0
}

if ($crawlExit -ne 0) {
    exit $crawlExit
}
if ($valExit -ne 0) {
    exit $valExit
}
if ($consExit -ne 0) {
    exit $consExit
}
exit $mediaExit

