[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$')]
    [string] $Context,
    [string] $AppConnectionString,
    [string] $DurableConnectionString
)

$ErrorActionPreference = 'Stop'
$azuriteRoot = Join-Path (Join-Path $PSScriptRoot '.azurite-standalone') $Context

function Get-StoragePorts {
    param([Parameter(Mandatory)][string] $ConnectionString)

    $parts = @{}
    foreach ($part in $ConnectionString.Split(';', [System.StringSplitOptions]::RemoveEmptyEntries)) {
        $pair = $part.Split('=', 2)
        if ($pair.Count -ne 2 -or $parts.ContainsKey($pair[0])) {
            throw 'Invalid standalone Azurite connection string.'
        }
        $parts[$pair[0]] = $pair[1]
    }
    if ($parts.ContainsKey('UseDevelopmentStorage') -or $parts.AccountName -ne 'devstoreaccount1' -or
        -not $parts.AccountKey) {
        throw 'Standalone Azurite requires explicit devstoreaccount1 connection strings with all three loopback endpoints.'
    }
    foreach ($service in 'Blob', 'Queue', 'Table') {
        $endpoint = $null
        if (-not [uri]::TryCreate($parts["${service}Endpoint"], [UriKind]::Absolute, [ref] $endpoint) -or
            $endpoint.Scheme -ne 'http' -or $endpoint.Host -notin @('127.0.0.1', 'localhost') -or
            $endpoint.UserInfo -or $endpoint.Query -or $endpoint.Fragment -or
            $endpoint.AbsolutePath.TrimEnd('/') -ne '/devstoreaccount1') {
            throw "Standalone Azurite requires an explicit HTTP loopback ${service}Endpoint for devstoreaccount1."
        }
        $endpoint.Port
    }
}

function Test-LocalPort {
    param([Parameter(Mandatory)][int] $Port)

    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync('127.0.0.1', $Port)
        return $task.Wait(250) -and $client.Connected
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
    }
}

