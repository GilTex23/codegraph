param([switch]$Editable, [switch]$NoPath, [string]$Python = "python")
$ErrorActionPreference = 'Stop'
$options = @()
if ($Editable) { $options += '--editable' }
& $Python -I -X utf8 "$PSScriptRoot\installer.py" @options
if ($LASTEXITCODE -ne 0) { throw "Codegraph installation failed" }
if (!$NoPath) {
    $bin = Join-Path $env:LOCALAPPDATA 'Codegraph\bin'
    $path = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (($path -split ';') -notcontains $bin) {
        $updated = if ($path) { "$path;$bin" } else { $bin }
        [Environment]::SetEnvironmentVariable('Path', $updated, 'User')
        [IO.File]::WriteAllText((Join-Path $bin '.path-owned'), $bin, [Text.UTF8Encoding]::new($false))
    }
    if (($env:Path -split ';') -notcontains $bin) { $env:Path += ";$bin" }
}
