param(
    [Parameter(Mandatory=$true)][string]$InstallRoot,
    [Parameter(Mandatory=$true)][ValidateSet('Install','Uninstall','ServerStartup')][string]$Action,
    [ValidateSet(0,1)][int]$DesktopShortcut=0,
    [ValidateSet(0,1)][int]$ServerMode=0
)
$ErrorActionPreference='Stop'
$installRoot=[IO.Path]::GetFullPath($InstallRoot)
$launcher=Join-Path $installRoot 'installer\windows\Launch.cmd'
$tray=Join-Path $installRoot 'TRELLIS Studio Tray.exe'
$icon=Join-Path $installRoot 'installer\windows\trellis-studio.ico'
$programs=[Environment]::GetFolderPath('Programs')
$desktop=[Environment]::GetFolderPath('DesktopDirectory')
if (-not $programs) { throw 'Windows did not resolve the Start menu folder.' }
$preview=Test-Path -LiteralPath (Join-Path $installRoot '.trellis-setup-test') -PathType Leaf
$guided=$preview -or (Test-Path -LiteralPath (Join-Path $installRoot '.trellis-guided-setup') -PathType Leaf)
$studioName=if ($preview) {'TRELLIS Studio Setup Test'} else {'TRELLIS Studio'}
$serverName=if ($preview) {'TRELLIS Server Setup Test'} else {'TRELLIS Server'}
$menu=Join-Path $programs $studioName
$desktopName=$studioName+'.lnk'
$serverDesktopName=$serverName+'.lnk'
$desktopDescription=$studioName+' (Windows Setup)'
$previousRigLabel='Install generation and UniRig.lnk'
$rigLabel=if ($guided) {'Install UniRig.lnk'} else {$previousRigLabel}
$links=@(
    @{ Name='TRELLIS Studio.lnk'; Arguments='--mode desktop --start'; Target=$tray; Legacy='' }
    @{ Name='Install TRELLIS generation.lnk'; Arguments='Generation' }
    @{ Name=$rigLabel; Arguments='Rig' }
    @{ Name='Install Pixal3D.lnk'; Arguments='Pixal3D' }
    @{ Name='Install Kimodo motion generation.lnk'; Arguments='Kimodo' }
    @{ Name='Install UniMate motion generation.lnk'; Arguments='UniMate' }
    @{ Name='Stop TRELLIS Studio.lnk'; Arguments='Stop' }
)
if ($guided) { $links+=@(@{ Name='Repair or resume components.lnk'; Arguments='Retry' }) }
if ($ServerMode -or $Action -eq 'Uninstall') {
    $links+=@(
        @{ Name='TRELLIS Server.lnk'; Arguments='--mode server --start'; Target=$tray; Legacy='Server' }
        @{ Name='Configure TRELLIS Server.lnk'; Arguments='ConfigureServer' }
        @{ Name='Stop TRELLIS Server.lnk'; Arguments='StopServer' }
    )
}
$shell=New-Object -ComObject WScript.Shell

function Update-StudioShortcut([string]$Path,[string]$Arguments,[string]$Target=$launcher,[string]$Legacy=$Arguments,[switch]$OnDesktop,[switch]$Remove) {
    $exists=Test-Path -LiteralPath $Path
    $removeShortcut=$Remove -or $Action -eq 'Uninstall'
    if (-not $exists -and ($removeShortcut -or ($OnDesktop -and $DesktopShortcut -eq 0))) { return }
    $shortcut=$null
    try {
        try { $shortcut=$shell.CreateShortcut($Path) }
        catch {
            if (-not $exists) { throw }
            Write-Output "Kept an existing shortcut at $Path."
            return
        }
        $owned=($shortcut.TargetPath -ieq $Target -and $shortcut.Arguments -ceq $Arguments) -or
            ($shortcut.TargetPath -ieq $launcher -and $shortcut.Arguments -ceq $Legacy)
        if ($exists -and (-not $owned -or ($OnDesktop -and $shortcut.Description -cne $desktopDescription))) {
            Write-Output "Kept an existing shortcut at $Path."
            return
        }
        if ($removeShortcut) {
            Remove-Item -LiteralPath $Path
            return
        }
        $shortcut.TargetPath=$Target
        $shortcut.Arguments=$Arguments
        $shortcut.WorkingDirectory=$installRoot
        $shortcut.IconLocation="$icon,0"
        if ($OnDesktop) { $shortcut.Description=$desktopDescription }
        $shortcut.Save()
    } finally {
        if ($null -ne $shortcut) { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut) }
    }
}

