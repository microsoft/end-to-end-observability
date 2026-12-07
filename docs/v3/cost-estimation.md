# Cost and sizing model

Status: proposal for review | Revision date: 2026-11-26 | Part of [design set v3](README.md)

## Planning scenarios

**About $780/month for a lean pilot ring and about $1,180/month for a busier pre-production ring** (table totals $783.68 and $1,178.22), under the assumptions below. These are illustrative USD estimates, not quotes, a spending authorization, or production sizing. Four rows are planning allowances, not meter quotes. They make up $90 (11%) of the pilot total and $275 (23%) of the pre-production total, so read the totals to the nearest ten dollars.

Assumptions behind both columns:

- **One ring per column**, operated continuously for 730 hours/30 days, on existing shared landing-zone services. The pilot column is assumed to be the sandbox ring at pilot volume. The columns are alternative footprints. If the sandbox ring stays up while the pre-production canary runs (weeks 6-8 of the [delivery plan](delivery-plan.md)), they add instead: up to about $1,960/month for that period.
- **One Azure SRE Agent per ring**, with active use priced from Microsoft's GPT 5.3 Codex incident example. The model provider is an agent-level setting and changes this row (see sensitivities).
- **One real Foundry Standard project and region.** This is the Standard agent setup the [solution design](solution-design.md) selects, with customer-managed Cosmos DB, Storage and Search.
- **The synthetic Foundry foundation already exists.** The model includes an allocation for Domains V2/ITOps compute, SQL and model activity; where shared existing resources are reused, charge only their incremental capacity or agreed allocation. It does not include rebuilding a second dedicated synthetic Foundry foundation, although the design requires a separate Foundry account for each trust class.
- **Domains V2 replay runs in bounded sessions**, not continuously (see sensitivities).
- **Unit prices carry no retrieval date.** Re-query the Retail Prices API and record the date before this model supports an approval.

The Spoke column shows where each row lands: Real (the real-observability AI spoke), Synthetic (the Domains V2 and Agentic ITOps allocation) or Both. The assignments follow each row's stated basis; confirm them when the estimate is re-priced.

| Service and baseline | Spoke | Pilot: 20 investigations, 10 GB logs | Pre-production: 100 investigations, 40 GB logs | Basis |
| --- | --- | ---: | ---: | --- |
| Azure SRE Agent, one | Real | $315.40 | $409.00 | $0.10/AAU x 4 AAUs x 730 h = $292 always-on, plus 11.7 AAUs/case from Microsoft's illustrative GPT 5.3 Codex incident example. Actual cost depends on all token types and chosen SRE model. No free waiver assumed. |
| Azure Container Apps Standard Consumption, one internal replica | Real | $15.65 | $19.59 | 0.5 vCPU/1 GiB, 100/200 active hours, remaining idle, 0.1M/0.5M requests. Central US retail, before free grants. Assumes an internal environment, not paid ACA environment private-endpoint or dedicated-profile charges. |
| Azure App Service Linux Basic B2 plan equivalents, two | Synthetic | $51.10 | $51.10 | $0.035/hour each for producer and review planning allocation. Validate Always On, plan capacity and network/SKU support before choosing it. |
| Azure Functions Flex Consumption FC1 | Synthetic | $10.00 | $25.00 | Planning allowance, not a meter quote. Scale from measured execution count, duration and memory, plus any always-ready capacity. |
| Azure Monitor / Log Analytics Analytics Logs | Both | $27.60 | $110.40 | $2.76/GB at the paid ingestion meter. Includes the stated total for app/platform, synthetic and runtime logs. Application Insights workspace data is not counted twice. Retention beyond included limits and export/search/restore are additional. |
| Azure SQL Database single Standard S2 | Synthetic | $72.60 | $72.60 | $2.42/day x 30 for the ITOps state allocation. Measure DTU utilization and checkpoint lag. |
| Azure Container Registry Premium | Real | $50.00 | $50.00 | $1.6666/day x 30, one registry, no extra replication, build or storage costs beyond base. Verify reuse of an existing registry. |
| Azure AI Search Basic | Real | $73.73 | $73.73 | One Basic unit x $0.101/hour. Validate supported SKU for the selected setup and size additional replicas/partitions or a separate knowledge service before production. |
| Azure Cosmos DB for NoSQL, Azure Storage LRS and Key Vault Standard | Real | $35.00 | $90.00 | Allowances: $20/$60 for eligible Cosmos serverless and $15/$30 for Blob/Key Vault plus transactions. Recalculate if the chosen Foundry setup, capacity or residency requires provisioned throughput or redundancy. |
| Private Link endpoints | Both | $87.60 | $116.80 | 12/16 illustrative endpoints at $0.01/hour. Replace the count with Foundry, data stores, app/services, registry, vault and AMPLS groups actually deployed. Private Link data and regional rates are separate. |
| Microsoft Foundry model consumption | Both | $30.00 | $120.00 | Planning model envelope for Monitor/Watch calls, embeddings and evaluation, not a list price or reuse of historical approvals. Price exact model input/output, cached tokens and embeddings in the approved deployment geography, and measure per-workflow spend. SRE native models are metered above, not here. |
| Private DNS/network traffic allocation | Both | $15.00 | $40.00 | Allowance for incremental DNS/transfer and private-link processing on existing shared platform; validate proposed routing. No new firewall or gateway assumed. |
| **Estimated total per month** | | **$783.68** | **$1,178.22** | Rounded rows; does not include optional platform expansions. |
| **Annualized at steady use** | | **$9,404** | **$14,139** | 12 x monthly scenario, rounded. |

