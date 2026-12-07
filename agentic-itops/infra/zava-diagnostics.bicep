// Story 94 pre-req (W0): route Zava platform logs/metrics to the app's own workspace so the
// app watch (and the existing SRE Agent) can see gateway, Key Vault, PostgreSQL and NSG signals.
// Read-only for the app; deploys only diagnostic settings. ACA environments already send
// console/system logs to this workspace (appLogsConfiguration = log-analytics) and are left alone.
// Deploy: az deployment group create -g rg-zava-learning-vigil-scus -f infra/zava-diagnostics.bicep
targetScope = 'resourceGroup'

param suffix string = 'mr764lwk5rm5y'
param workspaceName string = 'log-zava-${suffix}'
param settingName string = 'diag-to-log-zava'

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: workspaceName
}
resource gateway 'Microsoft.Network/applicationGateways@2024-05-01' existing = {
  name: 'agw-zava-${suffix}'
}
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: 'kv-zava-${suffix}'
}
resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: 'psql-zava-wus3-${suffix}'
}
var nsgNames = [
  'nsg-appgw-${suffix}'
  'nsg-nsglane-${suffix}'
  'nsg-aca-${suffix}'
  'nsg-vm-${suffix}'
]
resource nsgs 'Microsoft.Network/networkSecurityGroups@2024-05-01' existing = [for name in nsgNames: {
  name: name
}]

var allLogs = [{ categoryGroup: 'allLogs', enabled: true }]
var allMetrics = [{ category: 'AllMetrics', enabled: true }]

resource gatewayDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: settingName
  scope: gateway
  properties: { workspaceId: workspace.id, logs: allLogs, metrics: allMetrics }
}
resource vaultDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: settingName
  scope: vault
  properties: { workspaceId: workspace.id, logs: allLogs, metrics: allMetrics }
}
resource postgresDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: settingName
  scope: postgres
  properties: { workspaceId: workspace.id, logs: allLogs, metrics: allMetrics }
}
resource nsgDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = [for (name, i) in nsgNames: {
  name: settingName
  scope: nsgs[i]
  properties: {
    workspaceId: workspace.id
    logs: [
      { category: 'NetworkSecurityGroupEvent', enabled: true }
      { category: 'NetworkSecurityGroupRuleCounter', enabled: true }
    ]
  }
}]

output workspaceId string = workspace.id
