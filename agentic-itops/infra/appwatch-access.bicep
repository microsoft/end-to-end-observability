// Story 94 (W2): read-only access for the app watch and the Foundry agents' tools to the Zava app.
// Deployed at the Zava resource-group scope. No write roles are granted.
// Deploy: az deployment group create -g rg-zava-learning-vigil-scus -f infra/appwatch-access.bicep \
//   -p appWatchPrincipalId=<id-appwatch principalId> foundryPrincipalId=<Foundry account MI principalId>
targetScope = 'resourceGroup'

param workspaceName string = 'log-zava-mr764lwk5rm5y'
param appWatchPrincipalId string
param foundryPrincipalId string

var logAnalyticsReader = '73c42c96-874c-492b-b04d-ab87d138a893'
var reader = 'acdd72a7-3385-48ef-bd42-f606fba81ae7'
var monitoringReader = '43d0d8ad-25c7-4714-9337-8ba259a9fe05'

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}

var workspaceGrants = [
  { principal: appWatchPrincipalId, role: logAnalyticsReader }
  { principal: foundryPrincipalId, role: logAnalyticsReader }
]
resource workspaceRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in workspaceGrants: {
  name: guid(workspace.id, grant.principal, grant.role)
  scope: workspace
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]

var groupGrants = [
  { principal: appWatchPrincipalId, role: reader }
  { principal: appWatchPrincipalId, role: monitoringReader }
  { principal: foundryPrincipalId, role: reader }
]
resource groupRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in groupGrants: {
  name: guid(resourceGroup().id, grant.principal, grant.role)
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]
