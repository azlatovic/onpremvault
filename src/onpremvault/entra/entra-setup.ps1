<#
.SYNOPSIS
    OnPremVault - prepares one Microsoft 365 tenant for the backup (read-only).

.DESCRIPTION
    Without -ClientId it creates a new app registration. With -ClientId it adds the certificate to
    this app; an app is never found by its name. Certificates that the app has already are kept.

    - uploads only the public certificate; there are no client secrets
    - adds and approves ONLY the read-only Microsoft Graph permissions that the backup needs
    - reports other permissions of the app, but does not change them
    - shows the Client ID, which you enter on the status page of OnPremVault

    A script from the status page or the installer already contains tenant, certificate and
    permissions. Neither of them is secret.

    Sign in as Global Administrator or Privileged Role Administrator of the tenant. The sign-in
    is valid only for this script and is not saved.

.EXAMPLE
    .\opv-entra-setup.ps1

.EXAMPLE
    .\opv-entra-setup.ps1 -ClientId 00000000-0000-0000-0000-000000000000

.EXAMPLE
    .\entra-setup.ps1 -TenantId 00000000-0000-0000-0000-000000000000 -CertPath .\cert.pem
#>
[CmdletBinding()]
param(
    [string]$TenantId = "",

    # An app that exists already. Without it, a new one is created.
    [string]$ClientId = "",

    # The public certificate: a file, or its content as Base64
    [string]$CertPath = "",
    [string]$Certificate = "",

    # Name of a new app
    [string]$DisplayName = "OnPremVault Backup",

    # Read-only, and only what the enabled features need
    [string[]]$Permissions = @("Mail.Read", "Calendars.Read", "Contacts.Read", "User.Read.All", "Sites.Read.All"),

    # Sign in with a code in any browser, if the sign-in window does not work
    [switch]$UseDeviceCode
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0
$GraphAppId = "00000003-0000-0000-c000-000000000000"   # Microsoft Graph
$Guid = '^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
$PauseSeconds = 3

# --- check everything before the sign-in --------------------------------------
if ($TenantId -notmatch $Guid) { throw "-TenantId is missing or not an ID." }
if ($ClientId -and $ClientId -notmatch $Guid) { throw "-ClientId is not an ID." }
$Permissions = @($Permissions | Select-Object -Unique)
foreach ($name in $Permissions) {
    if ($name -notmatch '^[A-Za-z]+\.Read(\.All)?$') { throw "$name is not a read-only permission." }
}
if ($DisplayName -match "['\\]") { throw "-DisplayName must not contain ' or \." }
if ($Certificate) {
    $bytes = [Convert]::FromBase64String($Certificate)
} elseif ($CertPath) {
    $text = [IO.File]::ReadAllText((Resolve-Path $CertPath).Path)
    if ($text -match "PRIVATE KEY") { throw "$CertPath contains a private key. Use the file with only the certificate." }
    if ($text -notmatch '(?s)-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----') { throw "$CertPath is not a certificate in PEM format." }
    $bytes = [Convert]::FromBase64String(($Matches[1] -replace '\s', ''))
} else {
    throw "The certificate is missing: use -CertPath."
}
$cert = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 -ArgumentList (, [byte[]]$bytes)
$certKey = [Convert]::ToBase64String($cert.RawData)
Write-Host "Certificate: thumbprint $($cert.Thumbprint), valid until $($cert.NotAfter.ToString('yyyy-MM-dd'))"
if ($cert.NotAfter -lt (Get-Date)) { throw "This certificate has expired." }

# --- module -------------------------------------------------------------------
if (-not (Get-Module -ListAvailable -Name Microsoft.Graph.Authentication)) {
    Write-Host "Installing the module Microsoft.Graph.Authentication for this user..."
    Install-Module Microsoft.Graph.Authentication -Scope CurrentUser -Force
}
Import-Module Microsoft.Graph.Authentication

# --- helpers ------------------------------------------------------------------
# JSON goes in and out as text: Windows PowerShell 5.1 and PowerShell 7 treat dates in objects
# differently, and a list with one entry must stay a list.
function Invoke-Graph([string]$Method, [string]$Path, $Body = $null) {
    $request = @{ Method = $Method; Uri = "https://graph.microsoft.com/v1.0/$Path"; OutputType = "Json" }
    if ($null -ne $Body) {
        $request.Body = ConvertTo-Json -InputObject $Body -Depth 10
        $request.ContentType = "application/json"
    }
    $answer = Invoke-MgGraphRequest @request
    if ($answer) { ConvertFrom-Json -InputObject ([string]$answer) }
}

# What was just created is not known everywhere at once.
function Wait-For([scriptblock]$Action) {
    for ($try = 1; ; $try++) {
        try { return & $Action } catch {
            if ($try -ge 10) { throw }
            Start-Sleep -Seconds $PauseSeconds
        }
    }
}

function Get-Value($Object, [string]$Name) {
    if ($null -ne $Object -and $Object.PSObject.Properties[$Name]) { return $Object.$Name }
}

function Format-Date($Value) {
    if ($Value -is [DateTime]) { return $Value.ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ") }
    return $Value
}

function Get-App([string]$Id) {
    # The keys of the certificates are returned only for a single app and if they are asked for.
    Invoke-Graph GET "applications/$($Id)?`$select=id,appId,displayName,keyCredentials,requiredResourceAccess"
}

function Get-Principal([string]$AppId) {
    $found = Invoke-Graph GET "servicePrincipals?`$filter=appId eq '$AppId'"
    foreach ($each in $found.value) { return $each }
}

# --- sign in ------------------------------------------------------------------
$connected = $false
try {
    Write-Host "Sign in as an administrator of the tenant $TenantId."
    $sign = @{
        TenantId     = $TenantId
        Scopes       = @("Application.ReadWrite.All", "AppRoleAssignment.ReadWrite.All")
        ContextScope = "Process"
        NoWelcome    = $true
    }
    if ($UseDeviceCode) { $sign.UseDeviceCode = $true }
    Connect-MgGraph @sign
    $connected = $true
    $context = Get-MgContext
    if (-not $context -or $context.TenantId -ne $TenantId) {
        throw "You are signed in to another tenant. This script is only for $TenantId. Nothing was changed."
    }
    Write-Host "Signed in as $($context.Account)"

    # --- permission names to IDs ----------------------------------------------
    $graph = Get-Principal $GraphAppId
    if (-not $graph) { throw "This tenant does not know Microsoft Graph." }
    $roles = @(foreach ($name in $Permissions) {
        $role = @($graph.appRoles | Where-Object { $_.value -eq $name -and $_.allowedMemberTypes -contains "Application" })
        if ($role.Count -ne 1) { throw "Unknown Microsoft Graph permission: $name" }
        $role[0]
    })
    $newKey = @{
        type        = "AsymmetricX509Cert"
        usage       = "Verify"
        key         = $certKey
        displayName = $cert.Subject
    }

    if (-not $ClientId) {
        # --- a new app --------------------------------------------------------
        $same = Invoke-Graph GET "applications?`$filter=displayName eq '$DisplayName'&`$select=appId"
        $ids = @($same.value | ForEach-Object { $_.appId })
        if ($ids.Count -gt 0) {
            throw ("There is an app with the name '$DisplayName' already. Nothing was changed. If it is the right one, " +
                "run this again with: -ClientId $($ids -join ' or '). For another new app, use -DisplayName.")
        }
        $app = Invoke-Graph POST "applications" @{
            displayName            = $DisplayName
            signInAudience         = "AzureADMyOrg"
            keyCredentials         = @($newKey)
            requiredResourceAccess = @(@{
                resourceAppId  = $GraphAppId
                resourceAccess = @($roles | ForEach-Object { @{ id = $_.id; type = "Role" } })
            })
        }
        $ClientId = $app.appId
        Write-Host "Created the app '$DisplayName', Client ID $ClientId"
    } else {
        # --- an app that exists -----------------------------------------------
        $found = Invoke-Graph GET "applications?`$filter=appId eq '$ClientId'&`$select=id"
        $ids = @($found.value | ForEach-Object { $_.id })
        if ($ids.Count -ne 1) { throw "There is no app with the Client ID $ClientId in this tenant. Nothing was changed." }
        $app = Get-App $ids[0]
        Write-Host "App '$($app.displayName)'"

        $old = @(Get-Value $app "keyCredentials" | Where-Object { $_ })
        $hash = [Convert]::ToBase64String($cert.GetCertHash())
        $there = @($old | Where-Object { (Get-Value $_ "key") -eq $certKey -or (Get-Value $_ "customKeyIdentifier") -in $hash, $cert.Thumbprint })
        if ($there.Count -gt 0) {
            Write-Host "The app has this certificate already."
        } else {
            # The list is replaced as a whole, so everything that is there must be sent again.
            $all = @(foreach ($each in $old) {
                $copy = @{}
                foreach ($name in "keyId", "type", "usage", "key", "displayName", "customKeyIdentifier", "startDateTime", "endDateTime") {
                    $value = Get-Value $each $name
                    if ($null -ne $value) { $copy[$name] = Format-Date $value }
                }
                $copy
            })
            $all += $newKey
            Invoke-Graph PATCH "applications/$($app.id)" @{ keyCredentials = $all } | Out-Null
            $wanted = @($old | ForEach-Object { $_.keyId })
            $missing = $wanted
            for ($try = 1; $try -le 10; $try++) {
                $now = @((Get-App $app.id).keyCredentials | Where-Object { $_ } | ForEach-Object { $_.keyId })
                $missing = @($wanted | Where-Object { $now -notcontains $_ })
                if ($missing.Count -eq 0 -and $now.Count -gt $wanted.Count) { break }
                Start-Sleep -Seconds $PauseSeconds
            }
            if ($missing.Count -gt 0) {
                throw "STOP: these certificates of the app are missing now: $($missing -join ', '). Add them again in Entra before you do anything else."
            }
            if ($now.Count -le $wanted.Count) { throw "Entra does not show the new certificate yet. Run this again in a few minutes." }
            Write-Host "Added the certificate; the $($wanted.Count) that were there are kept."
        }

        # What the app asks for: add what is missing, keep the rest.
        $access = @(Get-Value $app "requiredResourceAccess" | Where-Object { $_ })
        $asked = @($access | Where-Object { $_.resourceAppId -eq $GraphAppId } | ForEach-Object { $_.resourceAccess } | ForEach-Object { $_.id })
        $add = @($roles | Where-Object { $asked -notcontains $_.id })
        if ($add.Count -gt 0) {
            $merged = @(foreach ($each in $access) {
                $entries = @($each.resourceAccess | ForEach-Object { @{ id = $_.id; type = $_.type } })
                if ($each.resourceAppId -eq $GraphAppId) {
                    $entries += @($add | ForEach-Object { @{ id = $_.id; type = "Role" } })
                }
                @{ resourceAppId = $each.resourceAppId; resourceAccess = $entries }
            })
            if (@($access | Where-Object { $_.resourceAppId -eq $GraphAppId }).Count -eq 0) {
                $merged += @{ resourceAppId = $GraphAppId; resourceAccess = @($add | ForEach-Object { @{ id = $_.id; type = "Role" } }) }
            }
            Invoke-Graph PATCH "applications/$($app.id)" @{ requiredResourceAccess = $merged } | Out-Null
        }
    }

    # --- approve the permissions ----------------------------------------------
    $principal = Get-Principal $ClientId
    if (-not $principal) {
        $principal = Wait-For { Invoke-Graph POST "servicePrincipals" @{ appId = $ClientId } }
    }
    $granted = @((Wait-For { Invoke-Graph GET "servicePrincipals/$($principal.id)/appRoleAssignments?`$top=999" }).value | Where-Object { $_ })
    foreach ($role in $roles) {
        if (@($granted | Where-Object { $_.resourceId -eq $graph.id -and $_.appRoleId -eq $role.id }).Count -gt 0) {
            Write-Host "  approved already: $($role.value)"
            continue
        }
        Wait-For {
            Invoke-Graph POST "servicePrincipals/$($principal.id)/appRoleAssignments" @{
                principalId = $principal.id; resourceId = $graph.id; appRoleId = $role.id
            }
        } | Out-Null
        Write-Host "  approved: $($role.value)"
    }
    foreach ($each in $granted) {
        if ($each.resourceId -eq $graph.id) {
            if (@($roles | ForEach-Object { $_.id }) -contains $each.appRoleId) { continue }
            $name = @($graph.appRoles | Where-Object { $_.id -eq $each.appRoleId } | ForEach-Object { $_.value }) -join ""
        } else {
            $name = "a permission for $($each.resourceDisplayName)"
        }
        Write-Warning "The app also has $name. OnPremVault does not need it. It was not changed; remove it in Entra if nothing else uses it."
    }

    Write-Host ""
    Write-Host "Done. Enter this on the status page, under Settings > Microsoft 365:"
    Write-Host "  Client ID : $ClientId"
    Write-Host "  (Tenant ID: $TenantId)"
    Write-Host "If signing in does not work at once, wait a few minutes: Microsoft needs some time."
} finally {
    if ($connected) { Disconnect-MgGraph | Out-Null }
}
