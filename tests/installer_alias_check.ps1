# install.ps1 must refuse the checkout it runs from, whatever name leads to it,
# and every other Git checkout. The windows-installer job runs this with
# PowerShell 7 and with Windows PowerShell 5.1, tests/test_installers.py where
# pwsh is installed. Sources and targets are disposable repositories below
# RUNNER_TEMP, never the checkout this file belongs to.
$ErrorActionPreference = 'Stop'
$onWindows = [System.IO.Path]::DirectorySeparatorChar -eq '\'
$top = Join-Path $env:RUNNER_TEMP ('alias-check-' + [guid]::NewGuid().ToString('N'))
$real = Join-Path $top 'real'    # every file; the snapshots are taken here
$names = Join-Path $top 'names'  # only links to directories in $real
New-Item -ItemType Directory -Path $real, $names | Out-Null

function Invoke-Git {
    & git -c user.name=test -c user.email=test@example.invalid -c core.autocrlf=false @args
    if ($LASTEXITCODE -ne 0) { throw "git $args failed" }
}

function New-Installation([string]$Path) {
    New-Item -ItemType Directory -Path (Join-Path $Path 'references') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $Path 'SKILL.md') -Value "---`nname: ros2-engineering-skills`n---"
    Set-Content -LiteralPath (Join-Path $Path 'references/note.md') -Value 'note'
}

function New-Repository([string]$Path) {
    # One commit and an uncommitted file. Without scripts/ no runtime check is run.
    New-Installation $Path
    Copy-Item -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) 'install.ps1') -Destination $Path
    Invoke-Git -C $Path init --quiet
    Invoke-Git -C $Path add .
    Invoke-Git -C $Path commit --quiet -m 'only commit'
    Set-Content -LiteralPath (Join-Path $Path 'uncommitted.txt') -Value 'not in any commit'
}

function New-DirectoryLink([string]$Path, [string]$Target) {
    # A junction needs no privilege on Windows and does not exist elsewhere.
    $kind = if ($onWindows) { 'Junction' } else { 'SymbolicLink' }
    New-Item -ItemType $kind -Path $Path -Target $Target | Out-Null
}

function Get-Snapshot([string]$Path) {
    # Every entry with its bytes, .git included.
    $entries = Get-ChildItem -LiteralPath $Path -Recurse -Force | ForEach-Object {
        if ($_.PSIsContainer) { $_.FullName }
        else { $_.FullName + ' ' + [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($_.FullName)) }
    }
    return ($entries | Sort-Object) -join "`n"
}

$checkout = Join-Path $real 'checkout'
New-Repository $checkout
$outer = Join-Path $real 'outer/ros2-engineering-skills'
New-Installation $outer
New-Repository (Join-Path $outer 'nested')
Invoke-Git clone --quiet $checkout (Join-Path $real 'clone')
Invoke-Git -C $checkout worktree add --quiet -b side (Join-Path $real 'worktree')
Invoke-Git -C (Join-Path $outer 'nested') worktree add --quiet -b side (Join-Path $real 'nested-worktree')
$linked = Join-Path $names 'linked'
New-DirectoryLink $linked $real
New-DirectoryLink (Join-Path $names 'into') $checkout
New-DirectoryLink (Join-Path $names 'references') (Join-Path $checkout 'references')

