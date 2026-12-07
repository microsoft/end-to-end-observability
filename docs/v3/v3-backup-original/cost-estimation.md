# Cost and sizing model

## Planning scenarios

**About $784/month for a lean pilot and $1,178/month for a busier pre-production ring**, under the assumptions below. These are illustrative USD estimates, not quotes, a spending authorization, or production sizing. Each column models one ring operated continuously for 730 hours/30 days, one Azure SRE Agent, one real Foundry Standard project and region, and existing shared landing-zone services. They are alternative footprints, not a simultaneous total. The model includes an allocation for Domains V2/ITOps compute, SQL and model activity; where shared existing resources are reused, charge only their incremental capacity or agreed allocation. It does not include rebuilding a second dedicated synthetic Foundry foundation.

| Service and baseline | Pilot: 20 investigations, 10 GB logs | Pre-production: 100 investigations, 40 GB logs | Basis |
| --- | ---: | ---: | --- |
| Azure SRE Agent, one | $315.40 | $409.00 | $0.10/AAU x 4 AAUs x 730 h = $292 always-on, plus 11.7 AAUs/case from Microsoft's illustrative GPT 5.3 Codex incident example. Actual cost depends on all token types and chosen SRE model. No free waiver assumed. |
| Azure Container Apps Standard Consumption, one internal replica | $15.65 | $19.59 | 0.5 vCPU/1 GiB, 100/200 active hours, remaining idle, 0.1M/0.5M requests. Central US retail, before free grants. Assumes an internal environment, not paid ACA environment private-endpoint or dedicated-profile charges. |
| Azure App Service Linux Basic B2 plan equivalents, two | $51.10 | $51.10 | $0.035/hour each for producer and review planning allocation. Validate Always On, plan capacity and network/SKU support before choosing it. |
| Azure Functions Flex Consumption FC1 | $10.00 | $25.00 | Planning allowance, not a meter quote. Scale from measured execution count, duration and memory, plus any always-ready capacity. |
| Azure Monitor / Log Analytics Analytics Logs | $27.60 | $110.40 | $2.76/GB at the paid ingestion meter. Includes the stated total for app/platform, synthetic and runtime logs. Application Insights workspace data is not counted twice. Retention beyond included limits and export/search/restore are additional. |
| Azure SQL Database single Standard S2 | $72.60 | $72.60 | $2.42/day x 30 for the ITOps state allocation. Measure DTU utilization and checkpoint lag. |
| Azure Container Registry Premium | $50.00 | $50.00 | $1.6666/day x 30, one registry, no extra replication, build or storage costs beyond base. Verify reuse of an existing registry. |
| Azure AI Search Basic | $73.73 | $73.73 | One Basic unit x $0.101/hour. Validate supported SKU for the selected setup and size additional replicas/partitions or a separate knowledge service before production. |
| Azure Cosmos DB for NoSQL, Azure Storage LRS and Key Vault Standard | $35.00 | $90.00 | Allowances: $20/$60 for eligible Cosmos serverless and $15/$30 for Blob/Key Vault plus transactions. Recalculate if the chosen Foundry setup, capacity or residency requires provisioned throughput or redundancy. |
| Private Link endpoints | $87.60 | $116.80 | 12/16 illustrative endpoints at $0.01/hour. Replace the count with Foundry, data stores, app/services, registry, vault and AMPLS groups actually deployed. Private Link data and regional rates are separate. |
| Microsoft Foundry model consumption | $30.00 | $120.00 | Planning model envelope for Monitor/Watch calls, embeddings and evaluation, not a list price or reuse of historical approvals. Price exact model input/output, cached tokens and embeddings in the approved deployment geography, and measure per-workflow spend. SRE native models are metered above, not here. |
| Private DNS/network traffic allocation | $15.00 | $40.00 | Allowance for incremental DNS/transfer and private-link processing on existing shared platform; validate proposed routing. No new firewall or gateway assumed. |
| **Estimated total per month** | **$783.68** | **$1,178.22** | Rounded rows; does not include optional platform expansions. |
| **Annualized at steady use** | **$9,404** | **$14,139** | 12 x monthly scenario, rounded. |

Add separate estimates for an optional dedicated APIM tier, new hub firewall/DNS infrastructure, enterprise security or governance licenses, extra private endpoints/Foundry accounts, higher-resilience SQL or Search, cross-region DR and backup, longer retention, taxes and agreement adjustments. The production proposal requires a fresh quote against actual scope and platform allocations. Do not equate any pre-existing lab cap with an Azure invoice.

## Pay-as-you-go versus commitments

Start pay-as-you-go on metered services. The pilot has too little utilization data to choose Foundry provisioned throughput, eligible database commitments, workspace commitment tiers, or higher fixed capacity; compare against at least one full billing cycle at representative volume. Use a reservation only when the eligible SKU/region, utilization, terms and break-even are confirmed. Cost Management budgets notify; they are not a general hard stop. Use the SRE Agent's active-flow allocation, ITOps workflow admission/ledger caps (including embeddings), route-level rate limits where available, and explicit runtime pause controls. Stopping an SRE Agent leaves its always-on bill in place; deleting it is a separate approved operation. Stopping the Domains V2 replay also leaves provisioned service costs.

## Value measurement and optimization

At 100 eligible cases/month, an illustrative 20 minutes saved at $100/operator hour yields about $3,333/month of available capacity. On the full $1,178 pre-production scenario, substituting time only, break-even is about 7.1 saved minutes per case. This excludes one-time delivery and any service interruption avoided. Measure with matched manual/assisted cases; cost per truly useful, grounded answer matters more than cost per invocation. Use deterministic data prep, small evidence windows, deduplicated cases, paced analytical work and shared services before raising capacity. Track ingestion/SQL saturation, SRE always-on versus active, Foundry tokens and separate per-lane admissions.

Sources: [Azure Retail Prices API](https://prices.azure.com/api/retail/prices), [SRE Agent pricing](https://azure.microsoft.com/en-us/pricing/details/sre-agent/), [SRE Agent billing examples](https://learn.microsoft.com/en-us/azure/sre-agent/pricing-billing), [Private Link pricing](https://azure.microsoft.com/en-us/pricing/details/private-link/), and [Agent Landing Zone sizing planner](https://azure.github.io/AI-Landing-Zones/agent-landing-zone/sizing-cost-planner/).
