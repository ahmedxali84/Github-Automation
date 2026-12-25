# Build the Windows executable with PyInstaller (pip install -e ".[dev]" first):
#   dist\github-automation-cli.exe   – the terminal prompt and the command line
# The .exe reads .env from its own folder and writes logs\, reports\ and jobs.json there.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$common = @(
    "--noconfirm", "--clean", "--onefile",
    "--paths", ".",
    "--add-data", "src/templates/workflows;src/templates/workflows",
    "--exclude-module", "matplotlib", "--exclude-module", "pytest", "--exclude-module", "yaml"
)

python -m PyInstaller @common --console --name github-automation-cli scripts/exe_cli.py
if ($LASTEXITCODE -ne 0) { throw "CLI build failed" }

Get-ChildItem dist\*.exe | Format-Table Name, @{n = "MB"; e = { [math]::Round($_.Length / 1MB, 1) } }
Write-Host "Copy .env.example next to the .exe as .env."