$unsafe = 'Refusing unsafe target'
$inside = "$unsafe.*it is this checkout, or lies inside it"
$other = 'it holds a \.git entry.*update that checkout with git pull or choose another target'
$cases = @(
    @{ Name = 'linked parent'; Source = $checkout; Target = (Join-Path $linked 'checkout'); Reason = $inside },
    @{ Name = 'started through the link'; Source = (Join-Path $linked 'checkout')
       Target = $checkout; Reason = $inside },
    @{ Name = 'new directory inside the checkout'; Source = $checkout
       Target = (Join-Path $names 'into/nested/ros2-engineering-skills'); Reason = $inside },
    @{ Name = 'linked directory inside the checkout'; Source = $checkout
       Target = (Join-Path $names 'references/ros2-engineering-skills'); Reason = $inside },
    @{ Name = 'other letter case'; Source = $checkout; Target = (Join-Path $real 'CHECKOUT'); Reason = $unsafe },
    @{ Name = 'contains the checkout'; Source = (Join-Path $outer 'nested'); Target = $outer
       Reason = "$unsafe.*it contains this checkout" },
    @{ Name = 'contains the checkout, linked'; Source = (Join-Path $outer 'nested')
       Target = (Join-Path $linked 'outer/ros2-engineering-skills'); Reason = "$unsafe.*it contains this checkout" },
    @{ Name = 'contains the repository of the checkout'; Source = (Join-Path $real 'nested-worktree')
       Target = $outer; Reason = "$unsafe.*it contains the repository of this checkout" },
    @{ Name = 'clone'; Source = $checkout; Target = (Join-Path $real 'clone'); Reason = $other },
    @{ Name = 'linked worktree'; Source = $checkout; Target = (Join-Path $real 'worktree'); Reason = $other },
    @{ Name = 'main checkout of a linked worktree'; Source = (Join-Path $real 'worktree')
       Target = $checkout; Reason = $other }
)
$modes = @(@{ Force = $true; DryRun = $true }, @{ Force = $true }, @{ Force = $true; Link = $true })
$drive = $null
try {
    if ($onWindows) {
        $drive = 'ZYXWVUTSRQPONM'.ToCharArray() | ForEach-Object { "${_}:" } |
            Where-Object { -not [System.IO.Directory]::Exists("$_\") } | Select-Object -First 1
        & subst $drive $real
        if ($LASTEXITCODE -ne 0) { throw "subst $drive failed" }
        $cases += @{ Name = 'substituted drive'; Source = $checkout; Target = "$drive\checkout"; Reason = $inside }
    }
    $before = Get-Snapshot $real
    foreach ($case in $cases) {
        foreach ($mode in $modes) {
            $label = "$($case['Name']) (-$($mode.Keys -join ' -'))"
            $refused = $false
            try {
                & (Join-Path $case['Source'] 'install.ps1') -Target $case['Target'] @mode | Out-Null
            }
            catch {
                if ($_.Exception.Message -notmatch $case['Reason']) { throw }
                $refused = $true
            }
            if ((Get-Snapshot $real) -cne $before) { throw "Files changed: $label" }
            if (-not $refused) { throw "Not refused: $label" }
        }
    }
    if ($cases.Count -lt 11) { throw "Only $($cases.Count) cases ran" }
}
finally {
    if ($drive) { & subst $drive /D }
}

# A sibling of the checkout still installs through the linked parent, and a
# link to the checkout inside the old installation is removed, not entered,
# when local changes are given up (installer_backup_check.ps1 has the rest).
$before = Get-Snapshot $checkout
$sibling = Join-Path $linked 'ros2-engineering-skills'
& (Join-Path $checkout 'install.ps1') -Target $sibling
New-DirectoryLink (Join-Path $sibling 'to-the-checkout') $checkout
& (Join-Path $checkout 'install.ps1') -Target $sibling -Force -DiscardLocalChanges
if (Test-Path -LiteralPath (Join-Path $sibling 'to-the-checkout')) { throw 'The old installation was not replaced' }
if (-not (Test-Path -LiteralPath (Join-Path $sibling 'SKILL.md') -PathType Leaf)) { throw 'SKILL.md was not installed' }
if ((Get-Snapshot $checkout) -cne $before) { throw 'Replacing an installation changed the checkout' }
$left = @(Get-ChildItem -LiteralPath $real -Force | Where-Object { $_.Name -like '.*' })
if ($left.Count -ne 0) { throw "Left behind: $($left.Name -join ', ')" }
Write-Output "$($cases.Count) targets refused with PowerShell $($PSVersionTable.PSVersion)"
