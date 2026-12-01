$ErrorActionPreference = 'Stop'
$enc = New-Object Text.UTF8Encoding($false)
$compressed = [IO.MemoryStream]::new([Convert]::FromBase64String('__BUNDLE__'))
$gzip = [IO.Compression.GZipStream]::new($compressed,[IO.Compression.CompressionMode]::Decompress)
$decoded = [IO.MemoryStream]::new()
try { $gzip.CopyTo($decoded); $raw = $decoded.ToArray() }
finally { $gzip.Dispose(); $compressed.Dispose(); $decoded.Dispose() }
$hash = [Security.Cryptography.SHA256]::Create()
try { $actual = [BitConverter]::ToString($hash.ComputeHash($raw)).Replace('-','').ToLowerInvariant() } finally { $hash.Dispose() }
if ($actual -ne '__HASH__') { throw 'Invalid shared memory payload' }
$text = $enc.GetString($raw)
$bundle = $text | ConvertFrom-Json
$homeDir = $env:USERPROFILE
$root = Join-Path $homeDir '.agent-autoloop'
$cache = Join-Path $root 'memory\current.json'
if ([IO.File]::Exists($cache)) {
    $old = [IO.File]::ReadAllText($cache,$enc) | ConvertFrom-Json
    if ([DateTimeOffset]$old.published_at -gt [DateTimeOffset]$bundle.published_at) {
        [Console]::WriteLine('Shared memory '+$old.revision)
        exit 0
    }
}
$start = '<!-- autoloop-shared-memory:start -->'
$end = '<!-- autoloop-shared-memory:end -->'
$section = $enc.GetString([Convert]::FromBase64String('__SECTION__'))
$pattern = [Regex]::Escape($start)+'[\s\S]*?'+[Regex]::Escape($end)
$block = $start+"`n"+$section+"`n"+$end
$codexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $homeDir '.codex' }
$codex = Join-Path $codexHome 'AGENTS.md'
$override = Join-Path $codexHome 'AGENTS.override.md'
if ([IO.File]::Exists($override)) { $codex=$override }
$dshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $homeDir '.dsh' }
$paths = @($codex,(Join-Path $homeDir '.claude\CLAUDE.md'),(Join-Path $dshHome 'AGENTS.md'))
$updates = @{}
foreach ($path in $paths) {
    $prior = if ([IO.File]::Exists($path)) { [IO.File]::ReadAllText($path,$enc) } else { '' }
    $matchesFound = [Regex]::Matches($prior,$pattern)
    if ([Regex]::Matches($prior,[Regex]::Escape($start)).Count -ne $matchesFound.Count -or
        [Regex]::Matches($prior,[Regex]::Escape($end)).Count -ne $matchesFound.Count -or
        $matchesFound.Count -gt 1) { throw 'Unpaired shared memory markers' }
    if ($matchesFound.Count -eq 1) {
        $match = $matchesFound[0]
        $updates[$path]=$prior.Remove($match.Index,$match.Length).Insert($match.Index,$block)
    } else {
        $separator = if ($prior -and -not $prior.EndsWith("`n`n")) { "`n`n" } else { '' }
        $updates[$path]=$prior+$separator+$block+"`n"
    }
}
function Write-Atomic([string]$path,[string]$value) {
    $directory = [IO.Path]::GetDirectoryName($path)
    [IO.Directory]::CreateDirectory($directory) | Out-Null
    $tmp = Join-Path $directory ([Guid]::NewGuid().ToString('N')+'.tmp')
    try {
        [IO.File]::WriteAllText($tmp,$value,$enc)
        if ([IO.File]::Exists($path)) {
            $previous = $tmp+'.bak'
            [IO.File]::Replace($tmp,$path,$previous)
            [IO.File]::Delete($previous)
        }
        else { [IO.File]::Move($tmp,$path) }
    } finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
}
if ($bundle.documents.workflow) {
    $workflowPath = Join-Path $root 'docs\agent-workflow.md'
    Write-Atomic $workflowPath ($bundle.documents.workflow+"`n")
    $workflowHash = (Get-FileHash -LiteralPath $workflowPath -Algorithm SHA256).Hash.ToLowerInvariant()
}
Write-Atomic $cache ($text+"`n")
foreach ($path in $paths) { Write-Atomic $path $updates[$path] }
$present = foreach ($name in @('codex','claude','dsh')) {
    if (Get-Command $name -ErrorAction SilentlyContinue) { $name }
}
[Console]::WriteLine('Shared memory '+$bundle.revision+'; CLI: '+($present -join ','))
if ($workflowHash) { [Console]::WriteLine('Workflow SHA256 '+$workflowHash) }
