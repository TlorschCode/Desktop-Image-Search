param(
    [switch]$Log,

    [string]$LogPath = "$env:TEMP\SigLIPWatcher.log",

    [string]$WatchPath = "$env:USERPROFILE\Downloads",

    [string]$PipeName = "SigLIPIndexer",

    [int]$ConnectTimeoutMs = 5000,

    [int]$FileTimeoutSeconds = 120,

    # Files not modified for at least this long skip the stability polling.
    [int]$SettleSeconds = 10
)

$ErrorActionPreference = "Stop"

# Supported image formats
$ImageExtensions = @(
    # Common formats
    ".jpg", ".jpeg", ".jpe",
    ".png",
    ".webp",
    ".gif",
    ".bmp",

    # Formats requiring additional Pillow support
    ".avif",
    ".heic", ".heif",
    ".jxl"
)

# Successfully indexed files and their last-known fingerprints.
$IndexedFiles = @{}

# -------------------------------------------------------------------
# Logging
# -------------------------------------------------------------------

function Write-Log {
    param(
        [string]$Message,

        [ValidateSet("INFO", "WARN", "ERROR")]
        [string]$Level = "INFO"
    )

    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$timestamp] [$Level] $Message"

    Write-Host $line

    if ($Log) {
        Add-Content -LiteralPath $LogPath -Value $line
    }
}

# -------------------------------------------------------------------
# File utilities
# -------------------------------------------------------------------

function Get-FileFingerprint {
    param([string]$File)

    try {
        $item = Get-Item -LiteralPath $File -ErrorAction Stop
        return "$($item.Length):$($item.LastWriteTimeUtc.Ticks)"
    }
    catch {
        return $null
    }
}

function Test-ImageFile {
    param([string]$File)

    $extension = [System.IO.Path]::GetExtension($File).ToLowerInvariant()
    return $ImageExtensions -contains $extension
}

function Wait-ForFile {
    param([string]$File)

    # Fast path: a file that hasn't been modified recently is almost
    # certainly finished. Confirm it isn't locked and skip the polling.
    # If it is missing, locked, or recently modified, fall through to
    # the full stability check below.
    try {
        $item = Get-Item -LiteralPath $File -ErrorAction Stop
        $age = [DateTime]::UtcNow - $item.LastWriteTimeUtc

        if ($age.TotalSeconds -ge $SettleSeconds) {
            $stream = [System.IO.File]::Open(
                $File,
                [System.IO.FileMode]::Open,
                [System.IO.FileAccess]::Read,
                [System.IO.FileShare]::None
            )

            $stream.Dispose()
            return $true
        }
    }
    catch {
        # Fall through to the stability check.
    }

    $previousFingerprint = $null
    $stableCount = 0
    $deadline = [DateTime]::UtcNow.AddSeconds($FileTimeoutSeconds)

    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
                return $false
            }

            $fingerprint = Get-FileFingerprint $File

            if ($null -eq $fingerprint) {
                $stableCount = 0
            }
            elseif ($fingerprint -eq $previousFingerprint) {
                $stableCount++

                if ($stableCount -ge 3) {
                    $stream = [System.IO.File]::Open(
                        $File,
                        [System.IO.FileMode]::Open,
                        [System.IO.FileAccess]::Read,
                        [System.IO.FileShare]::None
                    )

                    $stream.Dispose()
                    return $true
                }
            }
            else {
                $stableCount = 0
                $previousFingerprint = $fingerprint
            }
        }
        catch {
            $stableCount = 0
        }

        Start-Sleep -Milliseconds 1000
    }

    return $false
}

# -------------------------------------------------------------------
# Named-pipe communication
# -------------------------------------------------------------------

function Send-IndexerCommand {
    param(
        [string]$Command,
        [string]$File
    )

    $pipe = $null
    $writer = $null
    $reader = $null

    try {
        $pipe = New-Object System.IO.Pipes.NamedPipeClientStream(
            ".",
            $PipeName,
            [System.IO.Pipes.PipeDirection]::InOut
        )

        $pipe.Connect($ConnectTimeoutMs)
        $pipe.ReadMode = [System.IO.Pipes.PipeTransmissionMode]::Message

        $writer = New-Object System.IO.StreamWriter(
            $pipe,
            [System.Text.UTF8Encoding]::new($false),
            1024,
            $true
        )

        $reader = New-Object System.IO.StreamReader(
            $pipe,
            [System.Text.UTF8Encoding]::new($false),
            $false,
            1024,
            $true
        )

        $writer.AutoFlush = $true

        $message = "$Command|$File"

        Write-Log "Sending command to indexer: $message"

        $writer.WriteLine($message)

        $response = $reader.ReadLine()

        if ([string]::IsNullOrWhiteSpace($response)) {
            Write-Log "Indexer returned an empty response: $message" "ERROR"
            return $false
        }

        Write-Log "Indexer response: $response"
        
        if ($response -in @("SHUTTING_DOWN", "SHUTDOWN")) {
            Write-Log "Indexer is shutting down." "WARN"
            return $false
        }
        
        # Accepted responses.
        switch ($Command) {
            "INDEX" {
                if ($response -in @("OK", "INDEXED", "ALREADY_INDEXED")) {
                    return $true
                }
            }

            "DELETE" {
                if ($response -in @("OK", "DELETED", "NOT_FOUND")) {
                    return $true
                }
            }
        }

        Write-Log "Indexer reported a failure: $response" "WARN"
        return $false
    }
    catch {
        Write-Log "Failed to communicate with indexer for '$File': $_" "ERROR"
        return $false
    }
    finally {
        if ($reader) { $reader.Dispose() }
        if ($writer) { $writer.Dispose() }
        if ($pipe) { $pipe.Dispose() }
    }
}

