[CmdletBinding()]
param(
    [string]$Target = (Join-Path $HOME '.agents/skills/ros2-engineering-skills'),
    [switch]$Link,
    [switch]$Force,
    # With -Force: also delete files that were changed or added in the previous
    # installation. Without it they are kept in a backup, whose path is printed.
    [switch]$DiscardLocalChanges,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$SkillName = 'ros2-engineering-skills'
# Must equal PROVENANCE_SCHEMA in scripts/install_skill.py (a test keeps the
# two in step).
$ProvenanceSchema = 1
# The Python the bundle's scripts need (README.md); an older one cannot run
# the runtime check of the staged copy.
$MinimumPython = '3.10'
# The answer of install_skill.py --local-files that allows deleting an installation.
$NoLocalFiles = 'no local files'
if ($DiscardLocalChanges -and -not $Force) { throw '-DiscardLocalChanges requires -Force' }
$Root = [System.IO.Path]::GetFullPath($PSScriptRoot)
if ($Target.StartsWith('~')) {
    $Target = Join-Path $HOME $Target.Substring(1).TrimStart('/', '\')
}
$Target = [System.IO.Path]::GetFullPath($Target)
if ($Target.Contains("`n")) {
    # As in install.sh, where a shell would drop it at the end of a name.
    throw 'Refusing unsafe target: a target path with a newline in it is not supported'
}
$HomePath = [System.IO.Path]::GetFullPath($HOME)
$PathRoot = [System.IO.Path]::GetPathRoot($Target)

if ($Target -eq $Root -or
    $Target.StartsWith(
        $Root + [System.IO.Path]::DirectorySeparatorChar,
        [System.StringComparison]::OrdinalIgnoreCase
    ) -or
    $Target -eq $HomePath -or $Target -eq $PathRoot) {
    throw "Refusing unsafe target: $Target"
}

function Get-JsonKind($Value) {
    # The JSON type name, as install_skill.py reports it. ConvertFrom-Json
    # turns a date-like string into [datetime] and an integer into [long] or,
    # when larger, [System.Numerics.BigInteger].
    if ($null -eq $Value) { return 'null' }
    if ($Value -is [bool]) { return 'boolean' }
    if ($Value -is [string] -or $Value -is [datetime]) { return 'string' }
    if ($Value -is [System.Management.Automation.PSCustomObject]) { return 'object' }
    if ($Value -is [double] -or $Value -is [single] -or $Value -is [decimal]) { return 'number' }
    if ($Value -is [System.ValueType]) { return 'integer' }
    return 'array'
}

function Format-Bounded([string]$Text, [int]$Limit) {
    # A multi-megabyte manifest value or message never floods the output.
    if ($Text.Length -le $Limit) { return $Text }
    return $Text.Substring(0, $Limit - 3) + '...'
}

function Format-JsonValue($Value) {
    $Kind = Get-JsonKind $Value
    if ($Kind -eq 'null') { return 'None' }
    if ($Kind -eq 'boolean') { return $(if ($Value) { 'True' } else { 'False' }) }
    if ($Kind -eq 'object') { return '{...}' }
    if ($Kind -eq 'array') { return '[...]' }
    if ($Kind -eq 'string') { return "'" + (Format-Bounded ([string]$Value) 60) + "'" }
    return Format-Bounded ([string]$Value) 60
}

function Get-ManifestProblem([string]$Path) {
    # The identity rule of identity_errors() in scripts/install_skill.py:
    # schema_version is the integer 1 and skill_name is exactly this skill.
    # Returns $null without a manifest, '' for a manifest that passes, and the
    # problems otherwise. Get-Item rather than Test-Path, so a dangling link
    # still counts.
    $Item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $Item) { return $null }
    if ($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        return 'provenance manifest is a symlink'
    }
    if ($Item.PSIsContainer) { return 'provenance manifest is not a regular file' }
    try {
        $Raw = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
        # ConvertFrom-Json unrolls a one-element array into its object, so the
        # raw text decides that the top level is a single object.
        if ($null -eq $Raw -or -not $Raw.TrimStart().StartsWith('{')) {
            return 'provenance manifest is not an object'
        }
        # ConvertFrom-Json also refuses an empty key and keys that differ
        # only in letter case, in any object; install_skill.py refuses both
        # at the top level only (tests/provenance_identity_cases.json).
        $Provenance = $Raw | ConvertFrom-Json
    }
    catch {
        return 'unreadable provenance manifest: ' + (Format-Bounded $_.Exception.Message 200)
    }
    if ($Provenance -isnot [System.Management.Automation.PSCustomObject]) {
        return 'provenance manifest is not an object'
    }
    # Member access ignores letter case ($Provenance.skill_name would also
    # read a "SKILL_NAME" key), so only the exactly named properties count.
    $Properties = @($Provenance.PSObject.Properties)
    $Problems = @()
    $VersionProperty = @($Properties | Where-Object { $_.Name -ceq 'schema_version' })
    if ($VersionProperty.Count -eq 0) {
        $Problems += 'unsupported provenance schema: schema_version is missing'
    }
    else {
        $Version = $VersionProperty[0].Value
        # Exact types: -eq converts to the left operand's type, so a string
        # "1" or JSON true would otherwise pass for 1.
        if (-not (($Version -is [int] -or $Version -is [long]) -and $Version -eq $ProvenanceSchema)) {
            $Problems += "unsupported provenance schema: $(Format-JsonValue $Version) " +
                "($(Get-JsonKind $Version); expected integer $ProvenanceSchema)"
        }
    }
    $NameProperty = @($Properties | Where-Object { $_.Name -ceq 'skill_name' })
    if ($NameProperty.Count -eq 0) {
        $Problems += 'skill_name is missing'
    }
    else {
        $Value = $NameProperty[0].Value
        if (-not (($Value -is [string]) -and ($Value -ceq $SkillName))) {
            $Problems += "skill_name is $(Format-JsonValue $Value) ($(Get-JsonKind $Value)); expected '$SkillName'"
        }
    }
    return ($Problems -join '; ')
}

# The one name Windows gives a directory, whatever junctions, links, mounted
# folders, subst drives, short names or letter case lead to it. .NET Framework,
# under Windows PowerShell 5.1, has no call for it and compiles C# 5 only.
$FinalPathSource = @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace Ros2SkillInstaller
{
    public static class FinalPath
    {
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
        private static extern SafeFileHandle CreateFileW(string name, uint access, uint share,
            IntPtr security, uint disposition, uint flags, IntPtr template);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
        private static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path,
            uint size, uint flags);

        public static string Of(string directory)
        {
            string name = directory;
            if (!name.StartsWith(@"\\?\", StringComparison.Ordinal))
                name = name.StartsWith(@"\\", StringComparison.Ordinal)
                    ? @"\\?\UNC\" + name.Substring(2) : @"\\?\" + name;
            // No access, all sharing, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS for a directory.
            using (SafeFileHandle handle = CreateFileW(name, 0, 7, IntPtr.Zero, 3, 0x02000000, IntPtr.Zero))
            {
                if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
                StringBuilder path = new StringBuilder(32768);
                // VOLUME_NAME_DOS, or VOLUME_NAME_NT for a volume without a drive letter.
                foreach (uint volume in new uint[] { 0, 2 })
                {
                    uint length = GetFinalPathNameByHandleW(handle, path, (uint)path.Capacity, volume);
                    if (length > 0 && length < path.Capacity) return path.ToString();
                }
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }
    }
}
'@

# The steps of install.sh, for /bin/sh; they end with 0 for yes, 1 for no and
# another code when they cannot tell. Those of outside() climb from directory $2
# and look for directory $1. A path from .NET would not do, since it names a bind
# mount and not what is mounted there.
$OutsideSteps = '[ "$1" -ef "$1" ] && cd -P -- "$2" || exit 2; until [ . -ef "$1" ]; do ' +
    'case "$PWD" in /|//) exit 0 ;; esac; cd -P .. || exit 2; done; exit 1'
# A find that is missing or does not know -samefile does not even find itself.
# The /. follows a link, but not into a directory that cannot be entered.
$NotBelowSteps = 'own="$1/."; [ -d "$own" ] || own=$1; ' +
    '[ -n "$(find "$own" -prune -type d -samefile "$own")" ] || exit 2; ' +
    '[ -z "$(find "$2" -type d -samefile "$own" 2>/dev/null)" ]'

function Test-Shell([string]$Steps, [string]$First, [string]$Second) {
    # ArgumentList keeps every argument as it is; PowerShell before 7.3 breaks quotes in one.
    $Start = New-Object System.Diagnostics.ProcessStartInfo '/bin/sh'
    foreach ($Argument in @('-c', $Steps, 'sh', $First, $Second)) { $Start.ArgumentList.Add($Argument) }
    $Shell = [System.Diagnostics.Process]::Start($Start)
    $Shell.WaitForExit()
    if ($Shell.ExitCode -notin 0, 1) { throw "the steps for /bin/sh ended with code $($Shell.ExitCode)" }
    return $Shell.ExitCode -eq 0
}

function Test-Outside([string]$Container, [string]$Directory) {
    # Whether $Directory is not $Container and does not lie inside it.
    if ([System.IO.Path]::DirectorySeparatorChar -ne '\') {
        return Test-Shell $OutsideSteps $Container $Directory
    }
    if (-not ('Ros2SkillInstaller.FinalPath' -as [type])) { Add-Type -TypeDefinition $FinalPathSource }
    $Outer = [Ros2SkillInstaller.FinalPath]::Of($Container).TrimEnd('\') + '\'
    $Inner = [Ros2SkillInstaller.FinalPath]::Of($Directory).TrimEnd('\') + '\'
    return -not $Inner.StartsWith($Outer, [System.StringComparison]::OrdinalIgnoreCase)
}

function Get-LinkedRepository {
    # The .git of a linked worktree is a file that names the directory with its
    # history, and a .git that is a link leads to that directory. It can lie in
    # the target although this checkout does not. Returns the directory to look
    # for and the one that tells where it lies: a directory that cannot be
    # entered lies where its parent does.
    $Windows = [System.IO.Path]::DirectorySeparatorChar -eq '\'
    $Repository = [System.IO.Path]::Combine($Root, '.git')
    $Link = Get-Item -LiteralPath $Repository -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Attributes -band [System.IO.FileAttributes]::ReparsePoint }
    if ([System.IO.Directory]::Exists($Repository)) {
        if (-not $Link) { return }
    }
    # .NET also calls a link a file when it cannot be followed.
    elseif ([System.IO.File]::Exists($Repository) -and
        (-not $Link -or $Windows -or (Test-Shell '[ -f "$1" ]' $Repository ''))) {
        $Name = [System.IO.File]::ReadAllText($Repository).Split("`n")[0] -replace '^gitdir: ', ''
        $Repository = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($Root, $Name))
        $Link = $null
    }
    if ($Link -and -not $Windows) {
        try { $Repository = [System.IO.Directory]::ResolveLinkTarget($Repository, $true).FullName }
        catch [System.IO.IOException] { return }  # a link to itself
    }
    $Place = $Repository
    while (-not $Windows -and -not (Test-Shell '[ -d "$1/." ]' $Place '')) {
        $Repository = $Place
        $Place = [System.IO.Path]::GetDirectoryName($Place)
    }
    if ([System.IO.Directory]::Exists($Repository)) { return $Repository, $Place }
}

function Assert-SeparateTarget {
    # The target and this checkout must be separate directories: replacing the
    # target deletes it, and a copy never takes .git along.
    # The nearest directory that exists decides for a target that does not.
    $Place = $Target
    while ($Place -and -not [System.IO.Directory]::Exists($Place)) {
        $Place = [System.IO.Path]::GetDirectoryName($Place)
    }
    $Reason = $null
    try {
        if (-not $Place) { $Reason = 'no part of its path exists' }
        elseif (-not (Test-Outside $Root $Place)) { $Reason = "it is this checkout, or lies inside it ($Root)" }
        elseif ($Place -eq $Target) {
            if (-not (Test-Outside $Target $Root)) { $Reason = "it contains this checkout ($Root)" }
            # In this order: a home directory that cannot be entered does not hold the target.
            elseif ([System.IO.Directory]::Exists($HomePath) -and
                -not (Test-Outside $HomePath $Target) -and -not (Test-Outside $Target $HomePath)) {
                $Reason = 'it is the home directory'
            }
        }
    }
    catch {
        $Reason = "it cannot be compared with this checkout: $($_.Exception.Message)"
    }
    if ($Reason) { throw "Refusing unsafe target: ${Target}: $Reason" }
}

function Test-ReplaceableTarget {
    # Returns whether TARGET exists and may be replaced; throws when it must
    # not be. Runs before -DryRun, so a rehearsal cannot pass where the real
    # run would refuse, and again under the installer lock right before the
    # previous installation is moved aside.
    # Get-Item rather than Test-Path: a dangling symbolic link or junction can
    # report as absent while still occupying the path. Reparse points are never
    # replaced, so a link shared by several clients cannot be split silently.
    $TargetItem = Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue
    $Git = Get-Item -LiteralPath ([System.IO.Path]::Combine($Target, '.git')) -Force -ErrorAction SilentlyContinue
    if ($null -ne $TargetItem -and
        ($TargetItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        $Resolved = if ($TargetItem.Target) { $TargetItem.Target | Select-Object -First 1 } else { '<unknown>' }
        $Advice = 'Re-run with -Target <resolved path> to update the linked installation, or remove the link explicitly.'
        # This checkout has no .git when it comes from a ZIP download.
        $Own = $false
        if ([System.IO.Directory]::Exists($Target)) {
            try { $Own = -not (Test-Outside $Root $Target) } catch { $Own = $false }
        }
        if ($null -ne $Git -or $Own) {
            $Advice = 'The link leads to a checkout, not to a copy: update that checkout itself (git pull), ' +
                'or remove the link explicitly to install a copy.'
        }
        throw "Target is a symbolic link or reparse point to ${Resolved}: $Target; refusing to replace it. $Advice"
    }
    Assert-SeparateTarget
    if ($null -eq $TargetItem) { return $false }
    # Another checkout, or a linked worktree, whose .git is a file.
    if ($null -ne $Git) {
        throw "Refusing to replace ${Target}: it holds a .git entry, so it is a Git checkout; " +
            'update that checkout with git pull or choose another target'
    }
    if (-not $Force) {
        throw "Target already exists: $Target (use -Force to replace it)"
    }
    # -Force replaces a previous installation of this skill and nothing else,
    # never a mistyped parent such as ~/.claude/skills or ~/.claude (settings,
    # transcripts, other skills).
    $Leaf = Split-Path -Leaf $Target
    $ClientDirs = @('skills', '.claude', '.codex', '.cursor', '.gemini', '.agents', '.config')
    if ($ClientDirs -contains $Leaf.ToLowerInvariant() -or
        ((Split-Path -Parent $Target) -eq $HomePath -and $Leaf.StartsWith('.'))) {
        throw "Refusing to replace ${Target}: client configuration directory"
    }
    $ExistingSkill = Join-Path $Target 'SKILL.md'
    $ExistingReferences = Join-Path $Target 'references'
    if (-not $TargetItem.PSIsContainer -or
        -not (Test-Path -LiteralPath $ExistingSkill -PathType Leaf) -or
        -not (Test-Path -LiteralPath $ExistingReferences -PathType Container) -or
        -not (Select-String -LiteralPath $ExistingSkill -Pattern '^name: ros2-engineering-skills$' -Quiet)) {
        throw "Refusing to replace ${Target}: not an existing ros2-engineering-skills installation"
    }
    # A manifest that is a link, a directory, unreadable, not schema 1 by exact
    # type, or that names another skill never authorises the replacement.
    $Problem = Get-ManifestProblem (Join-Path $Target 'INSTALL_PROVENANCE.json')
    if ($Problem) {
        throw "Refusing to replace ${Target}: provenance manifest does not describe this skill ($Problem)"
    }
    $Reason = $null
    try {
        $Repository, $Place = Get-LinkedRepository
        if ($Repository -and -not (Test-Outside $Target $Place)) {
            $Reason = "it contains the repository of this checkout ($Repository)"
        }
        # This checkout or its repository can be mounted somewhere below the target,
        # where no parent of it shows that; deleting the previous installation would
        # go through. On Windows such a mount is a reparse point, which Remove-Item
        # does not enter.
        elseif ([System.IO.Path]::DirectorySeparatorChar -ne '\') {
            if (-not (Test-Shell $NotBelowSteps $Root $Target)) { $Reason = "it contains this checkout ($Root)" }
            elseif ($Repository -and -not (Test-Shell $NotBelowSteps $Repository $Target)) {
                $Reason = "it contains the repository of this checkout ($Repository)"
            }
        }
    }
    catch {
        $Reason = "it cannot be compared with this checkout: $($_.Exception.Message)"
    }
    if ($Reason) { throw "Refusing unsafe target: ${Target}: $Reason" }
    return $true
}

function Get-PythonVersion([string]$Path) {
    # The version a Python reports, or $null when it does not run: the
    # Microsoft Store alias stub only prints a hint and exits non-zero. The
    # last line of the form X.Y.Z counts, so a wrapper's notice does not hide it.
    try {
        $Lines = @(& {
            $ErrorActionPreference = 'Continue'
            & $Path -c "import sys; print('%d.%d.%d' % tuple(sys.version_info[:3]))" 2>$null
        })
        if ($LASTEXITCODE -ne 0) { return $null }
    }
    catch {
        return $null
    }
    $Versions = @($Lines | ForEach-Object { "$_".Trim() } | Where-Object { $_ -match '^\d+\.\d+\.\d+$' })
    if ($Versions.Count -eq 0) { return $null }
    return [version]$Versions[-1]
}

function Find-Python {
    # The hooks run python3 (hooks/hooks.json), and so does the runtime check,
    # as in install.sh. Only without a python3 that runs is a `python` of at
    # least $MinimumPython used to check the copy. Returns the interpreter to
    # check with in Path ($null for none) and the warning to give in Note.
    $Found = [pscustomobject]@{ Path = $null; Note = $null }
    $Needed = [version]$MinimumPython
    $Command = Get-Command 'python3' -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $Version = if ($null -ne $Command) { Get-PythonVersion $Command.Source } else { $null }
    if ($null -ne $Version) {
        if ($Version -ge $Needed) {
            $Found.Path = $Command.Source
        }
        else {
            $Found.Note = "python3 ($($Command.Source), $Version) is older than Python $MinimumPython, " +
                'which this skill needs: it is not supported, the hooks skip some or all of their ' +
                'checks with it, and the staged copy is installed without the runtime check of its scripts.'
        }
        return $Found
    }
    $Missing = 'python3 was not found or did not run, and the hooks of this skill run python3'
    $Command = Get-Command 'python' -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $Version = if ($null -ne $Command) { Get-PythonVersion $Command.Source } else { $null }
    if ($null -ne $Version -and $Version -ge $Needed) {
        $Found.Path = $Command.Source
        $Found.Note = "$Missing; the staged copy is checked with $($Command.Source) ($Version)."
    }
    else {
        $Older = if ($null -ne $Version) { " (found: $($Command.Source), $Version)" } else { '' }
        $Found.Note = "$Missing; no Python $MinimumPython or later was found to check the staged copy " +
            "with$Older, so it is installed without the runtime check of its scripts."
    }
    return $Found
}

function Invoke-Bundled([string]$Python, [string[]]$Arguments) {
    # What scripts/install_skill.py of this checkout prints, errors included; the caller reads $LASTEXITCODE.
    $ErrorActionPreference = 'Continue'
    & $Python -B -E (Join-Path $Root 'scripts/install_skill.py') @Arguments 2>&1 | ForEach-Object { "$_" }
}

function Get-LocalFiles([string]$Previous, [string]$NewCopy) {
    # One line about the files of the installation $Previous that neither its
    # own record nor the new copy has. Only the answer $NoLocalFiles of a check
    # that ran allows deleting it.
    if (-not (Test-Path -LiteralPath (Join-Path $Root 'scripts/install_skill.py') -PathType Leaf)) {
        return 'its files could not be compared with what was installed'
    }
    $Python = (Find-Python).Path
    if ($null -eq $Python) {
        return "its files could not be compared with what was installed without Python $MinimumPython or later"
    }
    # Windows PowerShell 5.1 passes on a quoted path that ends in a backslash with the quote.
    $Paths = @($Previous, $NewCopy) | ForEach-Object { $_.TrimEnd([char[]]'/\') }
    try { $Lines = @(Invoke-Bundled $Python (@('--local-files') + $Paths)) }
    catch { $Lines = @($_.Exception.Message) }
    if ($LASTEXITCODE -notin 0, 1 -or $Lines.Count -eq 0) {
        return 'its files could not be compared with what was installed'
    }
    return Format-Bounded $Lines[-1] 1000
}

function Test-HookFree([string]$Path) {
    # The layout that scripts/install_skill.py records; claude_hook.py reads it too.
    try {
        $Raw = Get-Content -LiteralPath (Join-Path $Path 'INSTALL_PROVENANCE.json') -Raw -Encoding UTF8
        return ($Raw | ConvertFrom-Json).layout -ceq 'knowledge-only'
    }
    catch { return $false }
}

function Write-HookWarning {
    Write-Warning ('The previous installation is a hook-free copy from scripts/install_skill.py. This one ' +
        'holds the whole checkout with .claude-plugin/ and hooks/, which a client may register; ' +
        'to stay without hooks, update with scripts/install_skill.py instead.')
}

# Copies what $From holds into $To. Left out in every directory: the repository,
# virtual environments, and the names that scripts/install_skill.py (IGNORES)
# counts as generated. A test run in the checkout can also change them while
# they are read.
function Copy-Bundle([string]$From, [string]$To) {
    $Excluded = @(
        '.git', '.venv', 'venv', '__pycache__', '*.pyc', '.pytest_cache', '.coverage', '.DS_Store',
        '*.swp', '*.swo', '*~', '.mypy_cache', '.hypothesis', 'coverage.xml', 'htmlcov'
    )
    foreach ($Item in Get-ChildItem -LiteralPath $From -Force) {
        if ($Excluded | Where-Object { $Item.Name -like $_ }) { continue }
        if ($Item.PSIsContainer -and -not ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            $Folder = Join-Path $To $Item.Name
            [IO.Directory]::CreateDirectory($Folder) | Out-Null
            Copy-Bundle $Item.FullName $Folder
        }
        else {
            Copy-Item -LiteralPath $Item.FullName -Destination $To -Recurse -Force
        }
    }
}

function Get-PlaceForBackup {
    # Above every skills/ directory on the way to the target, the outermost
    # first: clients search those directories for skills.
    $Places = @()
    $Folder = Split-Path -Parent $Target
    while ($Folder) {
        $Above = Split-Path -Parent $Folder
        if ($Above -and (Split-Path -Leaf $Folder) -eq 'skills') { $Places = @($Above) + $Places }
        $Folder = $Above
    }
    return $Places
}

function New-SiblingName([string]$Prefix) {
    return Join-Path $Parent ($Prefix + [guid]::NewGuid().ToString('N').Substring(0, 12))
}

$Exists = Test-ReplaceableTarget

$Mode = if ($Link) { 'link' } else { 'copy' }
if ($DryRun) {
    Write-Output "mode=$Mode"
    Write-Output "source=$Root"
    Write-Output "target=$Target"
    Write-Output "force=$($Force.IsPresent)"
    if ($Exists) {
        $Answer = Get-LocalFiles $Target $Root
        if ($Answer -ceq $NoLocalFiles) { Write-Output "previous=deleted ($Answer)" }
        elseif ($DiscardLocalChanges) { Write-Output "previous=deleted, local files included ($Answer)" }
        else { Write-Output "previous=kept in a backup ($Answer)" }
        if (Test-HookFree $Target) { Write-HookWarning }
    }
    exit 0
}

# The replacement is a transaction, as in scripts/install_skill.py: build the
# new copy or link in a staging directory next to the target, check it, move
# the previous installation aside, move the new one into place, and only then
# delete the previous one or, when it holds local files, keep it. Directory.Move
# renames within one parent directory and fails rather than copying across
# volumes or onto an existing path.
$Parent = Split-Path -Parent $Target
New-Item -ItemType Directory -Path $Parent -Force | Out-Null
$Lock = Join-Path $Parent ".$SkillName.install-lock"
$LockHeld = $false
$Stage = $null
$New = $null
$BackupRoot = $null
$Backup = $null
$Kept = $null
$Restore = $false
$Deciding = $false
try {
    # The same lock directory install_skill.py and install.sh take. It is
    # claimed by renaming a fresh directory onto its name, which fails when
    # it already exists (New-Item would check first and create second).
    $Claim = New-SiblingName '.skill-lock-'
    New-Item -ItemType Directory -Path $Claim | Out-Null
    try {
        [System.IO.Directory]::Move($Claim, $Lock)
        $LockHeld = $true
    }
    catch {
        Remove-Item -LiteralPath $Claim -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $Lock) {
            throw "Another installation or stale lock exists: $Lock (remove it if no installer is running)"
        }
        throw
    }

    $Stage = New-SiblingName '.skill-install-'
    New-Item -ItemType Directory -Path $Stage | Out-Null
    $New = Join-Path $Stage 'new'
    if ($Link) {
        New-Item -ItemType SymbolicLink -Path $New -Target $Root | Out-Null
    }
    else {
        New-Item -ItemType Directory -Path $New | Out-Null
        Copy-Bundle $Root $New
    }

    $Skill = Join-Path $New 'SKILL.md'
    $References = Join-Path $New 'references'
    if (-not (Test-Path -LiteralPath $Skill -PathType Leaf)) {
        throw 'SKILL.md was not installed'
    }
    if (-not (Test-Path -LiteralPath $References -PathType Container)) {
        throw 'references/ was not installed'
    }
    if (-not (Select-String -LiteralPath $Skill -Pattern '^name: ros2-engineering-skills$' -Quiet)) {
        throw 'Installed SKILL.md has an unexpected name'
    }
    # A copy must be able to run: every bundled script imports, and every
    # bundled command-line tool starts. A link points at this checkout itself.
    if (-not $Link -and (Test-Path -LiteralPath (Join-Path $New 'scripts') -PathType Container)) {
        $Found = Find-Python
        $Python = $Found.Path
        if ($Found.Note) { Write-Warning $Found.Note }
        if ($null -ne $Python) {
            $Output = Invoke-Bundled $Python @('--check-runtime', $New)
            if ($LASTEXITCODE -ne 0) {
                throw 'Staged skill failed runtime check: ' + (Format-Bounded ($Output -join "`n") 4000)
            }
            $Output = Invoke-Bundled $Python @('--record-copy', $New)
            if ($LASTEXITCODE -ne 0) {
                Write-Warning ('The installed files could not be recorded; the next update keeps this copy in a ' +
                    'backup: ' + (Format-Bounded ($Output -join "`n") 1000))
            }
        }
    }

    $Exists = Test-ReplaceableTarget
    if ($Exists) {
        $BackupRoot = New-SiblingName '.skill-backup-'
        New-Item -ItemType Directory -Path $BackupRoot | Out-Null
        $Backup = Join-Path $BackupRoot 'previous'
        # Set before the move so an interruption right after it still restores.
        $Restore = $true
        try {
            [System.IO.Directory]::Move($Target, $Backup)
        }
        catch {
            $Restore = $false
            $Reason = $_.Exception.Message
            # Not recursive: the backup root must be empty after a failed move.
            Remove-Item -LiteralPath $BackupRoot -Force -ErrorAction SilentlyContinue
            $BackupRoot = $null
            throw "Could not move the previous installation aside; $Target was left unchanged: $Reason"
        }
    }
    $Moved = $false
    $Reason = 'the target appeared during installation'
    if ($null -eq (Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue)) {
        try {
            [System.IO.Directory]::Move($New, $Target)
            $Moved = $true
        }
        catch {
            $Reason = $_.Exception.Message
        }
    }
    if (-not $Moved) {
        if ($Restore) {
            $Restore = $false
            $Restored = $false
            if ($null -eq (Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue)) {
                try {
                    [System.IO.Directory]::Move($Backup, $Target)
                    $Restored = $true
                }
                catch {
                    $Reason = "$Reason; rollback: $($_.Exception.Message)"
                }
            }
            if ($Restored) {
                Remove-Item -LiteralPath $BackupRoot -Force -ErrorAction SilentlyContinue
                throw "Could not move the new installation into place; the previous installation was restored at ${Target}: $Reason"
            }
            throw "Installation and rollback failed; the previous installation is preserved at ${Backup}: $Reason"
        }
        throw "Could not move the new installation into place at ${Target}: $Reason"
    }
    # Set first, so that an interruption always finds one of the two.
    $Deciding = $null -ne $BackupRoot
    $Restore = $false
    if ($Deciding) {
        # Compared where it lies now, so a file that was saved while the new copy
        # was being built counts too.
        if (Test-HookFree $Backup) { Write-HookWarning }
        $Answer = if ($DiscardLocalChanges) { $NoLocalFiles } else { Get-LocalFiles $Backup $Target }
        if ($Answer -ceq $NoLocalFiles) {
            $Deciding = $false
            try {
                Remove-Item -LiteralPath $BackupRoot -Recurse -Force
            }
            catch {
                Write-Warning "Installed, but the previous installation could not be removed: $BackupRoot"
            }
        }
        else {
            foreach ($Place in Get-PlaceForBackup) {
                # Only a rename will do, since a copy to another volume can fail
                # halfway; the backup then stays where it is.
                $Outside = Join-Path $Place ('.ros2-engineering-skills-backup-' +
                    [guid]::NewGuid().ToString('N').Substring(0, 12))
                try {
                    New-Item -ItemType Directory -Path $Outside | Out-Null
                    $Kept = Join-Path $Outside 'previous'
                    [System.IO.Directory]::Move($Backup, $Kept)
                }
                catch {
                    Remove-Item -LiteralPath $Outside -Force -ErrorAction SilentlyContinue
                    continue
                }
                Remove-Item -LiteralPath $BackupRoot -Force -ErrorAction SilentlyContinue
                $BackupRoot = $Outside
                $Backup = $Kept
                break
            }
            $Deciding = $false
            Write-Warning ("The previous installation is kept at ${Backup}: $Answer. " +
                "Copy what you need from it, then delete $BackupRoot.")
            if ((Split-Path -Parent $BackupRoot) -eq $Parent -and @(Get-PlaceForBackup).Count) {
                Write-Warning "It could not be moved out of $Parent, which clients search for skills."
            }
        }
    }
}
finally {
    if ($Restore) {
        # Interrupted while the previous installation was being moved aside
        # or before the new one was confirmed in place.
        if ($null -eq (Get-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $BackupRoot -Force -ErrorAction SilentlyContinue
        }
        elseif ($null -ne (Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue)) {
            Write-Warning "Interrupted after the new installation was moved into place; the previous installation is kept at $Backup"
        }
        else {
            try {
                [System.IO.Directory]::Move($Backup, $Target)
                Remove-Item -LiteralPath $BackupRoot -Force -ErrorAction SilentlyContinue
                Write-Warning "Interrupted; the previous installation was restored at $Target"
            }
            catch {
                Write-Warning "Interrupted; the previous installation is preserved at $Backup"
            }
        }
    }
    elseif ($Deciding) {
        foreach ($Place in @($Kept, $Backup)) {
            if ($Place -and $null -ne (Get-Item -LiteralPath $Place -Force -ErrorAction SilentlyContinue)) {
                Write-Warning "Interrupted after the new installation was moved into place; the previous installation is kept at $Place"
            }
        }
    }
    if ($null -ne $Stage -and (Test-Path -LiteralPath $Stage)) {
        # Remove a staged link itself first, so deleting the staging
        # directory can never reach into the linked checkout.
        $StagedItem = Get-Item -LiteralPath $New -Force -ErrorAction SilentlyContinue
        if ($null -ne $StagedItem -and
            ($StagedItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            try { $StagedItem.Delete() } catch { Write-Warning "Could not remove the staged link $New" }
        }
        if ($null -eq (Get-Item -LiteralPath $New -Force -ErrorAction SilentlyContinue) -or
            -not ($StagedItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $Stage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if ($LockHeld) {
        Remove-Item -LiteralPath $Lock -Force -ErrorAction SilentlyContinue
    }
}

Write-Output "installed ros2-engineering-skills at $Target ($Mode)"
if ($Link -or ((Split-Path -Leaf $Parent) -eq 'skills' -and
        (Split-Path -Leaf (Split-Path -Parent $Parent)) -eq '.claude')) {
    $Holder = if ($Link) { 'linked checkout' } else { 'copy' }
    Write-Output @"
note: the $Holder contains .claude-plugin/plugin.json and hooks/hooks.json,
so a client that scans $Target for plugins may register its SessionStart, PreToolUse and Stop
hooks. Whether that happens depends on the client and its version; this installer
does not configure hooks. Restart running sessions after changing the installation, and
use scripts/install_skill.py for a hook-free knowledge-only copy.
"@
}
# A Python that did not run leaves its exit code behind, which the caller would
# take for the result of this script (GitHub Actions ends a step with it).
exit 0
