
$pipe = New-Object System.IO.Pipes.NamedPipeClientStream(
    ".",
    "SigLIPIndexer",
    [System.IO.Pipes.PipeDirection]::InOut
)

try {
    $pipe.Connect(3000)

    $writer = New-Object System.IO.StreamWriter($pipe)
    $reader = New-Object System.IO.StreamReader($pipe)

    $writer.AutoFlush = $true
    $writer.WriteLine("SHUTDOWN")

    $response = $reader.ReadLine()
    Write-Host "Server response: $response"
}
catch {
    Write-Host "Could not contact indexer: $_"
}
finally {
    $pipe.Dispose()
}
