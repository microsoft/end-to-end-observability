// Control Center (Story 93 prototype): human-readable dashboard, agent conversations,
// tickets kanban, monitor, and budget-capped "Ask the orchestrator" Q&A.
// Separate Linux web app on the existing web plan + VNet integration. Uses the review
// identity for SQL + worker reads, and a dedicated identity (Cognitive Services OpenAI
// User on the Foundry account) for Q&A model calls.
// Deploy: az deployment group create -g <rg> -f infra/control.bicep -p @<params>.json
param location string = resourceGroup().location
param name string
param appServicePlanId string
param integrationSubnetId string
param identityResourceId string
param identityClientId string
param qaIdentityResourceId string
param qaIdentityClientId string
param qaEndpoint string
param qaDeployment string = 'gpt-5-6-luna'
@description('Monthly USD cap for Q&A model calls (separate from the worker budget).')
param qaMonthlyUsd int = 100
param qaDailyQuestions int = 40
param sqlServer string
param sqlDatabase string
param tenantId string
param signInClientId string
param reviewOrigin string
param workerOrigin string
param workerTokenScope string
param simulatorOrigin string = ''
@description('Story 94: app-watch results blob endpoint (read with Storage Blob Data Reader from appwatch.bicep).')
param appwatchBlobEndpoint string = ''
param appInsightsConnectionString string = ''
@secure()
param reviewScopesJson string
@secure()
param reactiveReviewScopesJson string = ''
@secure()
param controlSecretKey string
@secure()
param signInClientSecret string

var origin = 'https://${name}.azurewebsites.net'

resource site 'Microsoft.Web/sites@2023-12-01' = {
  name: name
  location: location
  kind: 'app,linux'
  tags: {
    workload: 'agentic-itops'
    operationalUse: 'prohibited'
    'azd-service-name': 'control'
  }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityResourceId}': {}
      '${qaIdentityResourceId}': {}
    }
  }
  properties: {
    serverFarmId: appServicePlanId
    httpsOnly: true
    virtualNetworkSubnetId: integrationSubnetId
    keyVaultReferenceIdentity: identityResourceId
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.13'
      appCommandLine: 'gunicorn --bind=0.0.0.0:8000 --workers=1 --threads=4 --timeout=120 "agentic_itops.control.app:create_control_app()"'
      vnetRouteAllEnabled: true
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      healthCheckPath: '/health'
      appSettings: [
        { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' }
        { name: 'AZURE_CLIENT_ID', value: identityClientId }
        { name: 'ITOPS_SQL_SERVER', value: sqlServer }
        { name: 'ITOPS_SQL_DATABASE', value: sqlDatabase }
        { name: 'ENTRA_TENANT_ID', value: tenantId }
        { name: 'ENTRA_AUDIENCE', value: signInClientId }
        { name: 'ITOPS_PUBLIC_ORIGIN', value: origin }
        { name: 'ITOPS_REVIEW_ORIGIN', value: reviewOrigin }
        { name: 'ITOPS_WORKER_ORIGIN', value: workerOrigin }
        { name: 'ITOPS_WORKER_TOKEN_SCOPE', value: workerTokenScope }
        { name: 'ITOPS_SIMULATOR_ORIGIN', value: simulatorOrigin }
        { name: 'ITOPS_APPWATCH_BLOB_ENDPOINT', value: appwatchBlobEndpoint }
        { name: 'ITOPS_APPWATCH_CONTAINER', value: empty(appwatchBlobEndpoint) ? '' : 'appwatch' }
        { name: 'ITOPS_REVIEW_SCOPES_JSON', value: reviewScopesJson }
        { name: 'ITOPS_REACTIVE_REVIEW_SCOPES_JSON', value: reactiveReviewScopesJson }
        { name: 'ITOPS_CONTROL_SECRET_KEY', value: controlSecretKey }
        { name: 'ITOPS_CONTROL_DATA_DIR', value: '/home/data/control' }
        { name: 'ITOPS_QA_ENDPOINT', value: qaEndpoint }
        { name: 'ITOPS_QA_DEPLOYMENT', value: qaDeployment }
        { name: 'ITOPS_QA_CLIENT_ID', value: qaIdentityClientId }
        { name: 'ITOPS_QA_MONTHLY_USD', value: string(qaMonthlyUsd) }
        { name: 'ITOPS_QA_DAILY_QUESTIONS', value: string(qaDailyQuestions) }
        { name: 'MICROSOFT_PROVIDER_AUTHENTICATION_SECRET', value: signInClientSecret }
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsightsConnectionString }
        { name: 'WEBSITES_CONTAINER_START_TIME_LIMIT', value: '600' }
      ]
    }
  }
}

resource auth 'Microsoft.Web/sites/config@2023-12-01' = {
  parent: site
  name: 'authsettingsV2'
  properties: {
    platform: { enabled: true, runtimeVersion: '~1' }
    globalValidation: {
      requireAuthentication: true
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
      excludedPaths: [ '/health' ]
    }
    httpSettings: { requireHttps: true }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: signInClientId
          clientSecretSettingName: 'MICROSOFT_PROVIDER_AUTHENTICATION_SECRET'
          openIdIssuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
        }
        // offline_access lets /.auth/refresh renew the 1-hour ID token inside the 8-hour cookie.
        login: { loginParameters: [ 'scope=openid profile email offline_access' ] }
        validation: { allowedAudiences: [ signInClientId ] }
      }
    }
    login: {
      tokenStore: { enabled: true, tokenRefreshExtensionHours: 72 }
      cookieExpiration: { convention: 'FixedTime', timeToExpiration: '08:00:00' }
    }
  }
}

output origin string = origin
