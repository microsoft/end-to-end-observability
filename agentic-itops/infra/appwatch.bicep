// Story 94 (W2): app watch host. A separate Flex Consumption Function app that reads the Zava
// workspace with fixed pack queries, records snapshots/candidates in its own storage, and never
// changes the pinned worker/tools/publisher. All schedule flags default off.
// Deploy: az deployment group create -g agentic-itops-us93-rg -f infra/appwatch.bicep -p @infra/appwatch.parameters.json
// Then (Zava RG scope): az deployment group create -g rg-zava-learning-vigil-scus -f infra/appwatch-access.bicep ...
targetScope = 'resourceGroup'

param location string = resourceGroup().location
param name string = 'agentic-itops-us93'
param tags object = { story: '94', component: 'appwatch' }
@description('Entra application (audience) of the service Function apps.')
param serviceApplicationClientId string
@description('Object IDs allowed to call the host (status reads), e.g. the review/control identity.')
param callerObjectIds array
param appWatchEnabled bool = false
param packId string = 'zava-learning-v1'
param packSha256 string
param monthlyUsd int = 100
@description('Reactive: the 9 registered Foundry agents investigate queued candidates (read-only, capped).')
param reactiveEnabled bool = false
param dailyMax int = 100
param dedupeMinutes int = 60
@description('Principal (id-control) that renders app-watch results in the Control Center; read-only.')
param controlPrincipalId string = ''

var token = uniqueString(subscription().id, resourceGroup().id, name)
var appName = 'func-appwatch-${token}'
var storageName = 'sthost3${token}'
var insightsName = 'appi-${name}-${token}'
var projectName = '${name}-project'

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'ai-${name}-${token}'
}
resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = {
  parent: foundry
  name: projectName
}

resource network 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: 'vnet-itops-${token}'
}
resource flexSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'flex-integration'
}
resource endpointSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' existing = {
  parent: network
  name: 'private-endpoints'
}
resource blobZone 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: 'privatelink.blob.core.windows.net'
}
resource tableZone 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: 'privatelink.table.core.windows.net'
}
resource insights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: insightsName
}

module identity 'br/public:avm/res/managed-identity/user-assigned-identity:0.4.1' = {
  name: 'identity-appwatch'
  params: {
    name: 'id-appwatch-${token}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module hostStorage 'br/public:avm/res/storage/storage-account:0.33.0' = {
  name: 'host-storage-appwatch'
  params: {
    name: storageName
    location: location
    tags: tags
    enableTelemetry: false
    skuName: 'Standard_LRS'
    kind: 'StorageV2'
    accessTier: 'Hot'
    publicNetworkAccess: 'Disabled'
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    networkAcls: { defaultAction: 'Deny', bypass: 'None', ipRules: [], virtualNetworkRules: [] }
    blobServices: {
      containers: [
        { name: 'deploymentpackage', publicAccess: 'None' }
        { name: 'appwatch', publicAccess: 'None' }
      ]
    }
    tableServices: {}
    fileServices: {}
    queueServices: {}
    roleAssignments: concat([
      {
        principalId: identity.outputs.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b' // Storage Blob Data Owner
      }
      {
        principalId: identity.outputs.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3' // Storage Table Data Contributor
      }
    ], empty(controlPrincipalId) ? [] : [
      {
        principalId: controlPrincipalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1' // Storage Blob Data Reader
      }
    ])
  }
}

var endpoints = [
  { group: 'blob', zone: blobZone.id }
  { group: 'table', zone: tableZone.id }
]
module storageEndpoints './modules/service-private-endpoint.bicep' = [for endpoint in endpoints: {
  name: 'pe-appwatch-${endpoint.group}'
  params: {
    name: 'pe-appwatch-${endpoint.group}-${token}'
    location: location
    tags: tags
    subnetId: endpointSubnet.id
    targetId: hostStorage.outputs.resourceId
    groupId: endpoint.group
    dnsZoneId: endpoint.zone
  }
}]

resource telemetryRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(insights.id, 'id-appwatch-${token}', 'metrics-publisher')
  scope: insights
  properties: {
    principalId: identity.outputs.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')
  }
}

// Same invoke-only grants as the worker: call registered agent versions, nothing else.
resource foundryUserRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryProject.id, 'id-appwatch-${token}', 'foundry-user')
  scope: foundryProject
  properties: {
    principalId: identity.outputs.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '53ca6127-db72-4b80-b1b0-d745d6d5456d')
  }
}
resource openAiUserRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundry.id, 'id-appwatch-${token}', 'openai-user')
  scope: foundry
  properties: {
    principalId: identity.outputs.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd')
  }
}

module app './modules/service-function.bicep' = {
  name: 'appwatch-function'
  params: {
    name: appName
    location: location
    tags: tags
    serviceName: 'appwatch'
    identityId: identity.outputs.resourceId
    identityClientId: identity.outputs.clientId
    storageName: hostStorage.outputs.name
    subnetId: flexSubnet.id
    insightsName: insightsName
    applicationClientId: serviceApplicationClientId
    callerObjectIds: callerObjectIds
    enabled: true
    // Public ingress so the operator can publish without the bootstrap relay; EasyAuth still
    // requires an allowed caller for every request. Storage stays private.
    publicNetworkAccess: 'Enabled'
    settings: {
      ITOPS_APPWATCH_ENABLED: string(appWatchEnabled)
      ITOPS_APPWATCH_REACTIVE_ENABLED: string(reactiveEnabled)
      ITOPS_APPWATCH_DAILY_MAX: string(dailyMax)
      ITOPS_APPWATCH_DEDUPE_MINUTES: string(dedupeMinutes)
      ITOPS_PROJECT_ENDPOINT: 'https://${foundry.name}.services.ai.azure.com/api/projects/${projectName}'
      ITOPS_APPWATCH_PACK: packId
      ITOPS_APPWATCH_PACK_SHA256: packSha256
      ITOPS_APPWATCH_MONTHLY_USD: string(monthlyUsd)
      ITOPS_APPWATCH_BLOB_ENDPOINT: 'https://${storageName}.blob.${environment().suffixes.storage}'
      ITOPS_APPWATCH_CONTAINER: 'appwatch'
      'AzureWebJobs.appwatch_tick.Disabled': string(!appWatchEnabled)
      'AzureWebJobs.appwatch_investigate.Disabled': string(!(appWatchEnabled && reactiveEnabled))
    }
  }
  dependsOn: [storageEndpoints, foundryUserRole, openAiUserRole]
}

output appName string = appName
output hostname string = app.outputs.defaultHostname
output identityPrincipalId string = identity.outputs.principalId
output identityClientId string = identity.outputs.clientId
