# Runs the setup script against a simulated Microsoft Graph. No network and no module is needed.
#   pwsh -File entra-setup.tests.ps1 [-Script FILE [-Filled]]
param(
    [string]$Script = "$PSScriptRoot/../../src/onpremvault/entra/entra-setup.ps1",
    [switch]$Filled   # tenant, certificate and permissions are in the script already
)
$ErrorActionPreference = "Stop"

$Tenant = "11111111-1111-1111-1111-111111111111"
$GraphApp = "00000003-0000-0000-c000-000000000000"
$AppId = "22222222-2222-2222-2222-222222222222"
$Needed = "Mail.Read", "Sites.Read.All"

# --- the simulation: the script calls these instead of the real commands
function global:Get-Module { "there" }
function global:Import-Module { }
function global:Start-Sleep { }
function global:Connect-MgGraph {
    param($TenantId, $Scopes, $ContextScope, [switch]$NoWelcome, [switch]$UseDeviceCode)
    if ($ContextScope -ne "Process") { throw "the sign-in would be saved" }
    $S.connected = $true
}
function global:Disconnect-MgGraph { $S.connected = $false }
function global:Get-MgContext { [pscustomobject]@{ TenantId = $S.signedInto; Account = "admin@example.com" } }

function global:Invoke-MgGraphRequest {
    param($Method, $Uri, $Body, $ContentType, $OutputType)
    if ($OutputType -ne "Json") { throw "only JSON" }
    $path = $Uri -replace '^https://graph.microsoft.com/v1.0/', ''
    if ($Method -ne "GET") { $S.writes += "$Method $($path -replace '[?].*', '')" }
    $in = $null
    if ($Body) { $in = ConvertFrom-Json $Body }
    $answer = $null
    if ($path -like "servicePrincipals[?]*$GraphApp*") {
        $answer = @{ value = @(@{ id = "graph"; appRoles = @(
                    @{ id = "r-mail"; value = "Mail.Read"; allowedMemberTypes = @("Application") },
                    @{ id = "r-sites"; value = "Sites.Read.All"; allowedMemberTypes = @("Application") },
                    @{ id = "d-mail"; value = "Mail.Read"; allowedMemberTypes = @("User") },
                    @{ id = "r-write"; value = "Mail.ReadWrite"; allowedMemberTypes = @("Application") }) }) }
    } elseif ($path -like "servicePrincipals[?]*") {
        $answer = @{ value = @($S.principals) }
    } elseif ($Method -eq "POST" -and $path -eq "servicePrincipals") {
        if ($S.slow -gt 0) { $S.slow--; throw "the app is not known yet" }
        $S.principals = @(@{ id = "sp"; appId = $in.appId })
        $answer = $S.principals[0]
    } elseif ($path -like "servicePrincipals/sp/appRoleAssignments*") {
        if ($Method -eq "POST") { $S.granted += @{ resourceId = $in.resourceId; appRoleId = $in.appRoleId; resourceDisplayName = "x" }; $answer = @{} }
        else { $answer = @{ value = @($S.granted) } }
    } elseif ($path -like "applications[?]*displayName*") {
        $answer = @{ value = @($S.apps | Where-Object { $path -like "*'$($_.displayName)'*" }) }
    } elseif ($path -like "applications[?]*appId*") {
        $answer = @{ value = @($S.apps | Where-Object { $path -like "*'$($_.appId)'*" }) }
    } elseif ($Method -eq "POST" -and $path -eq "applications") {
        $S.sent = $Body
        $S.apps = @(@{ id = "app"; appId = $AppId; displayName = $in.displayName })
        $answer = $S.apps[0]
    } elseif ($Method -eq "PATCH" -and $path -eq "applications/app") {
        $S.sent = $Body
        if ($in.PSObject.Properties["keyCredentials"]) {
            if ($in.keyCredentials -isnot [array]) { throw "the certificates are not a list" }
            $keys = @($in.keyCredentials | ForEach-Object {
                    if (-not $_.PSObject.Properties["keyId"]) { $_ | Add-Member keyId "new" }
                    $_ })
            if ($S.loses) { $keys = @($keys | Select-Object -Last 1) }
            $S.apps[0].keyCredentials = $keys
        }
        if ($in.PSObject.Properties["requiredResourceAccess"]) { $S.apps[0].requiredResourceAccess = $in.requiredResourceAccess }
    } elseif ($path -like "applications/app[?]*keyCredentials*") {
        $answer = $S.apps[0]
    } else { throw "unexpected call: $Method $path" }
    if ($null -ne $answer) { ConvertTo-Json -InputObject $answer -Depth 10 }
}

