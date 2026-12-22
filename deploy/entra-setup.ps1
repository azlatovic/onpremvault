<#
.SYNOPSIS
    OnPremVault - creates the Entra ID app registration for backup (read-only).

.DESCRIPTION
    - registers a single-tenant application
    - uploads the public certificate (cert.pem) - no client secrets
    - adds ONLY the requested Microsoft Graph application permissions
    - grants admin consent (app role assignments)
    - prints Tenant ID and Client ID

    The signed-in user must be Global Administrator or Privileged Role Administrator
    (required to consent to Microsoft Graph application permissions).

.EXAMPLE
    .\entra-setup.ps1 -CertPath "$env:USERPROFILE\Desktop\cert.pem"

.EXAMPLE
    .\entra-setup.ps1 -CertPath .\cert.pem -UseDeviceCode

.EXAMPLE
    .\entra-setup.ps1 -CertPath .\cert.pem -DisplayName "OnPremVault Backup" `
        -Permissions Mail.Read,Calendars.Read,Contacts.Read,Sites.Read.All
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$CertPath,

    [string]$DisplayName = "OnPremVault Backup (test)",

    # Minimal read-only set. Add/remove according to enabled features.
    [string[]]$Permissions = @("Mail.Read", "Calendars.Read", "Contacts.Read", "User.Read.All", "Sites.Read.All"),

    # Sign in with a device code (works in any terminal; avoids the Windows WAM sign-in window)
    [switch]$UseDeviceCode
)

$ErrorActionPreference = "Stop"
$GraphAppId = "00000003-0000-0000-c000-000000000000"   # Microsoft Graph

# --- module -------------------------------------------------------------------
if (-not (Get-Module -ListAvailable -Name Microsoft.Graph.Applications)) {
    Write-Host "Installing Microsoft.Graph.Applications module (current user)..."
    Install-Module Microsoft.Graph.Applications -Scope CurrentUser -Force
}
Import-Module Microsoft.Graph.Applications

# --- certificate --------------------------------------------------------------
$CertPath = (Resolve-Path $CertPath).Path
$cert = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($CertPath)
Write-Host "Certificate: $($cert.Subject), valid until $($cert.NotAfter.ToString('yyyy-MM-dd'))"

# --- sign in ------------------------------------------------------------------
$scopes = @("Application.ReadWrite.All", "AppRoleAssignment.ReadWrite.All")
if ($UseDeviceCode) {
    Write-Host "Device code sign-in: open the URL shown below in any browser and enter the code."
    Connect-MgGraph -Scopes $scopes -UseDeviceCode -NoWelcome
} else {
    Connect-MgGraph -Scopes $scopes -NoWelcome
}
$ctx = Get-MgContext
Write-Host "Signed in as $($ctx.Account), tenant $($ctx.TenantId)"

# --- do not create duplicates -------------------------------------------------
$existing = Get-MgApplication -Filter "displayName eq '$DisplayName'"
if ($existing) {
    throw "An application named '$DisplayName' already exists (Client ID $($existing[0].AppId)). Delete it or choose another -DisplayName."
}

# --- resolve permission names to app role IDs ---------------------------------
$graphSp = Get-MgServicePrincipal -Filter "appId eq '$GraphAppId'"
$roles = foreach ($p in $Permissions) {
    $r = $graphSp.AppRoles | Where-Object { $_.Value -eq $p -and $_.AllowedMemberTypes -contains "Application" }
    if (-not $r) { throw "Unknown Microsoft Graph application permission: $p" }
    $r
}

# --- create application -------------------------------------------------------
$app = New-MgApplication -DisplayName $DisplayName `
    -SignInAudience "AzureADMyOrg" `
    -KeyCredentials @(@{
        Type        = "AsymmetricX509Cert"
        Usage       = "Verify"
        Key         = $cert.RawData
        DisplayName = $cert.Subject
    }) `
    -RequiredResourceAccess @(@{
        ResourceAppId  = $GraphAppId
        ResourceAccess = @($roles | ForEach-Object { @{ Id = $_.Id; Type = "Role" } })
    })

$sp = New-MgServicePrincipal -AppId $app.AppId

# --- admin consent ------------------------------------------------------------
foreach ($r in $roles) {
    New-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $sp.Id `
        -PrincipalId $sp.Id -ResourceId $graphSp.Id -AppRoleId $r.Id | Out-Null
    Write-Host "  granted: $($r.Value)"
}

Write-Host ""
Write-Host "Done."
Write-Host "  Tenant ID : $($ctx.TenantId)"
Write-Host "  Client ID : $($app.AppId)"
Write-Host "  Permissions: $($Permissions -join ', ')"

Disconnect-MgGraph | Out-Null
