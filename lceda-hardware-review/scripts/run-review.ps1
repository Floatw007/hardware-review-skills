[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath,

    [Parameter(Mandatory = $true)]
    [string]$IntentPath,

    [ValidateSet('All', 'Schematic', 'Pcb')]
    [string]$Mode = 'All',

    [string]$Board = '',
    [string]$SchematicPageName = '',
    [string]$PcbName = '',
    [string]$OutputDir = '',
    [string]$CliPath = '',
    [string]$ExistingSessionId = '',
    [switch]$ForceOpen,
    [switch]$Headless
)

$ErrorActionPreference = 'Stop'
$toolkitRoot = Split-Path -Parent $PSScriptRoot

function Resolve-ExistingPath([string]$PathValue, [string]$Label) {
    if (-not (Test-Path -LiteralPath $PathValue)) { throw "$Label does not exist: $PathValue" }
    return (Resolve-Path -LiteralPath $PathValue).Path
}

function First-NonEmpty([object[]]$Values, [string]$Fallback = 'document') {
    foreach ($item in $Values) {
        if ($null -ne $item) {
            $s = [string]$item
            if (-not [string]::IsNullOrWhiteSpace($s)) { return $s }
        }
    }
    return $Fallback
}

function Safe-FileName([string]$Value) {
    # Preserve Unicode letters/digits so Chinese sheet/board names remain distinct,
    # and guard Windows reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9).
    $safe = [regex]::Replace([string]$Value, '[^\p{L}\p{N}._-]+', '_').Trim('_', '.')
    if ([string]::IsNullOrWhiteSpace($safe)) { return 'document' }
    if ($safe -match '^(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)') {
        $safe = "doc_$safe"
    }
    return $safe
}

function Allocate-UniqueStem {
    param(
        [string]$BaseName,
        [string]$Uuid,
        [hashtable]$UsedStems
    )
    $stem = Safe-FileName $BaseName
    if (-not $UsedStems.ContainsKey($stem)) {
        $UsedStems[$stem] = $true
        return $stem
    }
    $suffix = if ($Uuid) {
        ($Uuid -replace '[^a-zA-Z0-9]', '')
    } else {
        [string]($UsedStems.Count + 1)
    }
    if ($suffix.Length -gt 8) { $suffix = $suffix.Substring(0, 8) }
    $candidate = "${stem}_${suffix}"
    $counter = 2
    while ($UsedStems.ContainsKey($candidate)) {
        $candidate = "${stem}_${suffix}_${counter}"
        $counter += 1
    }
    $UsedStems[$candidate] = $true
    return $candidate
}

