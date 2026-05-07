# ADR-001 — Cloud Provider Selection

**Date:** 2026-03-17  
**Status:** Accepted  
**Deciders:** Voxora Engineering

## Context

We need a cloud provider for a voice AI SaaS targeting Italian SMBs (medical practices, salons, professional services). Key constraints: GDPR data residency in Italy/EU, low latency for voice tool calls (<200ms), scale-to-zero for cost efficiency, and a path to enterprise/healthcare compliance.

## Decision

**Azure (Italy North — Milan)** is the chosen provider.

## Evaluation

| Criterion | Azure | GCP | AWS | Fly.io |
|---|---|---|---|---|
| Italian data center | Italy North (Milan) ✓ | europe-west8 (Milan) ✓ | None (Ireland) ✗ | Frankfurt only |
| Cold start latency | ~300ms (mitigated: min=1) | ~120ms | ~800ms | ~80ms |
| Secret management | Key Vault + Managed Identity ★ | Secret Manager + MSA ★ | Secrets Manager + IAM | Infisical (3rd party) |
| Enterprise/PA Italy | Preferred ★ | Acceptable | Acceptable | Not viable |
| Healthcare compliance | HIPAA/ISO 27001 ✓ | HIPAA/ISO 27001 ✓ | HIPAA/ISO 27001 ✓ | No BAA |
| Vendor risk | Microsoft (AAA) | Google (AAA) | Amazon (AAA) | Startup (C) |
| Cost at 20 tenants | €79/mo | €45/mo | €130/mo | €28/mo |
| Founder familiarity | High ★ | Medium | Medium | Medium |

## Rationale

GCP Cloud Run is technically superior on cold start and cost. However, Azure wins on the commercial dimension that matters most for Voxora's ICP: **Italian healthcare and enterprise clients explicitly prefer Microsoft infrastructure** due to existing Microsoft 365 agreements, local compliance frameworks, and procurement policies. The cold start problem is fully mitigated by `min_replicas=1` on the API container (+€15/mo). The cost difference (~€34/mo at 20 tenants) is negligible against a €5,980 MRR target.

## Consequences

- All infrastructure defined in Terraform targeting Azure RM provider
- Bicep is NOT used (Terraform is vendor-agnostic; useful if multi-cloud becomes relevant)
- Key Vault + Managed Identity is mandatory from day 1 — no retrofitting
- VNet integration must be in initial design — cannot be added post-deploy on Container Apps
