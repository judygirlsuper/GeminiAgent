$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$NativeDir = Join-Path $Root "native_win"
$OutDir = Join-Path $Root "bin"
$OutExe = Join-Path $OutDir "gemini-agent-uia.exe"

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$Csc = Join-Path $env:SystemRoot "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $Csc)) {
    $Csc = Join-Path $env:SystemRoot "Microsoft.NET\Framework\v4.0.30319\csc.exe"
}
if (-not (Test-Path $Csc)) {
    throw ".NET Framework 4.8 C# compiler (csc.exe) not found."
}

$Sources = @(
    "Models.cs",
    "UISelectors.cs",
    "AccountAndFolders.cs",
    "UiaCore.cs",
    "WindowAndSidebar.cs",
    "Submission.cs",
    "PolicyAndConfirm.cs",
    "Program.cs"
) | ForEach-Object { Join-Path $NativeDir $_ }

& $Csc /nologo /optimize+ /platform:anycpu /target:exe "/out:$OutExe" `
    /reference:System.dll `
    /reference:System.Core.dll `
    /reference:System.Runtime.Serialization.dll `
    /reference:System.Xml.dll `
    /reference:System.Web.Extensions.dll `
    $Sources

if ($LASTEXITCODE -ne 0) {
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

Write-Host "Built: $OutExe"
& $OutExe self-test
exit $LASTEXITCODE