function Format-ProcessArguments([string[]]$Arguments) {
    $encoded = [System.Collections.Generic.List[string]]::new()
    foreach ($arg in $Arguments) {
        if ($null -eq $arg -or $arg.Length -eq 0) {
            $encoded.Add('""')
            continue
        }
        if ($arg -notmatch '[\s"]') {
            $encoded.Add($arg)
            continue
        }
        $sb = [System.Text.StringBuilder]::new('"')
        $backslashes = 0
        for ($i = 0; $i -lt $arg.Length; $i += 1) {
            $ch = $arg[$i]
            if ($ch -eq '\') {
                $backslashes += 1
            } elseif ($ch -eq '"') {
                if ($backslashes -gt 0) {
                    [void]$sb.Append('\' * ($backslashes * 2))
                    $backslashes = 0
                }
                [void]$sb.Append('\"')
            } else {
                if ($backslashes -gt 0) {
                    [void]$sb.Append('\' * $backslashes)
                    $backslashes = 0
                }
                [void]$sb.Append($ch)
            }
        }
        if ($backslashes -gt 0) {
            [void]$sb.Append('\' * ($backslashes * 2))
        }
        [void]$sb.Append('"')
        $encoded.Add($sb.ToString())
    }
    return ($encoded -join ' ')
}

function Resolve-LcedaCliPath([string]$RequestedPath) {
    if (-not [string]::IsNullOrWhiteSpace($RequestedPath)) {
        if (Test-Path -LiteralPath $RequestedPath) {
            return (Resolve-Path -LiteralPath $RequestedPath).Path
        }
        $requestedCommand = Get-Command $RequestedPath -ErrorAction SilentlyContinue
        if ($requestedCommand) { return $requestedCommand.Source }
        throw "Cannot find the requested lceda-pro executable: $RequestedPath"
    }

    $pathCommand = Get-Command 'lceda-pro' -ErrorAction SilentlyContinue
    if ($pathCommand) { return $pathCommand.Source }

    $candidates = [System.Collections.Generic.List[string]]::new()
    $candidates.Add('D:\lceda-pro\lceda-pro.exe')
    if ($env:ProgramFiles) { $candidates.Add((Join-Path $env:ProgramFiles 'lceda-pro\lceda-pro.exe')) }
    $programFilesX86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
    if ($programFilesX86) { $candidates.Add((Join-Path $programFilesX86 'lceda-pro\lceda-pro.exe')) }

    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    throw 'Cannot find lceda-pro. Install 嘉立创EDA专业版 V4.1.60+ or pass -CliPath with the full lceda-pro.exe path.'
}

function Invoke-LcedaJson {
    param(
        [string[]]$Arguments,
        [string]$EvidencePath
    )
    # Electron is a GUI-subsystem executable on Windows. Windows PowerShell 5.1 does not
    # provide ProcessStartInfo.ArgumentList, so format Arguments explicitly and drain both
    # streams asynchronously to prevent pipe deadlocks.
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $CliPath
    $startInfo.Arguments = Format-ProcessArguments $Arguments
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.CreateNoWindow = $true
    $startInfo.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $startInfo.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    [void]$process.Start()
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $process.WaitForExit()
    $stdout = $stdoutTask.GetAwaiter().GetResult()
    $stderr = $stderrTask.GetAwaiter().GetResult()
    $exitCode = $process.ExitCode
    $text = ($stdout + $stderr).Trim()
    if ($EvidencePath) {
        [System.IO.File]::WriteAllText($EvidencePath, $text, [System.Text.UTF8Encoding]::new($false))
    }
    if ($exitCode -ne 0) { throw "lceda-pro failed ($exitCode): $text" }
    try { $json = $text | ConvertFrom-Json }
    catch { throw "lceda-pro did not return valid JSON: $text" }
    if (-not $json.ok) { throw "lceda-pro returned ok=false: $text" }
    return $json
}

function Invoke-EditorScript {
    param(
        [string]$SessionId,
        [string]$ScriptPath,
        [hashtable]$ScriptArguments,
        [string]$EvidencePath
    )
    $code = [System.IO.File]::ReadAllText($ScriptPath, [System.Text.Encoding]::UTF8)
    $argsJson = $ScriptArguments | ConvertTo-Json -Depth 20 -Compress
    # Omit --ext-uuid so JLCEDA Pro 4.1.78+ executes independent script code directly without hanging on 'eda' extension IPC
    return Invoke-LcedaJson -Arguments @(
        'invoke', '--session', $SessionId,
        '--timeout', '300000',
        '--args', $argsJson,
        '--code', $code
    ) -EvidencePath $EvidencePath
}

function Find-ReusableSession {
    param(
        [object[]]$Sessions,
        [string]$ProjectPath
    )

    $alive = @($Sessions | Where-Object {
        [string]$_.status -eq 'alive' -and -not [string]::IsNullOrWhiteSpace([string]$_.sessionId)
    })
    if ($alive.Count -eq 0) { return $null }

    $normalizedProject = [System.IO.Path]::GetFullPath($ProjectPath).TrimEnd('\', '/').ToLowerInvariant()
    $pathMatches = @($alive | Where-Object {
        if ([string]::IsNullOrWhiteSpace([string]$_.path)) { return $false }
        try {
            return [System.IO.Path]::GetFullPath([string]$_.path).TrimEnd('\', '/').ToLowerInvariant() -eq $normalizedProject
        } catch {
            return $false
        }
    })
    if ($pathMatches.Count -eq 1) { return $pathMatches[0] }
    if ($pathMatches.Count -gt 1) {
        $userPathMatches = @($pathMatches | Where-Object { [string]$_.origin -eq 'user' })
        if ($userPathMatches.Count -eq 1) { return $userPathMatches[0] }
        throw "Multiple alive LCEDA sessions have the requested project path. Pass -ExistingSessionId explicitly: $($pathMatches.sessionId -join ', ')"
    }

    # User-opened GUI sessions currently expose path=null, so use the window title
    # only after exact path matching fails. LCEDA titles begin with the project file
    # name, followed by " | 嘉立创EDA...".
    $projectName = [System.IO.Path]::GetFileNameWithoutExtension($ProjectPath)
    $titlePattern = '^\s*' + [regex]::Escape($projectName) + '\s*\|'
    $titleMatches = @($alive | Where-Object {
        [string]$_.origin -eq 'user' -and [string]$_.title -match $titlePattern
    })
    if ($titleMatches.Count -eq 1) { return $titleMatches[0] }
    if ($titleMatches.Count -gt 1) {
        throw "Multiple alive user-opened LCEDA sessions match project title '$projectName'. Pass -ExistingSessionId explicitly: $($titleMatches.sessionId -join ', ')"
    }
    return $null
}

function Save-SchematicArtifacts {
    param([object]$Snapshot, [string]$Directory)
    New-Item -ItemType Directory -Force -Path $Directory | Out-Null
    $netlistTexts = [System.Collections.Generic.List[string]]::new()
    $usedStems = @{}
    foreach ($page in $Snapshot.pages) {
        $rawName = First-NonEmpty @($page.page.name, $page.page.uuid) 'schematic'
        $name = Allocate-UniqueStem -BaseName $rawName -Uuid ([string]$page.page.uuid) -UsedStems $usedStems
        if ($page.render -and $page.render.base64) {
            $extension = if ($page.render.mimeType -eq 'image/jpeg') { 'jpg' } else { 'png' }
            $renderPath = Join-Path $Directory "$name.$extension"
            [System.IO.File]::WriteAllBytes($renderPath, [Convert]::FromBase64String([string]$page.render.base64))
            $page | Add-Member -NotePropertyName renderPath -NotePropertyValue $renderPath -Force
            $page.render.PSObject.Properties.Remove('base64')
        }
        if ($page.netlist -and $page.netlist.text) {
            $netlistPath = Join-Path $Directory "$name.net"
            [System.IO.File]::WriteAllText($netlistPath, [string]$page.netlist.text, [System.Text.UTF8Encoding]::new($false))
            if (-not $netlistTexts.Contains([string]$page.netlist.text)) { $netlistTexts.Add([string]$page.netlist.text) }
            $page | Add-Member -NotePropertyName netlistPath -NotePropertyValue $netlistPath -Force
            $page.netlist.PSObject.Properties.Remove('text')
        }
    }
    $combinedNetlist = $null
    if ($netlistTexts.Count -gt 0) {
        $combinedNetlist = Join-Path $Directory 'schematic_combined.net'
        [System.IO.File]::WriteAllText($combinedNetlist, ($netlistTexts -join "`n`n"), [System.Text.UTF8Encoding]::new($false))
    }
    $snapshotPath = Join-Path $Directory 'schematic_snapshot.json'
    [System.IO.File]::WriteAllText($snapshotPath, ($Snapshot | ConvertTo-Json -Depth 100), [System.Text.UTF8Encoding]::new($false))
    return @{ SnapshotPath = $snapshotPath; NetlistPath = $combinedNetlist }
}

function Save-PcbArtifacts {
    param([object]$Snapshot, [string]$Directory)
    New-Item -ItemType Directory -Force -Path $Directory | Out-Null
    $usedStems = @{}
    foreach ($board in $Snapshot.boards) {
        $rawName = First-NonEmpty @($board.pcb.name, $board.pcb.uuid) 'pcb'
        $name = Allocate-UniqueStem -BaseName $rawName -Uuid ([string]$board.pcb.uuid) -UsedStems $usedStems
        if ($board.render -and $board.render.base64) {
            $extension = if ($board.render.mimeType -eq 'image/jpeg') { 'jpg' } else { 'png' }
            $renderPath = Join-Path $Directory "$name.$extension"
            [System.IO.File]::WriteAllBytes($renderPath, [Convert]::FromBase64String([string]$board.render.base64))
            $board | Add-Member -NotePropertyName renderPath -NotePropertyValue $renderPath -Force
            $board.render.PSObject.Properties.Remove('base64')
        }
    }
    $snapshotPath = Join-Path $Directory 'pcb_snapshot.json'
    [System.IO.File]::WriteAllText($snapshotPath, ($Snapshot | ConvertTo-Json -Depth 100), [System.Text.UTF8Encoding]::new($false))
    return $snapshotPath
}

function Invoke-NodeChecker {
    param([string]$Script, [string[]]$Arguments)
    & node $Script @Arguments
    $code = $LASTEXITCODE
    if ($code -ne 0 -and $code -ne 2) { throw "Checker failed with exit code $code" }
    return $code
}

$resolvedProject = Resolve-ExistingPath $ProjectPath 'Project path'
$resolvedIntent = Resolve-ExistingPath $IntentPath 'Intent file'
$isOfflineArchive = $resolvedProject -match '\.(?:epro2|epru)$'
if (-not $isOfflineArchive -or $ExistingSessionId -or $ForceOpen) {
    $CliPath = Resolve-LcedaCliPath $CliPath
} elseif ($CliPath) {
    try { $CliPath = Resolve-LcedaCliPath $CliPath } catch { $CliPath = $null }
} else {
    try { $CliPath = Resolve-LcedaCliPath $null } catch { $CliPath = $null }
}

if (-not $OutputDir) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $OutputDir = Join-Path ([System.IO.Path]::GetTempPath()) "lceda-review-output/$stamp"
}
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$evidenceDir = Join-Path $OutputDir 'evidence'
New-Item -ItemType Directory -Force -Path $evidenceDir | Out-Null

if (-not (Get-Command node -ErrorAction SilentlyContinue)) { throw 'Node.js 18+ is required.' }
if (-not (Test-Path -LiteralPath (Join-Path $toolkitRoot 'node_modules/yaml'))) {
    throw "Dependencies are missing. Run: $PSScriptRoot/setup.ps1"
}

$sessionId = if ([string]::IsNullOrWhiteSpace($ExistingSessionId)) { $null } else { $ExistingSessionId }
$sessionCreatedByRunner = $false
$useOfflineEpru = $false
try {
    if ($CliPath) {
        try {
            Invoke-LcedaJson -Arguments @('doctor') -EvidencePath (Join-Path $evidenceDir 'doctor.json') | Out-Null
            if (-not $sessionId -and -not $ForceOpen) {
                $listed = Invoke-LcedaJson -Arguments @('session', 'list') -EvidencePath (Join-Path $evidenceDir 'session-list.json')
                $reusable = Find-ReusableSession -Sessions @($listed.value) -ProjectPath $resolvedProject
                if ($reusable) {
                    $sessionId = [string]$reusable.sessionId
                    [System.IO.File]::WriteAllText(
                        (Join-Path $evidenceDir 'open.json'),
                        (([ordered]@{
                            ok = $true
                            value = [ordered]@{
                                sessionId = $sessionId
                                reused = $true
                                readOnly = $true
                                origin = [string]$reusable.origin
                                path = $reusable.path
                                title = [string]$reusable.title
                                match = if ($reusable.path) { 'path' } else { 'title' }
                            }
                        }) | ConvertTo-Json -Depth 10),
                        [System.Text.UTF8Encoding]::new($false)
                    )
                }
            }
        } catch {
            if (-not $isOfflineArchive) { throw }
        }
    }

    # lceda-pro open --path only supports unpacked folder projects (.eprj/.eprj2/.eprj3/.elib), not .epro2/.epru archives.
    if (-not $sessionId -and $isOfflineArchive) {
        $useOfflineEpru = $true
    } elseif (-not $sessionId) {
        $headlessValue = if ($Headless) { 'true' } else { 'false' }
        $opened = Invoke-LcedaJson -Arguments @('open', '--path', $resolvedProject, '--headless', $headlessValue) -EvidencePath (Join-Path $evidenceDir 'open.json')
        $sessionId = [string]$opened.value.sessionId
        if (-not $sessionId) { throw 'Open succeeded but no sessionId was returned.' }
        $sessionCreatedByRunner = $true
    } elseif (-not (Test-Path -LiteralPath (Join-Path $evidenceDir 'open.json'))) {
        [System.IO.File]::WriteAllText((Join-Path $evidenceDir 'open.json'), (([ordered]@{ ok = $true; value = [ordered]@{ sessionId = $sessionId; reused = $true; readOnly = $true } }) | ConvertTo-Json -Depth 10), [System.Text.UTF8Encoding]::new($false))
    }

    $summary = [ordered]@{ generatedAt = (Get-Date).ToString('o'); projectPath = $resolvedProject; intentPath = $resolvedIntent; board = $Board; mode = $Mode; extractionMode = $(if ($useOfflineEpru) { 'epru_offline' } else { 'lceda_cli_session' }); outputDir = $OutputDir }
    $schematicFiles = $null
    $pcbSnapshot = $null

    if ($useOfflineEpru) {
        $epruScript = Join-Path (Split-Path -Parent $toolkitRoot) 'lceda-to-kicad/scripts/epru_extract.py'
        if (-not (Test-Path -LiteralPath $epruScript)) {
            throw "Offline .epro2 extractor not found at: $epruScript"
        }
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { throw 'Python 3 is required for offline .epro2/.epru extraction.' }
        $offlineDir = Join-Path $evidenceDir 'epru_offline'
        New-Item -ItemType Directory -Force -Path $offlineDir | Out-Null
        $epruArgs = @('-B', $epruScript, $resolvedProject, '--out-dir', $offlineDir)
        if (-not [string]::IsNullOrWhiteSpace($Board)) {
            $epruArgs += @('--board', $Board)
        }
        & $pyCmd.Source @epruArgs | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "epru_extract.py failed ($LASTEXITCODE) for $resolvedProject (pass -Board <boardName> for multi-board archives)."
        }

        if ($Mode -in @('All', 'Schematic')) {
            $schematicDir = Join-Path $OutputDir 'schematic'
            New-Item -ItemType Directory -Force -Path $schematicDir | Out-Null
            $schSnap = Join-Path $schematicDir 'schematic_snapshot.json'
            $schNet = Join-Path $schematicDir 'schematic_combined.net'
            Copy-Item -LiteralPath (Join-Path $offlineDir 'schematic.json') -Destination $schSnap -Force
            Copy-Item -LiteralPath (Join-Path $offlineDir 'schematic.net') -Destination $schNet -Force
            $schematicFiles = @{ SnapshotPath = $schSnap; NetlistPath = $schNet }
            $schematicExit = Invoke-NodeChecker -Script (Join-Path $toolkitRoot 'src/check-schematic.mjs') -Arguments @('--intent', $resolvedIntent, '--snapshot', $schSnap, '--netlist', $schNet, '--out-dir', $schematicDir)
            $summary.schematic = @{ checkerExitCode = $schematicExit; snapshot = $schSnap; netlist = $schNet; report = (Join-Path $schematicDir 'schematic-review.md') }
        }
        if ($Mode -in @('All', 'Pcb')) {
            $pcbDir = Join-Path $OutputDir 'pcb'
            New-Item -ItemType Directory -Force -Path $pcbDir | Out-Null
            $pcbSnapshot = Join-Path $pcbDir 'pcb_snapshot.json'
            Copy-Item -LiteralPath (Join-Path $offlineDir 'pcb.json') -Destination $pcbSnapshot -Force
            $pcbExit = Invoke-NodeChecker -Script (Join-Path $toolkitRoot 'src/check-bldc-layout.mjs') -Arguments @('--intent', $resolvedIntent, '--snapshot', $pcbSnapshot, '--out-dir', $pcbDir)
            $summary.pcb = @{ checkerExitCode = $pcbExit; snapshot = $pcbSnapshot; report = (Join-Path $pcbDir 'pcb-review.md') }
        }
        $summary.nativeCadWarnings = (Join-Path $offlineDir 'native-cad-warnings.json')
    } else {
        $probe = Invoke-EditorScript -SessionId $sessionId -ScriptPath (Join-Path $toolkitRoot 'editor/probe_api.js') -ScriptArguments @{} -EvidencePath (Join-Path $evidenceDir 'probe-envelope.json')
        [System.IO.File]::WriteAllText((Join-Path $OutputDir 'api-capabilities.json'), ($probe.value | ConvertTo-Json -Depth 20), [System.Text.UTF8Encoding]::new($false))

        if ($Mode -in @('All', 'Schematic')) {
            $schematicDir = Join-Path $OutputDir 'schematic'
            $schematicEnvelope = Invoke-EditorScript -SessionId $sessionId -ScriptPath (Join-Path $toolkitRoot 'editor/export_schematic.js') -ScriptArguments @{ boardName = $Board; documentName = $SchematicPageName; netlistType = 'Protel2' } -EvidencePath (Join-Path $evidenceDir 'schematic-envelope.json')
            $schematicFiles = Save-SchematicArtifacts -Snapshot $schematicEnvelope.value -Directory $schematicDir
            if (-not $schematicFiles.NetlistPath) { throw 'Schematic export did not produce a netlist.' }
            $schematicExit = Invoke-NodeChecker -Script (Join-Path $toolkitRoot 'src/check-schematic.mjs') -Arguments @('--intent', $resolvedIntent, '--snapshot', $schematicFiles.SnapshotPath, '--netlist', $schematicFiles.NetlistPath, '--out-dir', $schematicDir)
            $summary.schematic = @{ checkerExitCode = $schematicExit; snapshot = $schematicFiles.SnapshotPath; netlist = $schematicFiles.NetlistPath; report = (Join-Path $schematicDir 'schematic-review.md') }
        }

        if ($Mode -in @('All', 'Pcb')) {
            $pcbDir = Join-Path $OutputDir 'pcb'
            $pcbEnvelope = Invoke-EditorScript -SessionId $sessionId -ScriptPath (Join-Path $toolkitRoot 'editor/export_pcb.js') -ScriptArguments @{ boardName = $Board; documentName = $PcbName } -EvidencePath (Join-Path $evidenceDir 'pcb-envelope.json')
            $pcbSnapshot = Save-PcbArtifacts -Snapshot $pcbEnvelope.value -Directory $pcbDir
            $pcbExit = Invoke-NodeChecker -Script (Join-Path $toolkitRoot 'src/check-bldc-layout.mjs') -Arguments @('--intent', $resolvedIntent, '--snapshot', $pcbSnapshot, '--out-dir', $pcbDir)
            $summary.pcb = @{ checkerExitCode = $pcbExit; snapshot = $pcbSnapshot; report = (Join-Path $pcbDir 'pcb-review.md') }
        }
    }

    if ($Mode -eq 'All' -and $schematicFiles -and $pcbSnapshot) {
        $parityScript = Join-Path (Split-Path -Parent $toolkitRoot) 'hardware-review/scripts/netlist_parity.py'
        $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
        $pythonUsable = $false
        if ($pythonCmd) {
            try {
                & $pythonCmd.Source -B -c "import sys" *> $null
                $pythonUsable = ($LASTEXITCODE -eq 0)
            } catch {
                $pythonUsable = $false
            }
        }
        if ((Test-Path -LiteralPath $parityScript) -and $pythonUsable) {
            $parityOut = Join-Path $OutputDir 'parity'
            New-Item -ItemType Directory -Force -Path $parityOut | Out-Null
            & $pythonCmd.Source -B $parityScript 'lceda-sch-pcb' '--netlist' $schematicFiles.NetlistPath '--pcb' $pcbSnapshot '--out-dir' $parityOut
            $parityExit = $LASTEXITCODE
            if ($parityExit -ne 0 -and $parityExit -ne 2) {
                Write-Warning "Netlist parity check returned exit code $parityExit"
            }
            $summary.parity = @{ exitCode = $parityExit; passed = ($parityExit -eq 0); report = (Join-Path $parityOut 'netlist-parity.json') }
        }
    }

    [System.IO.File]::WriteAllText((Join-Path $OutputDir 'review-summary.json'), ($summary | ConvertTo-Json -Depth 20), [System.Text.UTF8Encoding]::new($false))
    Write-Host "Review complete: $OutputDir" -ForegroundColor Green
} finally {
    if ($sessionId -and $sessionCreatedByRunner) {
        try {
            Invoke-LcedaJson -Arguments @('session', 'close', '--session', $sessionId, '--destroy') -EvidencePath (Join-Path $evidenceDir 'close.json') | Out-Null
        } catch {
            Write-Warning "Failed to close session ${sessionId}: $($_.Exception.Message)"
        }
    }
}
