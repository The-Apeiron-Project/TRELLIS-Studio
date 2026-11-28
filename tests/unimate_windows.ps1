param([string]$PayloadRoot=(Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference='Stop'
$root=(Resolve-Path -LiteralPath $PayloadRoot).Path
$scratch=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
$fixture=Join-Path $scratch ('trellis-unimate-windows-'+[guid]::NewGuid().ToString('N'))
$stage=Join-Path $fixture "Studio test's folder"
$shell=Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

function Assert-True([bool]$Condition,[string]$Message) {
    if (-not $Condition) { throw $Message }
}

. (Join-Path $root 'installer\windows\Setup-Preflight.ps1')
$policy=(Get-Content -LiteralPath (Get-SetupUniMateManifestPath) -Raw | ConvertFrom-Json)
$nsi=Get-Content -LiteralPath (Join-Path $root 'installer\windows\StudioSetup.nsi') -Raw
foreach ($url in $policy.license_urls) {
    Assert-True ($nsi.Contains($url)) 'Setup must link the pinned terms.'
}
$script:testDistribution='Fixture-WSL'
function Get-SetupUniMateDistribution([string]$Root,[string]$Requested) {
    if ($Requested -and $Requested -ne $script:testDistribution) { return '' }
    return $script:testDistribution
}
$gpu=[pscustomobject]@{Uuid='fixture'; Driver='551.61'; Compute='8.6'; MemoryMiB=6000; DeviceCount=1}
$compatible=Get-SetupUniMate $gpu $root 'Fixture-WSL'
Assert-True ($compatible.Supported -and $compatible.Distribution -ceq 'Fixture-WSL') 'Minimum viable CUDA/WSL2 profile rejected.'
$gpu.Driver='551.60'
Assert-True ((Get-SetupUniMate $gpu $root).Status -like '*551.61*') 'Old driver not rejected.'
$gpu.Driver='551.61'
$gpu.Compute='12.0'
Assert-True (-not (Get-SetupUniMate $gpu $root).Supported) 'Unqualified CUDA architecture accepted.'
$gpu.Compute='8.9'
$gpu.MemoryMiB=5999
Assert-True (-not (Get-SetupUniMate $gpu $root).Supported) 'Insufficient VRAM accepted.'
$gpu.MemoryMiB=12000
Assert-True (-not (Get-SetupUniMate $gpu $root 'Other-WSL').Supported) 'Unregistered requested WSL distribution accepted.'
$gpu.DeviceCount=2
Assert-True ((Get-SetupUniMate $gpu $root).Status -like '*one NVIDIA GPU*') 'Multiple NVIDIA GPUs accepted.'

function Start-Fixture([string[]]$Arguments,[int]$Expected=0,[string]$Consent='') {
    $output=$Consent | & $shell -NoLogo -NoProfile -ExecutionPolicy Bypass -File $launch @Arguments 2>&1
    Assert-True ($LASTEXITCODE -eq $Expected) "Launcher returned $LASTEXITCODE, expected $Expected. $output"
    return $output -join "`n"
}

try {
    $stageWindows=Join-Path $stage 'installer\windows'
    $stagePython=Join-Path $stage '.venv\Scripts\python.exe'
    foreach ($dir in @($stageWindows,(Split-Path -Parent $stagePython),(Join-Path $stage '.mcp-venv\Scripts'))) {
        [void][IO.Directory]::CreateDirectory($dir)
    }
    foreach ($file in @('Install-Components.ps1','Launch-Installed.ps1')) {
        Copy-Item -LiteralPath (Join-Path $root "installer\windows\$file") -Destination $stageWindows
    }
    Copy-Item -LiteralPath (Get-SetupUniMateManifestPath) -Destination (Join-Path $stage 'installer\unimate-manifest.json')
    $launch=Join-Path $stageWindows 'Launch-Installed.ps1'
    Set-Content -LiteralPath (Join-Path $stageWindows 'Setup-Preflight.ps1') -Encoding ASCII -Value @'
function Get-SetupUniMateManifestHash {
    return (Get-FileHash -LiteralPath (Join-Path $InstallRoot 'installer\unimate-manifest.json') -Algorithm SHA256).Hash
}
function Get-SetupPreflight {
    param($InstallRoot,$BlenderPath,$GpuUuid,$WslDistribution)
    $supported=-not (Test-Path -LiteralPath (Join-Path $InstallRoot 'no-wsl'))
    [pscustomobject]@{
        Gpu=[pscustomobject]@{Supported=$false}; Blender=[pscustomobject]@{Ready=$false}; WSL=[pscustomobject]@{Ready=$false}
        UniMate=[pscustomobject]@{Supported=$supported; Status='Fixture WSL2 not ready.'; Distribution='Fixture-WSL'}
    }
}
'@
    Set-Content -LiteralPath (Join-Path $stageWindows 'check-idle.ps1') -Encoding ASCII -Value @'
param($InstallRoot,[switch]$IgnoreCurrentProcess,[switch]$IgnoreTray)
if(-not $IgnoreCurrentProcess -or -not $IgnoreTray){throw 'Missing guided idle check.'}
'@
    Set-Content -LiteralPath (Join-Path $stage 'Install-Studio.ps1') -Encoding ASCII -Value @'
param([switch]$WorkshopOnly,[switch]$NoLaunch)
if(-not $WorkshopOnly -or -not $NoLaunch){throw 'Workshop bootstrap tried to install extra models or launch Studio.'}
'@
    Set-Content -LiteralPath (Join-Path $stage 'Start-Server.ps1') -Encoding ASCII -Value @'
param([switch]$Configure,[switch]$NoBrowser)
if(-not $Configure -or -not $NoBrowser){throw 'Missing Server setup flags.'}
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'configured'), 'true')
'@
    Add-Type -TypeDefinition @'
using System;
using System.IO;
public static class UniMateWindowsFixture {
    public static int Main(string[] args) {
        if (args.Length < 2 || !args[1].EndsWith("install_unimate.py")) return 0;
        string root = args[3];
        File.AppendAllText(Path.Combine(root, "calls"), String.Join("\n", args) + "\n\n");
        if (File.Exists(Path.Combine(root, "fail"))) {
            Console.Error.WriteLine("UniMate setup: fixture download interrupted");
            return 7;
        }
        var folder = Path.Combine(root, "runtime", "unimate");
        Directory.CreateDirectory(folder);
        var output = Path.Combine(folder, "local.json");
        if (!File.Exists(output)) File.WriteAllText(output, "{\"enabled\":true}");
        return 0;
    }
}
'@ -OutputAssembly $stagePython -OutputType WindowsApplication
    Copy-Item -LiteralPath $stagePython -Destination (Join-Path $stage 'TRELLIS Studio Tray.exe')
    foreach ($file in @('bundled-web.json','.trellis-setup-test')) {
        Set-Content -LiteralPath (Join-Path $stage $file) -Value '{}' -Encoding ASCII
    }
    $calls=Join-Path $stage 'calls'
    $failure=Join-Path $stage 'fail'
    $blocked=Join-Path $stage 'no-wsl'
    $receipt=Join-Path $stage 'config\component-install.json'
    $local=Join-Path $stage 'runtime\unimate\local.json'

    Start-Fixture @('-Mode','PrepareWorkshop','-NoBrowser') | Out-Null
    Assert-True (-not (Test-Path -LiteralPath $calls)) 'Workshop installed UniMate without opt-in.'
    $declined=Start-Fixture @('-Mode','UniMate','-NoBrowser') 3 'DECLINE'
    Assert-True ($declined -like '*terms were not accepted*' -and -not (Test-Path -LiteralPath $calls)) 'Declining terms invoked provisioning.'
    [IO.File]::WriteAllText($blocked,'true')
    $deferred=Start-Fixture @('-Mode','UniMate','-AcceptUniMateModelLicenses','-NoBrowser') 3
    Assert-True ($deferred -like '*Fixture WSL2 not ready*' -and -not (Test-Path -LiteralPath $calls)) 'Unsupported WSL reached provisioning.'
    [IO.File]::Delete($blocked)
    [IO.File]::WriteAllText($failure,'true')
    $interrupted=Start-Fixture @('-Mode','Retry','-NoBrowser') 3
    Assert-True ($interrupted -like '*fixture download interrupted*' -and -not (Test-Path -LiteralPath $local)) 'Interrupted download was not resumable.'
    $state=Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    Assert-True ($state.components.unimate.status -ceq 'failed' -and $state.licenses.unimate -ceq (Get-SetupUniMateManifestHash)) 'Failure did not persist the consent for repair.'
    [IO.File]::Delete($failure)
    Start-Fixture @('-Mode','Retry','-NoBrowser') | Out-Null
    $state=Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    Assert-True ($state.components.unimate.status -ceq 'ready' -and (Test-Path -LiteralPath $local)) 'Repair did not complete.'
    $invocations=[IO.File]::ReadAllText($calls).Trim() -split "`n`n"
    Assert-True ($invocations.Count -eq 2) 'Repair did not reuse consent with a single retry.'
    foreach ($call in $invocations) {
        $expected=@('-u',(Join-Path $stage 'installer\install_unimate.py'),'--install-root',$stage,'--distribution','Fixture-WSL','--accept-model-licenses')
        Assert-True ((($call -split "`n") -join '|') -ceq ($expected -join '|')) 'Provisioning arguments changed or split.'
    }
    foreach ($edition in @('PrepareWorkshop','ServerSetup')) {
        [IO.File]::WriteAllText($local,'{"enabled":false}')
        Start-Fixture @('-Mode',$edition,'-Guided','-NoBrowser','-WithUniMate','-AcceptUniMateModelLicenses') | Out-Null
        Assert-True ((Get-Content -LiteralPath $local -Raw | ConvertFrom-Json).enabled -eq $false) 'Edition setup changed the existing disabled preference.'
    }
    Assert-True (Test-Path -LiteralPath (Join-Path $stage 'configured')) 'Optional installation prevented Server setup.'
    $before=[IO.File]::ReadAllText($calls)
    Start-Fixture @('-Mode','PrepareWorkshop','-Guided','-NoBrowser','-SkipUniMate') | Out-Null
    Start-Fixture @('-Mode','Retry','-NoBrowser') | Out-Null
    Assert-True ([IO.File]::ReadAllText($calls) -ceq $before) 'Repair re-added a component explicitly cleared in Setup.'
    Write-Output 'UniMate Windows checks passed: prerequisites, consent, opt-in, deferred/incomplete recovery, Desktop, Server and disabled settings.'
} finally {
    if (Test-Path -LiteralPath $fixture) {
        $resolved=(Resolve-Path -LiteralPath $fixture).Path
        if ((Split-Path -Parent $resolved) -ne $scratch -or (Split-Path -Leaf $resolved) -notmatch '^trellis-unimate-windows-[a-f0-9]{32}$') {
            throw 'Refusing to remove an unexpected fixture path.'
        }
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
