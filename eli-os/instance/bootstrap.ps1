# Eli OS survivable-instance bootstrap.
# On any Windows machine with OneDrive signed in + Python 3.9+ installed:
#   powershell -ExecutionPolicy Bypass -File bootstrap.ps1 [-Serve]
# Hydrates a local runtime from the OneDrive durable core and (optionally)
# starts the gateway on 127.0.0.1:8484. Idempotent — safe to re-run.

param(
    [switch]$Serve,          # start the gateway after hydrating
    [string]$Core = "",      # override durable-core path
    [string]$Runtime = ""    # override local-runtime path
)

$ErrorActionPreference = "Stop"

# 1. Locate the durable core inside OneDrive.
if (-not $Core) {
    $od = $env:OneDrive
    if (-not $od) { $od = $env:OneDriveConsumer }
    if (-not $od) { $od = $env:OneDriveCommercial }
    if (-not $od) { throw "OneDrive not signed in and -Core not given." }
    $Core = Join-Path $od "DominionLabs\eli-instance"
}
if (-not (Test-Path $Core)) { New-Item -ItemType Directory -Path $Core -Force | Out-Null }
Write-Host "core:    $Core"

# 2. Local runtime — hot files live here, never in the synced folder.
if (-not $Runtime) { $Runtime = Join-Path $env:LOCALAPPDATA "EliOS" }
New-Item -ItemType Directory -Path $Runtime -Force | Out-Null
Write-Host "runtime: $Runtime"

# 3. Get the repo from a bundle in the core (survives GitHub outages and auth loss), or else from
#    GitHub. Bundles are tried in this order: this machine's, the newest of this host's name, the
#    newest. That is the order of bundles() in snapshot.py, and the fingerprint is compared as in
#    check_bundle(): `snapshot.py snapshot` leaves one in the runtime, and a bundle that
#    doesn't fit it is never used.
$GitHub = "https://github.com/thenot-lab/thenot-lab.github.io"
$RepoDir = Join-Path $Runtime "repo"
$PSNativeCommandUseErrorActionPreference = $false  # git's exit codes are looked at here
$env:GIT_CEILING_DIRECTORIES = $Runtime            # git never takes a repo further up for this one
$IsNew = -not (Test-Path -LiteralPath (Join-Path $RepoDir ".git"))
if ($IsNew -and (Test-Path -LiteralPath $RepoDir) -and (Get-ChildItem -LiteralPath $RepoDir -Force | Select-Object -First 1)) {
    throw "$RepoDir holds files but no git repo. Nothing was changed. Move it away, then run this again."
}
$HostTag = ([System.Net.Dns]::GetHostName().Split(".")[0] -creplace "[^A-Za-z0-9]", "").ToLowerInvariant()
if (-not $HostTag) { $HostTag = "host" }
$Id = "$(Get-Content -LiteralPath (Join-Path $Runtime 'machine-id') -TotalCount 1 -ErrorAction SilentlyContinue)".Trim()
$Found = @(Get-ChildItem -LiteralPath (Join-Path $Core "repo") -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -cmatch '^eli(-[^- ().]+)?\.bundle$' } |
    Sort-Object { $_.Name -eq "eli-${HostTag}_$Id.bundle" }, { $_.Name -match "^eli-${HostTag}[_.]" }, LastWriteTimeUtc, Name -Descending)
