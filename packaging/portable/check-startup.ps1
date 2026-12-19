param([string]$Root = $PSScriptRoot, [switch]$NoDialog)

# Run before the bundled Python interpreter. Check presence only; the release
# verifier performs the full SHA-256 verification separately.
$ErrorActionPreference = 'Stop'
function Show-StartupFailure([string]$Details) {
    $message = "FLProg IDE не удалось запустить. Комплект неполный или повреждён.`n`n$Details`n`nРаспакуйте ZIP целиком в новую папку и запустите IDE из неё."
    Write-Host $message -ForegroundColor Red
    if (-not $NoDialog) {
        try {
            Add-Type -AssemblyName System.Windows.Forms
            [void][Windows.Forms.MessageBox]::Show($message, 'FLProg IDE', 'OK', 'Error')
        } catch { }
    }
}
try {
    $Root = [IO.Path]::GetFullPath($Root)
    $manifest = [IO.Path]::Combine($Root, 'SHA256SUMS.txt')
    $required = @(
        'runtime/python.exe',
        'runtime/pythonw.exe',
        'src/editor/launcher.py',
        'src/editor/flprog_bridge.py',
        'src/editor/flprog_editor.py'
    )
    $missing = New-Object 'System.Collections.Generic.List[string]'
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($relative in $required) {
        if (-not [IO.File]::Exists([IO.Path]::Combine($Root, $relative))) {
            $missing.Add($relative)
        }
    }
    if (-not [IO.File]::Exists($manifest)) {
        $missing.Add('SHA256SUMS.txt')
    } else {
        foreach ($line in [IO.File]::ReadLines($manifest, [Text.Encoding]::UTF8)) {
            if ($line -notmatch '^[0-9A-Fa-f]{64}  (.+)$') {
                throw 'Invalid SHA256SUMS.txt entry.'
            }
            $relative = $Matches[1]
            if ([IO.Path]::IsPathRooted($relative) -or $relative.Contains('\') -or
                $relative -match '(^|/)\.{1,2}(/|$)|//|/$|:') {
                throw 'Invalid path in SHA256SUMS.txt.'
            }
            if (-not $seen.Add($relative)) { throw 'Duplicate SHA256SUMS.txt entry.' }
            if (-not [IO.File]::Exists([IO.Path]::Combine($Root, $relative))) {
                $missing.Add($relative)
            }
        }
        if ($seen.Count -eq 0) { throw 'SHA256SUMS.txt is empty.' }
    }
    if ($missing.Count -gt 0) {
        $details = ($missing | Select-Object -Unique -First 12) -join "`n"
        if ($missing.Count -gt 12) { $details += "`n..." }
        Show-StartupFailure $details
        if ($NoDialog) { exit 1 }
        exit 10
    }
    exit 0
} catch {
    Show-StartupFailure $_.Exception.Message
    if ($NoDialog) { exit 1 }
    exit 10
}
