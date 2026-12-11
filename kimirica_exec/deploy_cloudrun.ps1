<#
Deploy the dashboard to Cloud Run (Mumbai), private behind Google sign-in (IAP).

  .\deploy_cloudrun.ps1        # build this folder in Cloud Build and put it live (3-5 minutes)

Who can open it is managed separately: .\viewers.ps1
Deploys the folder as it is on disk, uncommitted edits included.
No key file: the service runs as exec-dashboard@ (BigQuery Job User + Data Viewer).
Viewers sign in with their Kimirica Google account, so the in-app password is off (APP_PASSWORD unset).
One instance only: Streamlit keeps sessions and caches in memory, so Refresh must reach the one copy everyone sees.
#>
$ErrorActionPreference = "Continue"   # gcloud writes progress to stderr; failures are caught via $LASTEXITCODE
$Project = "aerobic-copilot-494105-b6"
$ProjectNumber = "240038038503"
$Region  = "asia-south1"
$Service = "exec-dashboard"
$Account = "exec-dashboard@$Project.iam.gserviceaccount.com"

Push-Location $PSScriptRoot
try {
    gcloud run deploy $Service --project $Project --region $Region --source . --quiet `
        --service-account $Account `
        --set-env-vars "GCP_PROJECT=$Project,BQ_DATASET=Datachannel" `
        --memory 2Gi --cpu 1 --cpu-boost `
        --min-instances 1 --max-instances 1 `
        --session-affinity --timeout 3600 `
        --no-allow-unauthenticated --iap
    if ($LASTEXITCODE) { throw "Deploy failed." }

    # IAP calls the service on the viewer's behalf, so it needs permission to invoke it.
    gcloud run services add-iam-policy-binding $Service --project $Project --region $Region `
        --member "serviceAccount:service-$ProjectNumber@gcp-sa-iap.iam.gserviceaccount.com" `
        --role roles/run.invoker --quiet | Out-Null
    if ($LASTEXITCODE) { throw "Granting IAP the invoker role failed." }

    gcloud run services describe $Service --project $Project --region $Region --format "value(status.url)"
}
finally {
    Pop-Location
}
