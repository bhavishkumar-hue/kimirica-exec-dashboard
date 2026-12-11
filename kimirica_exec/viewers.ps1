<#
Who can open the Cloud Run dashboard. No redeploy needed; changes apply within a minute or two.

  .\viewers.ps1                                          # list who has access
  .\viewers.ps1 -Add ceo@kimirica.shop,cgo@kimirica.shop # let people in
  .\viewers.ps1 -Add group:leadership@kimirica.shop      # a whole Google Group (then manage it in Groups)
  .\viewers.ps1 -Remove someone@kimirica.shop            # take access away

Only Kimirica Google accounts can sign in (IAP with Google's own sign-in client stays inside the organisation).
#>
param([string[]]$Add = @(), [string[]]$Remove = @())

$ErrorActionPreference = "Continue"   # gcloud writes progress to stderr; failures are caught via $LASTEXITCODE
$Project = "aerobic-copilot-494105-b6"
$Region  = "asia-south1"
$Service = "exec-dashboard"
$Role    = "roles/iap.httpsResourceAccessor"   # shown in the console as "IAP-secured Web App User"
$Target  = @("--project", $Project, "--resource-type", "cloud-run", "--service", $Service, "--region", $Region)

function ConvertTo-Member([string]$who) { if ($who.Contains(":")) { $who } else { "user:$who" } }

foreach ($who in $Add) {
    gcloud iap web add-iam-policy-binding @Target --member (ConvertTo-Member $who) --role $Role --quiet | Out-Null
    if ($LASTEXITCODE) { throw "Adding $who failed." }
    "Added:   $who"
}
foreach ($who in $Remove) {
    gcloud iap web remove-iam-policy-binding @Target --member (ConvertTo-Member $who) --role $Role --quiet | Out-Null
    if ($LASTEXITCODE) { throw "Removing $who failed." }
    "Removed: $who"
}

"Has access:"
gcloud iap web get-iam-policy @Target --flatten "bindings[].members" `
    --filter "bindings.role=$Role" --format "value(bindings.members)"