function Update-ServerStartup([bool]$Enabled) {
    $startup=[Environment]::GetFolderPath('Startup')
    if (-not $startup) { if ($Enabled) { throw 'Windows did not resolve the Startup folder.' }; return }
    $path=Join-Path $startup $serverDesktopName
    $target=$tray
    $arguments='--mode server --start --no-browser'
    $legacyTarget=Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $legacyArguments='-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+(Join-Path $installRoot 'Start-Server.ps1')+'" -NoBrowser'
    $exists=Test-Path -LiteralPath $path -PathType Leaf
    if (-not $exists -and -not $Enabled) { return }
    $shortcut=$shell.CreateShortcut($path)
    try {
        $owned=($shortcut.TargetPath -ieq $target -and $shortcut.Arguments -ceq $arguments) -or
            ($shortcut.TargetPath -ieq $legacyTarget -and $shortcut.Arguments -ceq $legacyArguments)
        if ($exists -and -not $owned) {
            if ($Enabled) { throw 'Another TRELLIS installation already owns the Startup shortcut.' }
            return
        }
        if (-not $Enabled) { Remove-Item -LiteralPath $path; return }
        if(-not(Test-Path -LiteralPath $target -PathType Leaf)){throw 'Build or reinstall the TRELLIS tray application before enabling automatic startup.'}
        $shortcut.TargetPath=$target
        $shortcut.Arguments=$arguments
        $shortcut.WorkingDirectory=$installRoot
        $shortcut.IconLocation="$icon,0"
        $shortcut.Save()
    } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut) }
}

try {
    if ($Action -eq 'ServerStartup') {
        $config=Get-Content -LiteralPath (Join-Path $installRoot 'config\server.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        Update-ServerStartup ([bool]$config.autostart)
        return
    }
    if ($Action -eq 'Install') {
        if (-not (Test-Path -LiteralPath $launcher -PathType Leaf) -or -not (Test-Path -LiteralPath $icon -PathType Leaf) -or -not(Test-Path -LiteralPath $tray -PathType Leaf)) {
            throw 'Studio launcher or application icon is missing.'
        }
        New-Item -ItemType Directory -Path $menu -Force | Out-Null
    }
    foreach ($link in $links) {
        if($link.Target){Update-StudioShortcut (Join-Path $menu $link.Name) $link.Arguments -Target $link.Target -Legacy $link.Legacy}
        else{Update-StudioShortcut (Join-Path $menu $link.Name) $link.Arguments}
    }
    if ($guided) { Update-StudioShortcut (Join-Path $menu $previousRigLabel) 'Rig' -Remove }
    if ($desktop) {
        if (-not $ServerMode -or $Action -eq 'Uninstall') {
            Update-StudioShortcut (Join-Path $desktop $desktopName) '--mode desktop --start' -Target $tray -Legacy '' -OnDesktop
        }
        if ($ServerMode -or $Action -eq 'Uninstall') {
            Update-StudioShortcut (Join-Path $desktop $serverDesktopName) '--mode server --start' -Target $tray -Legacy 'Server' -OnDesktop
        }
    } elseif ($Action -eq 'Install' -and $DesktopShortcut -eq 1) {
        throw 'Windows did not resolve the Desktop folder.'
    }
    if ($Action -eq 'Uninstall' -and (Test-Path -LiteralPath $menu -PathType Container) -and
        -not @(Get-ChildItem -LiteralPath $menu -Force).Count) {
        # Keep a same-name folder if a user added any other shortcuts to it.
        [IO.Directory]::Delete($menu)
    }
    if ($Action -eq 'Uninstall') { Update-ServerStartup $false }
} finally {
    [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
}
