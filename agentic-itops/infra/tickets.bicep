// Ticket portal (Story 93 prototype): separate Linux web app on the existing
// web plan + VNet integration, reusing the review identity and Entra sign-in app.
// Deploy: az deployment group create -g <rg> -f infra/tickets.bicep -p @<params>.json
param location string = resourceGroup().location
param name string
param appServicePlanId string
param integrationSubnetId string
param identityResourceId string
param identityClientId string
param sqlServer string
param sqlDatabase string
param tenantId string
param signInClientId string
param reviewOrigin string
param appInsightsConnectionString string = ''
@secure()
param reviewScopesJson string
@secure()
param reactiveReviewScopesJson string = ''
@secure()
param ticketsSecretKey string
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
    'azd-service-name': 'tickets'
  }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityResourceId}': {}
    }
  }
  properties: {
    serverFarmId: appServicePlanId
    httpsOnly: true
    virtualNetworkSubnetId: integrationSubnetId
    keyVaultReferenceIdentity: identityResourceId
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.13'
      appCommandLine: 'gunicorn --bind=0.0.0.0:8000 --workers=1 --threads=4 --timeout=120 "agentic_itops.tickets.app:create_ticket_app()"'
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
        { name: 'ITOPS_REVIEW_SCOPES_JSON', value: reviewScopesJson }
        { name: 'ITOPS_REACTIVE_REVIEW_SCOPES_JSON', value: reactiveReviewScopesJson }
        { name: 'ITOPS_TICKETS_SECRET_KEY', value: ticketsSecretKey }
        { name: 'ITOPS_TICKETS_DB', value: '/home/data/tickets/tickets.db' }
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
