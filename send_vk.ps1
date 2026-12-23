#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$ExistingExport,
    [ValidateRange(1, 2147483647)]
    [int]$FromPart,
    [switch]$SendOnly
)

$ErrorActionPreference = 'Stop'
$configPath = Join-Path $PSScriptRoot 'export.config.json'
$settings = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json

$pythonExe = $settings.PythonExe
if ($pythonExe -isnot [string] -or [string]::IsNullOrWhiteSpace($pythonExe) -or
    -not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    throw 'Укажите в PythonExe файла export.config.json полный путь к существующему python.exe.'
}

$chatUrl = $settings.ChatUrl
if ($chatUrl -isnot [string] -or [string]::IsNullOrWhiteSpace($chatUrl)) {
    throw 'Укажите в ChatUrl файла export.config.json HTTPS-ссылку на открытый диалог с сообществом ВК.'
}

$senderArgs = @((Join-Path $PSScriptRoot 'send_vk.py'), '--chat-url', $chatUrl)
if (-not $SendOnly) {
    $senderArgs += '--await-import'
}
$resume = $PSBoundParameters.ContainsKey('FromPart')
if ($ExistingExport -or $resume) {
    $senderArgs += '--existing-export'
}
if ($resume) {
    $senderArgs += @('--from-part', $FromPart.ToString())
}

& $pythonExe @senderArgs
exit $LASTEXITCODE