function Test-CommandLineOption {
    param(
        [string] $CommandLine,
        [string] $Option,
        [string] $Value
    )

    $pattern = '(?:^|\s)' + [regex]::Escape($Option) + '\s+"?' + [regex]::Escape($Value) + '"?(?=\s|$)'
    return [regex]::IsMatch($CommandLine, $pattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
}

function Get-InstanceProcessId {
    param($Instance, [switch] $PortsReady)

    $readyPorts = @($Instance.Ports | Where-Object { $PortsReady -or (Test-LocalPort $_) })
    if ($readyPorts.Count -eq 0) {
        $users = @(Get-CimInstance Win32_Process -Filter "Name = 'node.exe'" -ErrorAction Stop |
            Where-Object { Test-CommandLineOption $_.CommandLine '--location' $Instance.Location })
        if ($users.Count) {
            throw "Azurite directory '$($Instance.Location)' is already in use with different ports or is still starting."
        }
        return 0
    }
    if ($readyPorts.Count -ne 3) {
        throw "Azurite '$($Instance.Name)' has only some expected ports listening. No existing process will be reused."
    }
    $processIds = @($Instance.Ports | ForEach-Object {
        Get-NetTCPConnection -LocalPort $_ -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess
    } | Sort-Object -Unique)
    if ($processIds.Count -ne 1) {
        throw "Azurite '$($Instance.Name)' ports belong to different processes."
    }
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $($processIds[0])" -ErrorAction Stop
    if ($owner.Name -ne 'node.exe' -or $owner.CommandLine -notmatch 'azurite\.js"?(?:\s|$)' -or
        -not (Test-CommandLineOption $owner.CommandLine '--location' $Instance.Location)) {
        throw "Azurite '$($Instance.Name)' ports belong to another process or context. Refusing to reuse them."
    }
    foreach ($index in 0..2) {
        $option = @('--blobPort', '--queuePort', '--tablePort')[$index]
        if (-not (Test-CommandLineOption $owner.CommandLine $option ([string] $Instance.Ports[$index]))) {
            throw "Azurite '$($Instance.Name)' ports do not match its running configuration."
        }
    }
    return $processIds[0]
}

function Start-AzuriteInstance {
    param($Instance)

    if ($Instance.ProcessId) {
        Write-Host "Azurite '$($Instance.Name)' already owns the expected directory and ports (PID $($Instance.ProcessId))."
        return
    }
    $null = New-Item -ItemType Directory -Path $Instance.Location -Force
    $arguments = @(
        "`"$($azuriteCli.FullName)`"",
        '--silent',
        '--location', "`"$($Instance.Location)`"",
        '--blobHost', '127.0.0.1',
        '--blobPort', "$($Instance.Ports[0])",
        '--queueHost', '127.0.0.1',
        '--queuePort', "$($Instance.Ports[1])",
        '--tableHost', '127.0.0.1',
        '--tablePort', "$($Instance.Ports[2])"
    )
    $process = Start-Process `
        -FilePath $nodePath `
        -ArgumentList $arguments `
        -WorkingDirectory $PSScriptRoot `
        -PassThru `
        -WindowStyle Hidden

    try {
        $deadline = [DateTime]::UtcNow.AddMinutes(3)
        do {
            if ($process.HasExited) {
                throw "Azurite '$($Instance.Name)' exited with code $($process.ExitCode)."
            }
            if (@($Instance.Ports | Where-Object { Test-LocalPort $_ }).Count -eq 3) {
                if ((Get-InstanceProcessId $Instance -PortsReady) -ne $process.Id) {
                    throw "Azurite '$($Instance.Name)' ports were claimed by another process during startup."
                }
                $process.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::BelowNormal
                Write-Host "Started Azurite '$($Instance.Name)' (PID $($process.Id)) in '$($Instance.Location)'."
                return $process
            }
            Start-Sleep -Milliseconds 250
        } while ([DateTime]::UtcNow -lt $deadline)
        throw "Azurite '$($Instance.Name)' did not become ready within 3 minutes."
    }
    catch {
        if (-not $process.HasExited) {
            Stop-Process -Id $process.Id -ErrorAction Stop
        }
        throw
    }
}

if (-not $AppConnectionString -or -not $DurableConnectionString) {
    throw 'Both app and Durable storage connection strings are required for profile startup.'
}
$appPorts = @(Get-StoragePorts $AppConnectionString)
$durablePorts = @(Get-StoragePorts $DurableConnectionString)
if (@(($appPorts + $durablePorts) | Sort-Object -Unique).Count -ne 6) {
    throw 'App and Durable Azurite require six distinct ports.'
}
$instances = @(
    [pscustomobject]@{ Name = 'app'; Location = (Join-Path $azuriteRoot 'app'); Ports = $appPorts; ProcessId = 0 },
    [pscustomobject]@{ Name = 'durable'; Location = (Join-Path $azuriteRoot 'durable'); Ports = $durablePorts; ProcessId = 0 }
)
foreach ($instance in $instances) {
    $instance.ProcessId = Get-InstanceProcessId $instance
}
if (@($instances | Where-Object { -not $_.ProcessId }).Count) {
    $nodePath = (Get-Command node -ErrorAction Stop).Source
    $azuriteCli = Get-ChildItem `
        -Path (Join-Path $HOME '.vscode\extensions') `
        -Filter azurite.js -File -Recurse -ErrorAction Stop |
        Where-Object { $_.FullName -match 'azurite\.azurite-[^\\]+\\dist\\src\\azurite\.js$' } |
        Sort-Object FullName -Descending |
        Select-Object -First 1
    if (-not $azuriteCli) {
        throw 'Standalone Azurite was not found. Install the Azurite VS Code extension.'
    }
}
$started = @()
try {
    foreach ($instance in $instances) {
        $process = Start-AzuriteInstance $instance
        if ($null -ne $process) {
            $started += $process
        }
    }
}
catch {
    foreach ($process in $started) {
        if (-not $process.HasExited) {
            Stop-Process -Id $process.Id -ErrorAction Stop
        }
    }
    throw
}
