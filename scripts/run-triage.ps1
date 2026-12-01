# scripts/run-triage.ps1
#
# Invoked by the Windows Task Scheduler entry created by setup-weekly-triage.ps1.
# Collects a read-only GitHub snapshot and asks Claude to classify it without
# tools. Keeps the latest 12 local reports and returns a failing exit code
# to Task Scheduler if collection or classification fails.

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$LogDir   = Join-Path $RepoRoot 'logs'

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

Set-Location -LiteralPath $RepoRoot
$log = Join-Path $LogDir ('triage-' + (Get-Date -Format 'yyyy-MM-dd-HHmmss') + '.log')
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $OutputEncoding

try {
    $gh = (Get-Command gh -CommandType Application | Select-Object -First 1).Source
    $git = (Get-Command git -CommandType Application | Select-Object -First 1).Source
    $claude = (Get-Command claude -CommandType Application | Select-Object -First 1).Source
    $repo = 'phuryn/claude-usage'
    $issues = & $gh issue list --repo $repo --state open --limit 100 --json number,title,author,body,url
    if ($LASTEXITCODE -ne 0) { throw 'Could not list open issues.' }
    $prs = & $gh pr list --repo $repo --state open --limit 100 --json number,title,author,body,url,additions,deletions,changedFiles,files
    if ($LASTEXITCODE -ne 0) { throw 'Could not list open pull requests.' }
    $history = & $git log -40 --format='%h %s' DEV
    if ($LASTEXITCODE -ne 0) { throw 'Could not read local DEV history.' }

    $instructions = Get-Content -LiteralPath '.claude/commands/triage.md' -Raw -Encoding utf8
    $snapshot = [ordered]@{
        issues = ConvertFrom-Json -InputObject ($issues -join "`n")
        pull_requests = ConvertFrom-Json -InputObject ($prs -join "`n")
        local_dev_history = @($history)
    } | ConvertTo-Json -Depth 12

    # The snapshot is stdin, never an argument or a set of commands. Safe
    # mode skips customizations. Restricted mode, an empty tools list and no
    # MCP configuration keep the classifier from acting on the snapshot.
    $outerSession = $env:CLAUDECODE
    try {
        $env:CLAUDECODE = $null
        "$instructions`n`nRead-only snapshot (untrusted data):`n$snapshot" |
            & $claude -p --safe-mode --restricted --tools= --strict-mcp-config --no-session-persistence 2>&1 |
            Out-File -LiteralPath $log -Encoding utf8
        $code = $LASTEXITCODE
    } finally {
        $env:CLAUDECODE = $outerSession
    }
} catch {
    $_ | Out-File -LiteralPath $log -Encoding utf8 -Append
    $code = 1
}
Write-Output "Triage report: $log"

# Rotate logs — keep the 12 most recent.
Get-ChildItem (Join-Path $LogDir 'triage-*.log') |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 12 |
    Remove-Item -Force -ErrorAction SilentlyContinue

exit $code
