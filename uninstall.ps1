param([string]$Python = "python")
$ErrorActionPreference = 'Stop'
$bin = Join-Path $env:LOCALAPPDATA 'Codegraph\bin'
$marker = Join-Path $bin '.path-owned'
& $Python -I -X utf8 "$PSScriptRoot\installer.py" --uninstall
if ($LASTEXITCODE -ne 0) { throw "Codegraph removal failed" }
if ((Test-Path -LiteralPath $marker) -and [IO.File]::ReadAllText($marker, [Text.Encoding]::UTF8) -eq $bin) {
    $path = [Environment]::GetEnvironmentVariable('Path', 'User')
    [Environment]::SetEnvironmentVariable('Path', (($path -split ';' -ne $bin) -join ';'), 'User')
    $env:Path = ($env:Path -split ';' -ne $bin) -join ';'
    Remove-Item -LiteralPath $marker
}
