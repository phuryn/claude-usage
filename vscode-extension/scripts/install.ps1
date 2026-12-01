# Install the Claude Usage VS Code extension on Windows.
# Usage:  .\scripts\install.ps1 [path\to\file.vsix]
# Builds a .vsix from the lockfile unless an existing .vsix path is passed.

[CmdletBinding()]
param(
    [string]$Vsix = ""
)

$ErrorActionPreference = "Stop"
$ExtRoot = Split-Path -Parent $PSScriptRoot

function Find-CodeCli {
    foreach ($name in @("code.cmd", "code-insiders.cmd", "code", "code-insiders")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    foreach ($candidate in @(
        "$env:LOCALAPPDATA\Programs\Microsoft VS Code\bin\code.cmd",
        "$env:LOCALAPPDATA\Programs\Microsoft VS Code Insiders\bin\code-insiders.cmd"
    )) {
        if (Test-Path $candidate) { return $candidate }
    }
    throw "Could not find VS Code CLI. Install VS Code or add 'code' to PATH."
}

if (-not $Vsix) {
    Set-Location -LiteralPath $ExtRoot
    npm ci --include=dev
    if ($LASTEXITCODE -ne 0) {
        throw "Could not install the locked extension dependencies (npm ci exited with code $LASTEXITCODE)."
    }
    Get-ChildItem -Path $ExtRoot -Filter "*.vsix" | Remove-Item -Force -ErrorAction SilentlyContinue
    npm run package
    if ($LASTEXITCODE -ne 0) {
        throw "Could not package the extension (npm run package exited with code $LASTEXITCODE)."
    }
    $Vsix = (Get-ChildItem -Path $ExtRoot -Filter "*.vsix" | Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
}

if (-not $Vsix -or -not (Test-Path $Vsix)) {
    throw "No .vsix file found and packaging failed."
}

$CodeCli = Find-CodeCli
Write-Output "Installing $Vsix via $CodeCli ..."
& $CodeCli --install-extension $Vsix --force
if ($LASTEXITCODE -ne 0) {
    throw "Could not install the VS Code extension ($CodeCli exited with code $LASTEXITCODE)."
}
Write-Output "Done. Reload VS Code (Ctrl+Shift+P -> Reload Window) to see the Claude Usage sidebar."
