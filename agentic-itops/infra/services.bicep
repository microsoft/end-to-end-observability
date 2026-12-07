targetScope = 'subscription'

@minLength(3)
@maxLength(20)
param environmentName string
@minLength(1)
param resourceGroupName string
@allowed(['centralus'])
param location string
@allowed(['infrastructure', 'bootstrap', 'preflight', 'release', 'runtime'])
param phase string = 'infrastructure'
@description('Separate approval gate. Bootstrap code additionally requires a hash-bound authorization manifest.')
param bootstrapAuthorized bool = false
@description('Existing Entra application client IDs, not managed identity IDs.')
param reviewApplicationClientId string
param serviceApplicationClientId string
@description('Enable read-only Foundry log tools through the existing authenticated review gateway.')
param logBridgeEnabled bool = false
@description('Client ID of the parent Foundry account managed identity, used by native OpenAPI tools.')
param logBridgeFoundryClientId string = ''
@description('Observation-only watch activation; deploy disabled until schema and source checks pass.')
param watchEnabled bool = false
param watchUiEnabled bool = false
@description('Versioned non-secret watch configuration; source authority comes from the worker runtime.')
param watchConfiguration object = {}
@description('Exact Entra user object IDs allowed to view the watch. No wildcard or inherited run entitlement.')
param watchViewerObjectIds array = []
@description('Independent numerical-analysis gate; never enables Foundry reasoning or alerts.')
param watchAnalysisEnabled bool = false
param watchAnalysisUiEnabled bool = false
param watchAnalysisToolsEnabled bool = false
@description('Bounded analysis configuration; source authority remains the existing watch configuration.')
param watchAnalysisConfiguration object = {}
@description('Independent bounded Foundry assessment gate; leaves collection and numerical analysis unchanged.')
param watchAgentEnabled bool = false
param watchAgentUiEnabled bool = false
param watchAgentConfiguration object = {}
@description('Exact approved worker running-content identity required before autonomous paid calls.')
param watchAgentBuildSha256 string = ''
@description('Optional second analytical watch over the same complete Midstream evidence. Empty configuration leaves it unconfigured.')
param watchCompressorAnalysisConfiguration object = {}
param watchCompressorAnalysisEnabled bool = false
@description('Independent compressor reasoning gate; does not enable the pump agent or recipe evaluation.')
param watchCompressorAgentEnabled bool = false
param watchCompressorAgentConfiguration object = {}
@description('Exact approved worker content identity required for compressor paid calls.')
param watchCompressorAgentBuildSha256 string = ''
@description('Required UTC cutoff for compressor admission; empty or expired cannot enable paid execution.')
param watchCompressorAgentExpiresAt string = ''
@description('Independent historical recipe evaluation gate; does not enable live watch admission.')
param watchRecipeEnabled bool = false
param watchRecipeUiEnabled bool = false
@description('Exact operator-approved recipe execution-plan artifact identity.')
param watchRecipePlanSha256 string = ''
@description('Exact approved worker content identity required for recipe model calls.')
param watchRecipeBuildSha256 string = ''
@description('One explicitly approved embedding monthly scope for worker and publisher. Empty keeps model factories fail-closed; supply before runtime activation.')
param embeddingBudgetScope string = ''
@description('Explicit authorized service caller object IDs, including the isolated bootstrap identity for acceptance if approved.')
param serviceCallerObjectIds array = []
@description('Non-secret application configuration; protected identity, network and authentication settings cannot be overridden.')
param workerSettings object = {}
param toolsSettings object = {}
param publisherSettings object = {}

resource rg 'Microsoft.Resources/resourceGroups@2025-04-01' existing = {
  name: resourceGroupName
}

module services './modules/services.bicep' = {
  name: 'itops-services'
  scope: rg
  params: {
    name: environmentName
    location: location
    tags: {
      'azd-env-name': environmentName
      workload: 'agentic-itops'
      deploymentStage: 'services'
      operationalUse: 'prohibited'
    }
    phase: phase
    bootstrapAuthorized: bootstrapAuthorized
    reviewApplicationClientId: reviewApplicationClientId
    serviceApplicationClientId: serviceApplicationClientId
    logBridgeEnabled: logBridgeEnabled
    logBridgeFoundryClientId: logBridgeFoundryClientId
    watchEnabled: watchEnabled
    watchUiEnabled: watchUiEnabled
    watchConfiguration: watchConfiguration
    watchViewerObjectIds: watchViewerObjectIds
    watchAnalysisEnabled: watchAnalysisEnabled
    watchAnalysisUiEnabled: watchAnalysisUiEnabled
    watchAnalysisToolsEnabled: watchAnalysisToolsEnabled
    watchAnalysisConfiguration: watchAnalysisConfiguration
    watchAgentEnabled: watchAgentEnabled
    watchAgentUiEnabled: watchAgentUiEnabled
    watchAgentConfiguration: watchAgentConfiguration
    watchAgentBuildSha256: watchAgentBuildSha256
    watchCompressorAnalysisConfiguration: watchCompressorAnalysisConfiguration
    watchCompressorAnalysisEnabled: watchCompressorAnalysisEnabled
    watchCompressorAgentEnabled: watchCompressorAgentEnabled
    watchCompressorAgentConfiguration: watchCompressorAgentConfiguration
    watchCompressorAgentBuildSha256: watchCompressorAgentBuildSha256
    watchCompressorAgentExpiresAt: watchCompressorAgentExpiresAt
    watchRecipeEnabled: watchRecipeEnabled
    watchRecipeUiEnabled: watchRecipeUiEnabled
    watchRecipePlanSha256: watchRecipePlanSha256
    watchRecipeBuildSha256: watchRecipeBuildSha256
    embeddingBudgetScope: embeddingBudgetScope
    serviceCallerObjectIds: serviceCallerObjectIds
    workerSettings: workerSettings
    toolsSettings: toolsSettings
    publisherSettings: publisherSettings
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output SERVICE_REVIEW_NAME string = services.outputs.reviewName
output SERVICE_WORKER_NAME string = services.outputs.functionNames[0]
output SERVICE_TOOLS_NAME string = services.outputs.functionNames[1]
output SERVICE_PUBLISHER_NAME string = services.outputs.functionNames[2]
output SERVICE_BOOTSTRAP_NAME string = services.outputs.bootstrapName
output AZURE_KEY_VAULT_NAME string = services.outputs.vaultName
output ITOPS_SERVICE_IDENTITIES array = services.outputs.identities
output ITOPS_REVIEW_URL string = 'https://${services.outputs.hostnames.review}'
output ITOPS_SERVICE_HOSTNAMES object = services.outputs.hostnames
output ITOPS_PRIVATE_HOSTNAMES array = services.outputs.privateHostnames