function Send-ImageToIndexer {
    param([string]$File)

    return Send-IndexerCommand "INDEX" $File
}

function Send-DeleteToIndexer {
    param([string]$File)

    return Send-IndexerCommand "DELETE" $File
}

# -------------------------------------------------------------------
# Image processing
# -------------------------------------------------------------------

function Process-Image {
    param([string]$File)

    if (-not (Test-ImageFile $File)) {
        return
    }

    Write-Log "Detected image: $File"

    if (-not (Wait-ForFile $File)) {
        Write-Log "File did not become available: $File" "WARN"
        return
    }

    $fingerprint = Get-FileFingerprint $File

    if ($null -eq $fingerprint) {
        Write-Log "Could not inspect file: $File" "WARN"
        return
    }

    # Skip files that have already been indexed without changes.
    if ($IndexedFiles.ContainsKey($File) -and
        $IndexedFiles[$File] -eq $fingerprint) {

        Write-Log "Skipping unchanged image: $File"
        return
    }

    if (Send-ImageToIndexer $File) {
        $IndexedFiles[$File] = $fingerprint
        Write-Log "Successfully submitted image: $File"
    }
    else {
        Write-Log "Image indexing failed: $File" "ERROR"
    }
}

# -------------------------------------------------------------------
# Image deletion
# -------------------------------------------------------------------

function Process-DeletedImage {
    param([string]$File)

    if (-not (Test-ImageFile $File)) {
        return
    }

    Write-Log "Detected deleted image: $File"

    # Remove the local fingerprint even if the database request fails.
    # The database deletion itself is handled independently.
    $IndexedFiles.Remove($File)

    if (Send-DeleteToIndexer $File) {
        Write-Log "Successfully submitted deletion: $File"
    }
    else {
        Write-Log "Image deletion failed: $File" "ERROR"
    }
}

# -------------------------------------------------------------------
# Startup
# -------------------------------------------------------------------

if (-not (Test-Path -LiteralPath $WatchPath -PathType Container)) {
    throw "Watch directory does not exist: $WatchPath"
}

# Resolve the directory to an absolute path.
$WatchPath = (Resolve-Path -LiteralPath $WatchPath).Path

if ($Log) {
    Write-Log "Logging enabled. Log file: $LogPath"
}

Write-Log "Starting SigLIP watcher."
Write-Log "Watching: $WatchPath"
Write-Log "Named pipe: $PipeName"

$watcher = New-Object System.IO.FileSystemWatcher
$watcher.Path = $WatchPath
$watcher.Filter = "*"
$watcher.IncludeSubdirectories = $false
$watcher.InternalBufferSize = 65536

# Register events before scanning so changes during startup aren't missed.
$watcher.EnableRaisingEvents = $false

$eventNames = @("Created", "Changed", "Renamed", "Deleted")

try {
    foreach ($eventName in $eventNames) {
        Register-ObjectEvent `
            -InputObject $watcher `
            -EventName $eventName `
            -SourceIdentifier "SigLIPWatcher.$eventName" |
            Out-Null
    }

    $watcher.EnableRaisingEvents = $true

    # Startup reconciliation: submit existing images.
    Write-Log "Scanning existing images..."

    Get-ChildItem -LiteralPath $WatchPath -File | ForEach-Object {
        if (Test-ImageFile $_.FullName) {
            Process-Image $_.FullName
        }
    }

    Write-Log "Initial scan complete."
    Write-Log "Watcher is running. Press Ctrl+C to stop."

    # ----------------------------------------------------------------
    # Main event loop
    # ----------------------------------------------------------------

    while ($true) {
        $event = Wait-Event -Timeout 1

        if ($null -eq $event) {
            continue
        }

        # Collect events before processing them.
        $filesToProcess = [System.Collections.Generic.HashSet[string]]::new(
            [System.StringComparer]::OrdinalIgnoreCase
        )

        $filesToDelete = [System.Collections.Generic.HashSet[string]]::new(
            [System.StringComparer]::OrdinalIgnoreCase
        )

        do {
            try {
                $eventArgs = $event.SourceEventArgs

                if ($eventArgs -is [System.IO.RenamedEventArgs]) {
                    # Renaming means the old database path is no longer valid.
                    $filesToDelete.Add($eventArgs.OldFullPath) | Out-Null
                    $filesToProcess.Add($eventArgs.FullPath) | Out-Null
                }
                elseif ($event.SourceIdentifier -eq "SigLIPWatcher.Deleted") {
                    $filesToDelete.Add($eventArgs.FullPath) | Out-Null
                }
                else {
                    $filesToProcess.Add($eventArgs.FullPath) | Out-Null
                }
            }
            catch {
                Write-Log "Could not read filesystem event: $_" "WARN"
            }

            Remove-Event -EventIdentifier $event.EventIdentifier

            $event = Get-Event |
                Where-Object {
                    $_.SourceIdentifier -like "SigLIPWatcher.*"
                } |
                Select-Object -First 1

        } while ($null -ne $event)

        # Process deletions first, then additions/modifications.
        foreach ($file in $filesToDelete) {
            Process-DeletedImage $file
        }

        foreach ($file in $filesToProcess) {
            Process-Image $file
        }
    }
}
finally {
    Write-Log "Stopping watcher..."

    if ($watcher) {
        $watcher.EnableRaisingEvents = $false
        $watcher.Dispose()
    }

    foreach ($eventName in $eventNames) {
        Unregister-Event `
            -SourceIdentifier "SigLIPWatcher.$eventName" `
            -ErrorAction SilentlyContinue
    }

    Get-Event |
        Where-Object {
            $_.SourceIdentifier -like "SigLIPWatcher.*"
        } |
        Remove-Event -ErrorAction SilentlyContinue

    Write-Log "Watcher stopped."
}