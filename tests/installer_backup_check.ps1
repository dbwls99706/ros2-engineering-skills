# install.ps1 -Force must never delete a file that somebody changed or added in
# the installation it replaces. The windows-installer job runs this with
# PowerShell 7 and with Windows PowerShell 5.1, tests/test_installer_backups.py
# where pwsh is installed. Everything lies below RUNNER_TEMP.
$ErrorActionPreference = 'Stop'
$onWindows = [System.IO.Path]::DirectorySeparatorChar -eq '\'
$name = 'ros2-engineering-skills'
# Windows PowerShell 5.1 reads this file in the code page of the computer, so
# Hangul is written as numbers.
$top = Join-Path $env:RUNNER_TEMP ("backup check [1] $([char]0xB85C)$([char]0xBD07) " +
    [guid]::NewGuid().ToString('N').Substring(0, 8))
$checkout = Join-Path $top 'checkout'
# New-Item takes brackets in the target of a link for a pattern.
$outside = Join-Path $env:RUNNER_TEMP ('outside-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$script:passed = 0

function Set-Text([string]$Path, [string]$Text) {
    [System.IO.Directory]::CreateDirectory((Split-Path -Parent $Path)) | Out-Null
    [System.IO.File]::WriteAllText($Path, $Text)
}

function Assert-Text([string]$Path, [string]$Text, [string]$Label) {
    if (-not [System.IO.File]::Exists($Path)) { throw "${Label}: $Path is gone" }
    if ([System.IO.File]::ReadAllText($Path) -cne $Text) { throw "${Label}: $Path has other content" }
}

function Install-Skill([string]$Target, [hashtable]$Options) {
    # The output and the warnings as one string.
    return @(& (Join-Path $checkout 'install.ps1') -Target $Target @Options 3>&1 |
            ForEach-Object { "$_" }) -join "`n"
}

function New-Installation([string]$Case, [string]$Below = 'home/.agents/skills') {
    $target = Join-Path (Join-Path (Join-Path $top $Case) $Below) $name
    Install-Skill $target @{} | Out-Null
    if (-not [System.IO.File]::Exists((Join-Path $target 'LEGACY_INSTALL.json'))) { throw "${Case}: no record" }
    return $target
}

function Get-Backup([string]$Target) {
    # Next to the target, and up to two directories above.
    $folder = Split-Path -Parent $Target
    foreach ($level in 1..3) {
        [System.IO.Directory]::GetDirectories($folder) |
            Where-Object { (Split-Path -Leaf $_) -match "^\.(skill-|$name)" }
        $folder = Split-Path -Parent $folder
    }
}

function Assert-Kept([string]$Case, [string]$Target, [string]$Output, [string]$Folder) {
    # Returns the previous installation, which the output has to name.
    $found = @(Get-Backup $Target)
    if ($found.Count -ne 1) { throw "${Case}: expected one backup, found: $($found -join ', ')`n$Output" }
    if ((Split-Path -Parent $found[0]) -ne $Folder) { throw "${Case}: the backup is at $($found[0])" }
    $previous = Join-Path $found[0] 'previous'
    if (-not $Output.Contains($previous)) { throw "${Case}: $previous is not named in: $Output" }
    if (-not [System.IO.File]::Exists((Join-Path $Target 'SKILL.md'))) { throw "${Case}: nothing was installed" }
    $script:passed++
    return $previous
}

function Assert-Deleted([string]$Case, [string]$Target, [string]$Output) {
    $found = @(Get-Backup $Target)
    if ($found.Count -ne 0) { throw "${Case}: left behind: $($found -join ', ')`n$Output" }
    if (-not [System.IO.File]::Exists((Join-Path $Target 'SKILL.md'))) { throw "${Case}: nothing was installed" }
    $script:passed++
}

$root = Split-Path -Parent $PSScriptRoot
Set-Text (Join-Path $checkout 'SKILL.md') "---`nname: ros2-engineering-skills`n---`n"
Set-Text (Join-Path $checkout 'references/note.md') 'note'
Set-Text (Join-Path $checkout 'hooks/hooks.json') '{}'
Copy-Item -LiteralPath (Join-Path $root 'install.ps1') -Destination $checkout
[System.IO.Directory]::CreateDirectory((Join-Path $checkout 'scripts')) | Out-Null
foreach ($script in 'install_skill.py', 'validate_skill.py') {
    Copy-Item -LiteralPath (Join-Path $root "scripts/$script") -Destination (Join-Path $checkout 'scripts')
}
Set-Text (Join-Path $outside 'private.txt') 'not part of the skill'

# As it was installed, while the checkout went on.
$target = New-Installation 'unchanged'
Set-Text (Join-Path $checkout 'references/note.md') 'later'
Set-Text (Join-Path $target 'scripts/__pycache__/a.pyc') 'generated'
$output = Install-Skill $target @{ Force = $true }
Assert-Deleted 'unchanged' $target $output
Assert-Text (Join-Path $target 'references/note.md') 'later' 'unchanged'

# Changed and added files, one of them read-only.
$target = New-Installation 'changed'
$added = Join-Path 'references' "$([char]0xBA54)$([char]0xBAA8) [a] `$b.md"
Set-Text (Join-Path $target 'references/note.md') 'mine'
Set-Text (Join-Path $target $added) 'mine'
(Get-Item -LiteralPath (Join-Path $target $added)).IsReadOnly = $true
$output = Install-Skill $target @{ Force = $true; DryRun = $true }
if ($output -notmatch 'previous=kept in a backup \(changed or added there: ') { throw "Rehearsal: $output" }
Assert-Text (Join-Path $target 'references/note.md') 'mine' 'rehearsal'
$output = Install-Skill $target @{ Force = $true }
$previous = Assert-Kept 'changed' $target $output (Join-Path $top 'changed/home/.agents')
Assert-Text (Join-Path $previous 'references/note.md') 'mine' 'changed'
Assert-Text (Join-Path $previous $added) 'mine' 'changed'
Assert-Text (Join-Path $target 'references/note.md') 'later' 'changed'

# Outside a skills directory the backup stays next to the target; a target
# that is spelled with a separator at its end is the same one.
$target = New-Installation 'elsewhere' 'my tools'
Set-Text (Join-Path $target 'mine.md') 'mine'
$output = Install-Skill ($target + [System.IO.Path]::DirectorySeparatorChar) @{ Force = $true }
$previous = Assert-Kept 'elsewhere' $target $output (Join-Path $top 'elsewhere/my tools')
Assert-Text (Join-Path $previous 'mine.md') 'mine' 'elsewhere'

# A copy of 1.13.1 or earlier has no record.
$target = New-Installation 'no record'
Remove-Item -LiteralPath (Join-Path $target 'LEGACY_INSTALL.json') -Force
$output = Install-Skill $target @{ Force = $true }
Assert-Deleted 'no record, the same files' $target $output
Remove-Item -LiteralPath (Join-Path $target 'LEGACY_INSTALL.json') -Force
Set-Text (Join-Path $target 'references/note.md') 'of an older version'
$output = Install-Skill $target @{ Force = $true }
$previous = Assert-Kept 'no record' $target $output (Join-Path $top 'no record/home/.agents')
Assert-Text (Join-Path $previous 'references/note.md') 'of an older version' 'no record'

# A link in the installation is kept as a link and never entered, not even
# when the installation is deleted. A junction needs no privilege on Windows.
$kind = if ($onWindows) { 'Junction' } else { 'SymbolicLink' }
foreach ($discard in $false, $true) {
    $target = New-Installation "link $discard"
    New-Item -ItemType $kind -Path (Join-Path $target 'to-outside') -Target $outside | Out-Null
    $output = Install-Skill $target @{ Force = $true; DiscardLocalChanges = $discard }
    if ($discard) { Assert-Deleted 'link, given up' $target $output }
    else {
        $previous = Assert-Kept 'link' $target $output (Join-Path $top "link $discard/home/.agents")
        $link = Get-Item -LiteralPath (Join-Path $previous 'to-outside') -Force
        if (-not ($link.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) { throw 'The link was replaced' }
        if ($output -notmatch 'changed or added there: to-outside\.') { throw "The link was entered: $output" }
    }
    Assert-Text (Join-Path $outside 'private.txt') 'not part of the skill' "link $discard"
}

# Without a Python that can compare, nothing is called unchanged.
$target = New-Installation 'no python'
$path = $env:PATH
$tools = Join-Path $outside 'tools'
[System.IO.Directory]::CreateDirectory($tools) | Out-Null
if (-not $onWindows) {  # where the installer needs find
    New-Item -ItemType SymbolicLink -Path (Join-Path $tools 'find') -Target (Get-Command find).Source | Out-Null
}
$env:PATH = $tools
try { $output = Install-Skill $target @{ Force = $true } }
finally { $env:PATH = $path }
$previous = Assert-Kept 'no python' $target $output (Join-Path $top 'no python/home/.agents')
Assert-Text (Join-Path $previous 'references/note.md') 'later' 'no python'

# A hook-free installation is named, and an option that needs another one is refused.
Set-Text (Join-Path $target 'INSTALL_PROVENANCE.json') (
    '{"schema_version": 1, "skill_name": "ros2-engineering-skills", "layout": "knowledge-only"}')
$output = Install-Skill $target @{ Force = $true; DryRun = $true }
if ($output -notmatch 'hook-free copy from scripts/install_skill\.py') { throw "No word about hooks: $output" }
$refused = $false
try { Install-Skill $target @{ DiscardLocalChanges = $true } | Out-Null }
catch {
    if ($_.Exception.Message -notmatch 'requires -Force') { throw }
    $refused = $true
}
if (-not $refused) { throw '-DiscardLocalChanges was accepted without -Force' }

if ($script:passed -ne 8) { throw "Only $($script:passed) cases passed" }
Write-Output "$($script:passed) cases passed with PowerShell $($PSVersionTable.PSVersion)"