function Reset {
    $global:S = @{ signedInto = $Tenant; connected = $false; writes = @(); apps = @(); principals = @()
        granted = @(); sent = ""; slow = 0; loses = $false }
}
function Add-App([int]$Certificates) {
    $keys = @(for ($i = 1; $i -le $Certificates; $i++) {
            @{ keyId = "old$i"; type = "AsymmetricX509Cert"; usage = "Verify"; key = "b2xk$i=="; displayName = "CN=old$i"
                customKeyIdentifier = "ID$i"; startDateTime = "2025-01-02T03:04:05Z"; endDateTime = "2031-01-02T03:04:05Z" } })
    $S.apps = @(@{ id = "app"; appId = $AppId; displayName = "Anything"; keyCredentials = $keys
            requiredResourceAccess = @(@{ resourceAppId = "other"; resourceAccess = @(@{ id = "o1"; type = "Scope" }) },
                @{ resourceAppId = $GraphApp; resourceAccess = @(@{ id = "r-mail"; type = "Role" }) }) })
    $S.principals = @(@{ id = "sp"; appId = $AppId })
    $S.granted = @(@{ resourceId = "graph"; appRoleId = "r-mail"; resourceDisplayName = "Graph" },
        @{ resourceId = "graph"; appRoleId = "r-write"; resourceDisplayName = "Graph" })
}
function Run([hashtable]$More = @{}) {
    $S.writes = @()
    $all = $More
    if (-not $Filled) {
        $all = @{ TenantId = $Tenant; Certificate = $CertText; Permissions = $Needed }
        foreach ($key in $More.Keys) { $all[$key] = $More[$key] }
    }
    try { $S.output = (& $Script @all *>&1 | Out-String -Width 500); $S.error = "" }
    catch { $S.error = "$_" }
    if ($S.connected) { throw "still signed in" }
}
$global:Failed = 0
function Check([string]$What, [bool]$Good) {
    if ($Good) { Write-Output "ok      $What" } else {
        $global:Failed++
        Write-Output "FAILED  $What"; Write-Output "        error: $($S.error)"; Write-Output "        output: $($S.output)"; Write-Output "        writes: $($S.writes -join '; ')"
    }
}

# A certificate that is valid for the tests, made by the framework itself
$rsa = [Security.Cryptography.RSA]::Create()
$request = New-Object Security.Cryptography.X509Certificates.CertificateRequest -ArgumentList @("CN=Test", $rsa, [Security.Cryptography.HashAlgorithmName]::SHA256, [Security.Cryptography.RSASignaturePadding]::Pkcs1)
$made = $request.CreateSelfSigned([DateTimeOffset]::Now.AddDays(-1), [DateTimeOffset]::Now.AddYears(2))
$CertText = [Convert]::ToBase64String($made.RawData)
if ($Filled) {
    if ([IO.File]::ReadAllText((Resolve-Path $Script).Path) -notmatch '\[string\]\$Certificate = "([^"]+)"') { throw "no certificate" }
    $CertText = $Matches[1]
    $made = New-Object Security.Cryptography.X509Certificates.X509Certificate2 -ArgumentList (, [Convert]::FromBase64String($CertText))
}

# --- the tests
Reset; $S.slow = 2; Run
$sent = ConvertFrom-Json $S.sent
Check "a new app" ($S.error -eq "" -and $S.output -match $AppId)
Check "with exactly one certificate, as a list" ($S.sent -match '"keyCredentials":\s*\[' -and @($sent.keyCredentials).Count -eq 1 -and $sent.keyCredentials[0].key -eq $CertText)
Check "only for this tenant" ($sent.signInAudience -eq "AzureADMyOrg")
Check "with exactly the permissions" ((@($sent.requiredResourceAccess[0].resourceAccess | ForEach-Object { $_.id }) -join ",") -eq "r-mail,r-sites" -and (@($S.granted | ForEach-Object { $_.appRoleId }) -join ",") -eq "r-mail,r-sites")

