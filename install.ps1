[CmdletBinding()]
param(
    [string]$Target = (Join-Path $HOME '.agents/skills/ros2-engineering-skills'),
    [switch]$Link,
    [switch]$Force,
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
$Root = [System.IO.Path]::GetFullPath($PSScriptRoot)
if ($Target.StartsWith('~')) {
    $Target = Join-Path $HOME $Target.Substring(1).TrimStart('/', '\')
}
$Target = [System.IO.Path]::GetFullPath($Target)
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

function Test-ReplaceableTarget {
    # Returns whether TARGET exists and may be replaced; throws when it must
    # not be. Runs before -DryRun, so a rehearsal cannot pass where the real
    # run would refuse, and again under the installer lock right before the
    # previous installation is moved aside.
    # Get-Item rather than Test-Path: a dangling symbolic link or junction can
    # report as absent while still occupying the path. Reparse points are never
    # replaced, so a link shared by several clients cannot be split silently.
    $TargetItem = Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue
    if ($null -ne $TargetItem -and
        ($TargetItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        $Resolved = if ($TargetItem.Target) { $TargetItem.Target | Select-Object -First 1 } else { '<unknown>' }
        throw "Target is a symbolic link or reparse point to ${Resolved}: $Target; refusing to replace it. " +
            "Re-run with -Target <resolved path> to update the linked installation, or remove the link explicitly."
    }
    if ($null -eq $TargetItem) { return $false }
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
    exit 0
}

# The replacement is a transaction, as in scripts/install_skill.py: build the
# new copy or link in a staging directory next to the target, check it, move
# the previous installation aside, move the new one into place, and only then
# delete the previous one. Directory.Move renames within one parent directory
# and fails rather than copying across volumes or onto an existing path.
$Parent = Split-Path -Parent $Target
New-Item -ItemType Directory -Path $Parent -Force | Out-Null
$Lock = Join-Path $Parent ".$SkillName.install-lock"
$LockHeld = $false
$Stage = $null
$New = $null
$BackupRoot = $null
$Backup = $null
$Restore = $false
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
        $Excluded = @(
            '.git', '.venv', 'venv', '__pycache__',
            '.pytest_cache', '.mypy_cache', '.coverage'
        )
        Get-ChildItem -LiteralPath $Root -Force |
            Where-Object { $Excluded -notcontains $_.Name } |
            Copy-Item -Destination $New -Recurse -Force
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
            $Checker = Join-Path $Root 'scripts/install_skill.py'
            $Output = & {
                $ErrorActionPreference = 'Continue'
                & $Python -B -E $Checker --check-runtime $New 2>&1 | ForEach-Object { "$_" }
            }
            if ($LASTEXITCODE -ne 0) {
                throw 'Staged skill failed runtime check: ' + (Format-Bounded ($Output -join "`n") 4000)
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
    $Restore = $false
    if ($null -ne $BackupRoot) {
        try {
            Remove-Item -LiteralPath $BackupRoot -Recurse -Force
        }
        catch {
            Write-Warning "Installed, but the previous installation could not be removed: $BackupRoot"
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
if ($Link) {
    Write-Output @"
note: the linked checkout contains .claude-plugin/plugin.json and hooks/hooks.json,
so a client that scans $Target for plugins may register its SessionStart, PreToolUse and Stop
hooks. Whether that happens depends on the client and its version; this installer
does not configure hooks. Restart running sessions after changing the link, and
use scripts/install_skill.py for a hook-free knowledge-only copy.
"@
}
# A Python that did not run leaves its exit code behind, which the caller would
# take for the result of this script (GitHub Actions ends a step with it).
exit 0
