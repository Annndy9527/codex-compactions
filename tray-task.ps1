# Register one visible, user-scoped desktop task. No elevated token or logon watcher.
[CmdletBinding()]
param(
    [ValidateSet('Install','Status','Start','Remove')][string]$Action = 'Status',
    [string]$Pythonw
)
$ErrorActionPreference = 'Stop'
$name = 'Codex Compactions Tray'
$tag = 'codex-compactions/tray-v1'
if (-not $Pythonw) {
    $Pythonw = Get-Command -Name 'pythonw.exe' -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty Source
}
if (-not $Pythonw -or (Split-Path -Path $Pythonw -Leaf) -ne 'pythonw.exe' -or
    -not (Test-Path -LiteralPath $Pythonw -PathType Leaf)) {
    throw 'Specify a 64-bit Python installation with -Pythonw <path to pythonw.exe>.'
}
$python = (Get-Item -LiteralPath $Pythonw).FullName
$file = Join-Path $PSScriptRoot 'tray.pyw'
$arguments = '-I -B -X utf8 "' + $file + '"'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder = $service.GetFolder('\')
$task = $folder.GetTasks(1) | Where-Object { $_.Name -eq $name }
if ($task) {
    $old = $task.Definition
    # COM may resolve the owner to a short account name. The exported XML keeps the SID.
    $ownerSid = ([xml]$task.Xml).Task.Principals.Principal.UserId
    if ($old.RegistrationInfo.Source -ne $tag -or $old.Actions.Count -ne 1 -or
        $old.Actions.Item(1).Path -ne $python -or $old.Actions.Item(1).Arguments -ne $arguments -or
        $ownerSid -ne $identity.User.Value) {
        throw "Another task uses this name. Left untouched: $name"
    }
}
if ($Action -eq 'Remove') {
    if ($task) {
        $folder.DeleteTask($name, 0)
        'Removed ' + $name
    }
    if ((Test-Path -LiteralPath $file) -and (Test-Path -LiteralPath $python)) {
        $stopped = Start-Process -FilePath $python -ArgumentList ($arguments + ' --stop') -WindowStyle Hidden -Wait -PassThru
        if ($stopped.ExitCode -ne 0) { throw 'Use Exit in the tray menu to stop this instance.' }
    }
    return
}
if ($Action -in @('Start','Install')) {
    foreach ($target in @($python,$file,(Join-Path $PSScriptRoot 'compactions.py'),(Join-Path $PSScriptRoot 'tray_native.py'))) {
        if (!(Test-Path -LiteralPath $target -PathType Leaf)) { throw "Missing: $target" }
    }
}
if ($Action -eq 'Install') {
    $definition = $service.NewTask(0)
    $definition.RegistrationInfo.Source = $tag
    $definition.RegistrationInfo.Description = 'Show the local session compaction counter while the Codex desktop app is running.'
    $definition.RegistrationInfo.Author = $identity.Name
    $definition.Principal.UserId = $identity.User.Value
    $definition.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    $definition.Principal.RunLevel = 0
    $settings = $definition.Settings
    $settings.ExecutionTimeLimit = 'PT0S'
    $settings.DisallowStartIfOnBatteries = $false
    $settings.StopIfGoingOnBatteries = $false
    $settings.MultipleInstances = 2  # Ignore new triggers while attached
    $settings.AllowDemandStart = $true
    $trigger = $definition.Triggers.Create(0)
    $trigger.Id = 'CodexDesktopActivated'
    $trigger.Subscription = @'
<QueryList><Query Id="0" Path="Microsoft-Windows-AppModel-Runtime/Admin">
<Select Path="Microsoft-Windows-AppModel-Runtime/Admin">*[System[EventID=201] and EventData[Data[@Name='ApplicationName']='OpenAI.Codex_2p2nqsd0c76g0!App']]</Select>
</Query></QueryList>
'@
    $trigger.Delay = 'PT2S'
    $trigger.ExecutionTimeLimit = 'PT0S'
    $exec = $definition.Actions.Create(0)
    $exec.Path = $python
    $exec.Arguments = $arguments
    $exec.WorkingDirectory = $PSScriptRoot
    $flags = if ($task) { 4 } else { 2 }  # only update a recognized task
    $task = $folder.RegisterTaskDefinition($name, $definition, $flags, $identity.User.Value, $null, 3, $null)
}
if (!$task) {
    if ($Action -eq 'Start') { throw 'Run Install first.' }
    'Not installed'
    return
}
if ($Action -in @('Start','Install') -and $task.State -ne 4) {
    [void]$task.Run($null)
}
[pscustomobject]@{
    Task = $task.Path
    Enabled = $task.Enabled
    State = @('Unknown','Disabled','Queued','Ready','Running')[$task.State]
    LastRun = $task.LastRunTime
    LastResult = $task.LastTaskResult
}