$S.apps[0].displayName = "OnPremVault Backup"; Run
Check "the same name again changes nothing" ($S.error -match "-ClientId $AppId" -and $S.writes.Count -eq 0)

foreach ($count in 0, 1, 2) {
    Reset; Add-App $count; Run @{ ClientId = $AppId }
    $keys = @($S.apps[0].keyCredentials)
    Check "$count certificates are kept" ($S.error -eq "" -and $keys.Count -eq $count + 1 -and $keys[-1].key -eq $CertText)
}
$text = ConvertTo-Json -InputObject @($keys[0]) -Depth 5
Check "unchanged, with their dates" ($keys[0].keyId -eq "old1" -and $keys[0].key -eq "b2xk1==" -and $keys[0].customKeyIdentifier -eq "ID1" -and $text -match "2031-01-02T03:04:05" -and $text -notmatch "/Date")
$access = @($S.apps[0].requiredResourceAccess)
Check "other permissions stay in the list" ($access.Count -eq 2 -and $access[0].resourceAccess[0].id -eq "o1" -and (@($access[1].resourceAccess | ForEach-Object { $_.id }) -join ",") -eq "r-mail,r-sites")
Check "an extra permission is reported and left" ($S.output -match "Mail.ReadWrite" -and @($S.granted | Where-Object { $_.appRoleId -eq "r-write" }).Count -eq 1)
Check "nothing is approved twice" ($S.granted.Count -eq 3)

$S.apps[0].keyCredentials[2].PSObject.Properties.Remove("key")
$S.apps[0].keyCredentials[2] | Add-Member customKeyIdentifier ([Convert]::ToBase64String($made.GetCertHash()))
Run @{ ClientId = $AppId }
Check "a repeated run changes nothing" ($S.error -eq "" -and $S.writes.Count -eq 0)

# The permission for a feature that was chosen later: only this one is added and approved.
Reset; Add-App 2; Run @{ ClientId = $AppId }
$S.apps[0].requiredResourceAccess[1].resourceAccess = @(@{ id = "r-mail"; type = "Role" })
$S.granted = @($S.granted | Where-Object { $_.appRoleId -ne "r-sites" })
$more = @{ ClientId = $AppId }
if (-not $Filled) { $more.Permissions = "Mail.Read", "Sites.Read.All", "Sites.Read.All" }
Run $more
$ids = @($S.apps[0].requiredResourceAccess | ForEach-Object { $_.resourceAccess } | ForEach-Object { $_.id }) -join ","
Check "a missing permission is added once and approved" ($S.error -eq "" -and $ids -eq "o1,r-mail,r-sites" -and (@($S.granted | ForEach-Object { $_.appRoleId }) -join ",") -eq "r-mail,r-write,r-sites")
Check "with nothing else changed" (($S.writes -join ";") -eq "PATCH applications/app;POST servicePrincipals/sp/appRoleAssignments" -and @($S.apps[0].keyCredentials).Count -eq 3)

Reset; Add-App 2; $S.loses = $true; Run @{ ClientId = $AppId }
Check "lost certificates are noticed" ($S.error -match "STOP.*old1, old2")

Reset; Add-App 1; $S.signedInto = "33333333-3333-3333-3333-333333333333"; Run @{ ClientId = $AppId }
Check "another tenant is refused" ($S.error -match "another tenant" -and $S.writes.Count -eq 0)

Reset; Run @{ ClientId = $AppId }
Check "an unknown client ID is refused" ($S.error -match "no app" -and $S.writes.Count -eq 0)

foreach ($wrong in @{ Permissions = @("Mail.ReadWrite") }, @{ TenantId = "x" }, @{ ClientId = "x" }, @{ DisplayName = "a' or 'b" }) {
    Reset
    $all = @{ TenantId = $Tenant; Certificate = $CertText; Permissions = $Needed }
    foreach ($name in $wrong.Keys) { $all[$name] = $wrong[$name] }
    $refused = $false
    try { & $Script @all *>&1 | Out-Null } catch { $refused = $true }
    Check "refused: $($wrong.Keys)" ($refused -and $S.writes.Count -eq 0)
}

if ($Failed) { Write-Output "$Failed failed"; exit 1 }
Write-Output "all passed"
exit 0
