# Upload the pilot and the specific public-data helpers it imports.
param([switch]$Capture)
$ErrorActionPreference = 'Stop'
$pilot = $PSScriptRoot
$source = Join-Path (Split-Path $pilot) 'marketing-pipeline/src/marketing_pipeline'
$stage = Join-Path ([IO.Path]::GetTempPath()) ('sf-pilot-build-' + [guid]::NewGuid())
$null = New-Item -Path $stage -ItemType Directory
foreach ($file in @('Dockerfile', 'railway.toml', 'sources.json', 'format_sources.json', 'watch_accounts.json', 'pilot.py', 'creator_study.py', 'creator_watch.py',
    'portfolio_catalog.py','portfolio_sample.py','portfolio_media.py','portfolio_store.py','portfolio_listing.py','portfolio_daily.py','portfolio_enrich.py','portfolio_capture.py','portfolio_research_export.py')) {
    Copy-Item -LiteralPath (Join-Path $pilot $file) -Destination $stage
}
$study = Join-Path $stage 'studies/2026-12-07'
$null = New-Item -Path $study -ItemType Directory -Force
foreach ($file in @('SF_FORMATS.md', 'posts.csv')) {
    Copy-Item -LiteralPath (Join-Path $pilot "studies/2026-12-07/$file") -Destination $study
}
$scripts = New-Item -Path (Join-Path $stage 'justin') -ItemType Directory
foreach ($file in @('FIRST_THREE.md', 'ANDREW_POLO.md')) {
    Copy-Item -LiteralPath (Join-Path $pilot "justin/$file") -Destination $scripts.FullName
}
$pdfs = New-Item -Path (Join-Path $stage 'output/pdf') -ItemType Directory -Force
Copy-Item -LiteralPath (Join-Path $pilot 'output/pdf/Justin-first-three.pdf') -Destination $pdfs.FullName
foreach ($file in @('config.py','creators/profile.py','creators/paths.py','creators/ratelimit.py','tiktok/stages/sample_plan.py','tiktok/stages/fetch_catalog.py','tiktok/stages/transcript_utils.py')) {
    $destination = Join-Path (Join-Path $stage 'shared') $file
    $null = New-Item -Path (Split-Path $destination) -ItemType Directory -Force
    Copy-Item -LiteralPath (Join-Path $source $file) -Destination $destination
}
Push-Location $stage
try {
    $targetService = 'a0c1a92a-1730-4e4e-b7b5-7b94bee2f9b9'
    if ($Capture) {
        $targetService = 'd0a29d08-6a45-40f8-9e95-950dd4bb49b7'
        $config = (Get-Content -Raw -LiteralPath 'railway.toml').Replace('20 16 * * *','35 16 * * *').Replace('[deploy]',"[deploy]`nstartCommand = `"python portfolio_capture.py`"")
        Set-Content -LiteralPath 'railway.toml' -Value $config -Encoding utf8NoBOM
    }
    railway up --path-as-root --detach --project 0c93ae76-9286-4d76-83e6-a42f16b2f65c --environment 54bccab5-6e07-448e-a883-481465dd8a31 --service $targetService .
    if ($LASTEXITCODE -ne 0) { throw 'Railway upload failed' }
} finally {
    Pop-Location
    $resolved = (Resolve-Path -LiteralPath $stage).Path
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd([IO.Path]::DirectorySeparatorChar)
    if (((Split-Path $resolved) -eq $tempRoot) -and ((Split-Path $resolved -Leaf) -match '^sf-pilot-build-[a-f0-9-]{36}$')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