$Used = ""
foreach ($File in $Found) {
    $Bundle = $File.FullName
    $MarkName = "$($File.Name).sha256"
    $Mark = Join-Path $Runtime $MarkName
    $Hash = $null
    try { $Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Bundle).Hash } catch { }
    if (-not $Hash) {
        Write-Warning "$($File.Name) could not be read: it may be in use, or not synced yet. The next one is tried, and GitHub last."
        continue
    }
    $Made = $null
    try { $Made = @("$(Get-Content -LiteralPath $Mark -Raw)".Trim() -split "\n" | ForEach-Object { ($_.Trim() -split "\s+")[0] }) } catch { }
    if (($null -eq $Made) -or ($Made -match "[^ -~]")) {
        Write-Warning "$($File.Name) not checked: there is no fingerprint that can be read at $Mark. Its SHA-256 is $Hash. Compare it with the one in $MarkName on the machine that made it."
    } elseif ($Made -contains $Hash) {
        Write-Host "bundle:  $($File.Name) checked, it fits the fingerprint at $Mark"
    } else {
        Write-Warning "$($File.Name) CHANGED: it doesn't fit the fingerprint at $Mark, so it is not used. Its SHA-256 is $Hash. If that is the one in $MarkName on the machine that made it, copy that file to $Mark and run this again."
        continue
    }
    $Heads = @(git -C $Runtime bundle list-heads $Bundle)
    if (-not $Heads) {  # git would make an empty repo of one that is cut short early, and call that a success
        Write-Warning "$($File.Name) is damaged: git finds no branch in it. The next one is tried, and GitHub last."
        continue
    }
    # What a bundle brings goes beside what is here, as bundle/<its name>/<branch>. Nothing there is
    # removed or replaced, so a branch that was rescued once stays, and is in the next bundle.
    $Beside = "refs/remotes/bundle/$($File.BaseName)"
    if ($IsNew) {
        git clone --origin origin $Bundle $RepoDir
        if ($LASTEXITCODE) {
            Write-Warning "$($File.Name) could not be cloned, see git's message above. The next one is tried, and GitHub last."
            continue
        }
        # A clone has one branch of its own. Bring all of them, or the next snapshots would lose them.
        git -C $RepoDir fetch --no-prune --update-head-ok $Bundle "refs/heads/*:refs/heads/*" "refs/remotes/*:$Beside/*"
    } else {
        # A fetch reads nothing of a bundle whose commits are all here, so one that is cut short would pass.
        $Heads = @(git -C $RepoDir bundle unbundle $Bundle)
        if ($LASTEXITCODE) {
            Write-Warning "$($File.Name) could not be read into the repo, see git's message above. It may be cut short. The next one is tried."
            continue
        }
        git -C $RepoDir fetch --no-prune $Bundle "refs/remotes/origin/*:$Beside/origin/*"
        if ($LASTEXITCODE) {
            Write-Warning "not every branch that $($File.Name) has from GitHub came out, see git's message above. One that was rewritten there since an earlier run stays as it was here, and nothing needs to be done."
        }
        git -C $RepoDir fetch --no-prune $Bundle "refs/heads/*:$Beside/*"
    }
    if ($LASTEXITCODE) {
        Write-Warning "not every branch came out of $Bundle. Keep that file, and see git's message above. One that was rewritten since an earlier run is rejected: to take it, give the one that is here a branch of its own, remove it with git branch -rd, and run this again."
    } elseif ($IsNew) {
        # Not set-url: git would go on saying that GitHub has every branch of the bundle.
        git -C $RepoDir remote remove origin
        git -C $RepoDir remote add origin $GitHub
    }
    $Used = $File.Name
    break
}
if ($IsNew -and (-not $Used)) {
    git clone $GitHub $RepoDir
    if ($LASTEXITCODE) { throw "There is no repo: no bundle in $Core could be used, and GitHub could not be cloned. See git's messages above." }
}
$Rest = @($Found | Where-Object { $_.Name -ne $Used } | ForEach-Object { $_.Name }) -join ", "
if ($Rest) { Write-Host "bundles not used: $Rest" }
Write-Host "repo:    $RepoDir"

# 4. Restore newest state snapshots into the runtime. A database already there is kept.
$Snapshot = Join-Path $RepoDir "eli-os\instance\snapshot.py"
$env:ELI_CORE = $Core
$env:ELI_RUNTIME = $Runtime
python $Snapshot restore
if ($LASTEXITCODE) { Write-Warning "restore is incomplete: see 'failed' above" }

# 5. Wire the gateway to the runtime (hot telemetry stays local; it reaches
#    the core only via `snapshot.py snapshot`).
$env:ELI_TELEMETRY = Join-Path $Runtime "telemetry.jsonl"

if ($Serve) {
    Set-Location (Join-Path $RepoDir "eli-os\gateway")
    python gateway.py serve --port 8484
} else {
    Write-Host "hydrated. Start with: python `"$RepoDir\eli-os\gateway\gateway.py`" serve --port 8484"
    Write-Host "snapshot back to core with: python `"$Snapshot`" snapshot"
}
