#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(300, 2147483647)]
    [int]$MaxMessageChars = 4000
)

$ErrorActionPreference = 'Stop'
$configPath = Join-Path $PSScriptRoot 'export.config.json'
if (-not $PSBoundParameters.ContainsKey('MaxMessageChars') -and (Test-Path -LiteralPath $configPath)) {
    $settings = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $configuredLimit = $settings.MaxMessageChars
    if (($configuredLimit -isnot [int] -and $configuredLimit -isnot [long]) -or
        $configuredLimit -lt 300 -or $configuredLimit -gt [int]::MaxValue) {
        throw 'В export.config.json параметр MaxMessageChars должен быть целым числом от 300 до 2147483647.'
    }
    $MaxMessageChars = [int]$configuredLimit
}

Add-Type -AssemblyName System.IO.Compression
if ($PSVersionTable.PSEdition -eq 'Desktop') {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
} else {
    Add-Type -AssemblyName System.IO.Compression.ZipFile
}

function Add-ZipContents {
    param($Archive, [string]$Directory, [string]$Prefix = '')

    foreach ($item in Get-ChildItem -LiteralPath $Directory -Force) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "В архив нельзя включить ссылку или точку повторной обработки: $($item.FullName)"
        }

        $entryName = $Prefix + $item.Name
        if ($item.PSIsContainer) {
            [void]$Archive.CreateEntry($entryName + '/')
            Add-ZipContents -Archive $Archive -Directory $item.FullName -Prefix ($entryName + '/')
        } else {
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $Archive, $item.FullName, $entryName, [IO.Compression.CompressionLevel]::Optimal
            )
        }
    }
}

function Publish-Export {
    param([string]$Staging, [string]$Destination, [string]$Backup)

    if (Test-Path -LiteralPath $Destination) {
        $previous = Get-Item -LiteralPath $Destination -Force
        if (-not $previous.PSIsContainer -or ($previous.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Ожидается обычная папка: $Destination"
        }
        [IO.Directory]::Move($Destination, $Backup)
    }

    try {
        [IO.Directory]::Move($Staging, $Destination)
    } catch {
        if ([IO.Directory]::Exists($Backup) -and -not (Test-Path -LiteralPath $Destination)) {
            [IO.Directory]::Move($Backup, $Destination)
        }
        throw
    }

    if ([IO.Directory]::Exists($Backup)) {
        try {
            [IO.Directory]::Delete($Backup, $true)
        } catch {
            Write-Warning "Предыдущая выгрузка осталась в папке $Backup. $($_.Exception.Message)"
        }
    }
}

$source = Join-Path $PSScriptRoot 'to_do_to_exports'
$destination = Join-Path $PSScriptRoot 'ready_to_exports'
if (-not (Test-Path -LiteralPath $source -PathType Container)) {
    throw "Создайте папку для исходных данных: $source"
}
if ((Get-Item -LiteralPath $source -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "Ожидается обычная папка с исходными данными: $source"
}

$transferId = [Guid]::NewGuid().ToString('N')
$work = Join-Path $PSScriptRoot ".vk-export-$transferId"
$staging = Join-Path $work 'parts'
$zipPath = Join-Path $work 'archive.zip'
[void][IO.Directory]::CreateDirectory($staging)

try {
    $zip = [IO.Compression.ZipFile]::Open($zipPath, [IO.Compression.ZipArchiveMode]::Create)
    try {
        Add-ZipContents -Archive $zip -Directory $source
    } finally {
        $zip.Dispose()
    }

    # Reserve room for the JSON header and newline, including long part numbers.
    $chunkBytes = [int]([Math]::Floor(($MaxMessageChars - 256) / 4) * 3)
    $archiveBytes = (Get-Item -LiteralPath $zipPath).Length
    $partCount = [long][Math]::Ceiling($archiveBytes / $chunkBytes)
    $transferFileCount = $partCount + 1
    $archiveHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()

    $manifest = [ordered]@{
        version = 1
        archive = 'ZIP'
        encoding = 'Base64'
        transfer_id = $transferId
        archive_bytes = $archiveBytes
        archive_sha256 = $archiveHash
        part_count = $partCount
        chunk_bytes = $chunkBytes
    } | ConvertTo-Json -Compress
    if ($manifest.Length -gt $MaxMessageChars) {
        throw "Диагностический файл превышает лимит $MaxMessageChars символов."
    }
    [IO.File]::WriteAllText((Join-Path $staging '00-manifest.txt'), $manifest, [Text.Encoding]::ASCII)

    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($zipPath))
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        for ($number = 1; $number -le $partCount; $number++) {
            $size = [int][Math]::Min([long]$chunkBytes, $archiveBytes - $reader.BaseStream.Position)
            $bytes = $reader.ReadBytes($size)
            if ($bytes.Length -ne $size) {
                throw "Не удалось прочитать часть $number из ZIP-архива."
            }

            $hash = [BitConverter]::ToString($sha256.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
            $header = [ordered]@{
                transfer_id = $transferId
                part = $number
                part_count = $partCount
                sha256 = $hash
            } | ConvertTo-Json -Compress
            $message = $header + "`n" + [Convert]::ToBase64String($bytes)
            $filename = 'part-{0:D6}.txt' -f $number
            if ($message.Length -gt $MaxMessageChars) {
                throw "$filename превышает лимит $MaxMessageChars символов."
            }
            [IO.File]::WriteAllText((Join-Path $staging $filename), $message, [Text.Encoding]::ASCII)
        }
    } finally {
        $reader.Dispose()
        $sha256.Dispose()
    }

    Publish-Export -Staging $staging -Destination $destination -Backup "$work.backup"
    Write-Host "Готово: $destination"
    Write-Host "Файлов для пересылки: $transferFileCount. Отправьте содержимое 00-manifest.txt, затем содержимое каждой части."
    Write-Host 'Если текст части не помещается, отправьте его несколькими сообщениями подряд перед следующей частью.'
} finally {
    [IO.Directory]::Delete($work, $true)
}