Add separate estimates for an optional dedicated APIM tier, new hub firewall/DNS infrastructure, enterprise security or governance licenses, extra private endpoints/Foundry accounts, higher-resilience SQL or Search, cross-region DR and backup, longer retention, taxes and agreement adjustments. The production proposal requires a fresh quote against actual scope and platform allocations. Do not equate any pre-existing lab cap with an Azure invoice.

## Sensitivities

Five choices change the totals. Each figure below uses the unit prices in the table.

| If this changes | Effect on the monthly total | Basis |
| --- | --- | --- |
| The SRE Agent runs on Claude Opus 4.6 rates instead of GPT 5.3 Codex | +$47 (pilot), +$236 (pre-production) | Microsoft's incident example is about 35.3 AAUs on Claude Opus 4.6 against 11.7 on GPT 5.3 Codex. The reference deployment's agent defaulted to the Anthropic provider, so set and record the provider deliberately (decision D-7). |
| Each additional ring keeps its own SRE Agent | +$292 per agent | 4 AAUs x 730 h x $0.10 always-on. Stopping the agent does not remove the charge; deleting it does. |
| Domains V2 replay runs continuously | About $38 for the synthetic stream alone | The repo's serialization estimate is 38.74 MB per two-hour run. At 360 runs a month that is about 13.9 GB at $2.76/GB, before billing normalization, which is more than the pilot column's 10 GB for all sources. |
| The synthetic Foundry foundation has to be rebuilt | +$73.73 for a second Search Basic unit and +$7.30 per private endpoint, plus storage, Key Vault and model allocation | Applies if G4 cannot reuse the existing environment. Price the full set then. |
| The real spoke uses the Basic agent setup instead of Standard | Removes the Search row ($73.73), the Cosmos DB allowance ($20/$60) and their endpoints | Only if the data-isolation requirement allows Microsoft-managed agent state (decision D-6). The reference ran on Basic. |

## Pay-as-you-go versus commitments

Start pay-as-you-go on metered services. The pilot has too little utilization data to choose Foundry provisioned throughput, eligible database commitments, workspace commitment tiers, or higher fixed capacity; compare against at least one full billing cycle at representative volume. Use a reservation only when the eligible SKU/region, utilization, terms and break-even are confirmed. Cost Management budgets notify; they are not a general hard stop. Use the SRE Agent's active-flow allocation, ITOps workflow admission/ledger caps (including embeddings), route-level rate limits where available, and explicit runtime pause controls. Stopping an SRE Agent leaves its always-on bill in place; deleting it is a separate approved operation. Stopping the Domains V2 replay also leaves provisioned service costs.

The SRE Agent's active-flow allocation cannot be set below 500 AAUs a month (about $50 at $0.10/AAU). The pilot expects about 234 AAUs, so the allocation caps a runaway but does not enforce the pilot volume; the filtered response plan does that.

## Value measurement and optimization

At 100 eligible cases/month, an illustrative 20 minutes saved at $100/operator hour yields about $3,333/month of available capacity. On the full $1,178 pre-production scenario, substituting time only, break-even is about 7.1 saved minutes per case. At the pilot's 20 cases/month the same illustration yields about $667 against $784, and break-even is about 23.5 saved minutes per case. The difference is fixed cost: the SRE Agent's always-on charge alone is $292, or 37% of the pilot total, so one investigation costs about $39 in the pilot column and about $12 in the pre-production column.

This excludes one-time delivery and any service interruption avoided. Measure with matched manual/assisted cases; cost per truly useful, grounded answer matters more than cost per invocation. Use deterministic data prep, small evidence windows, deduplicated cases, paced analytical work and shared services before raising capacity. Track ingestion/SQL saturation, SRE always-on versus active, Foundry tokens and separate per-lane admissions.

Sources: [Azure Retail Prices API](https://prices.azure.com/api/retail/prices), [SRE Agent pricing](https://azure.microsoft.com/en-us/pricing/details/sre-agent/), [SRE Agent billing examples](https://learn.microsoft.com/en-us/azure/sre-agent/pricing-billing), [Private Link pricing](https://azure.microsoft.com/en-us/pricing/details/private-link/), and [Agent Landing Zone sizing planner](https://azure.github.io/AI-Landing-Zones/agent-landing-zone/sizing-cost-planner/).

Checked on 2026-11-26: the billing page lists 4 AAUs per agent-hour, the 11.7 and 35.3 AAU incident examples, and the 500 AAU minimum allocation. The $0.10 per AAU rate could not be read from the pricing page by a plain fetch; confirm it in the pricing calculator.
