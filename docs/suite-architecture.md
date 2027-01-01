# EdgeForge Suite Architecture — START HERE

You are in the **Engine** repository (product **EdgeForge**, Python module and CLI
`appbuilder`). Use this map to choose a starting point for yourself or your AI agent.

- **Try the supplied Engine example.** The [Workspace/Item quickstart](quickstart.md)
  uses only the Engine `v5.1.0` checkout.
- **Author in Studio.** The [Account walkthrough](https://github.com/edgeforge-suite/EdgeForgeStudio/blob/main/docs/newcomer-journey.md)
  was written for Studio `v5.0.1` and Engine `v5.0.0`. For a new run, use
  [Engine `v5.1.0`](../README.md#using-engine-with-studio) with Knowledge Assist off.
- **Propose a contribution.** Follow the owning repository's rules for
  [Engine](../CONTRIBUTING.md),
  [Studio](https://github.com/edgeforge-suite/EdgeForgeStudio/blob/main/CONTRIBUTING.md), or
  [Knowledge Server](https://github.com/edgeforge-suite/EdgeForgeKnowledgeServer/blob/main/CONTRIBUTING.md).

---

## 1. What EdgeForge is

EdgeForge is a **contract-preserving modernization platform** for
legacy-heavy enterprise domains. It takes the contracts a legacy system
must keep honoring — upstream APIs and downstream files/tables/messages — and
generates a replacement application that stays **backward-compatible at the
edges** while modernizing everything inside. It is deterministic, governed, and
evidence-backed; it is **not** generic AI code generation. Business logic stays
explicit, reviewed, and traceable.

## 2. The suite map (3 core repos + optional tooling + generated apps)

```
Knowledge Server (optional)
       │ evidence and suggestions through Knowledge Assist
       ▼
    Studio ──authors──► manifest ──► Engine ──generates──► standalone Spring Boot app
```

The **Engine owns the manifest contract** — `appbuilder/schema/manifest-v2.schema.json`
is the authoritative runtime validator. Studio (and any other upstream producer)
**conforms to** that schema; the Engine does not depend on them. (See
[`docs/upstream-integration-boundary.md`](upstream-integration-boundary.md).)

**Released products** in the v5.0.0 Suite:

| Component | Repository | Role |
|---|---|---|
| **Engine** (`appbuilder`) | [EdgeForge](https://github.com/edgeforge-suite/EdgeForge) | Generates a standalone app from a reviewed manifest. Owns the manifest and generation contracts. |
| **Studio** | [EdgeForgeStudio](https://github.com/edgeforge-suite/EdgeForgeStudio) | Authors and reviews the manifest, then invokes Engine for generation. |
| **Knowledge Server** (KS) | [EdgeForgeKnowledgeServer](https://github.com/edgeforge-suite/EdgeForgeKnowledgeServer) | Optional local stdio process that supplies deterministic evidence and suggestions. Knowledge Assist is the opt-in Studio feature that uses it. |

Older records may refer to TestBench for runtime scenario evidence and to
shared-specs as a design-time reference. Both are optional.

Generated apps are standalone Spring Boot projects emitted by Engine. Build and
run them from their output directories with no Suite runtime dependency.

## 3. Core architecture theses

- **Canonical internal model.** External contracts are mapped into a stable,
  normalized internal domain model. Never bind business logic directly to raw
  external shapes; never do API-to-entity generation.
- **Dual-edge contract preservation.** Both edges are first-class contracts:
  **upstream** APIs (REST/JSON, SOAP/XML, XML/XSD) and **downstream** handoffs
  (files, staging tables, messages). Edge contracts live under
  `upstream_interfaces[]` / `downstream_interfaces[]`.
- **Manifest-driven.** Generation reads an explicit, reviewed manifest
  (`manifest-v2`, `schema_version: "2.0"`) — not guesses from arbitrary files.
  New concepts are **additive optional extensions only**.
- **Deterministic output.** For byte-identical fresh output, use the same reviewed input package, Engine
  version and explicit `--generation-run-id`. By default the Engine stamps the current UTC time. No silent inference, no auto-apply.
- **Mode semantics.** Where a feature carries a `mode`: `metadata_only` =
  accepted and recorded but emits **zero generated artifacts**; `active` =
  Engine must **generate the declared behavior or fail fast** — never a silent
  no-op or a plausible scaffold passed off as complete.

## 4. This (Engine) repo structure

**Top-level:**

| Path | What it is |
|---|---|
| `appbuilder/` | The Engine Python package (generation logic; see below). |
| `docs/` | Suite + Engine docs. Canonical index: [`docs/README.md`](README.md). |
| `tests/` | Engine test suite (pytest), including golden-contract fixtures. |
| `examples/` | Sample input projects (`examples/input-projects/<name>/app-definition.yaml`). |
| `GeneratedApps/` | Placeholder documenting that generated-output snapshots are not committed; regenerate representative apps from `examples/input-projects/` or `tests/fixtures/`. |
| `templates/` | Generation templates (`springboot/`, `python/`). |
| `.github/` | CI workflows and repo automation. |
| `CONTRIBUTING.md` · `README.md` · `CHANGELOG.md` · `requirements.txt` | Authoritative rules · baseline · changelog · pinned deps. (`CLAUDE.md` / `AGENTS.md` / `.github/copilot-instructions.md` are thin tool-specific pointers to `CONTRIBUTING.md`.) |

**`appbuilder/` subpackages:**

| Package | Responsibility |
|---|---|
| `api/` | Builder API surface (thin package placeholder today). |
| `contracts/` | Ingest + validate external contract definitions (manifest loader, SOAP/WSDL, XML/XSD). |
| `core/` | Archetype dispatch (`archetypes.py`) and manifest version handling; shared abstractions. |
| `metadata/` | Canonical metadata models + translation (incl. file and Kafka contract metadata). |
| `mapping/` | External ↔ canonical mapping ingestion and models. |
| `rules/` | Business-rule ingestion and models. |
| `generation/` | Turn canonical metadata + target profile into the generated app (Java/SQL/build/UI emitters). |
| `target_profiles/` | Runtime compatibility profile catalog (`catalog.py`). |
| `harness/` | Generated-app validation gates / quality checks. |
| `ingestion/` | OpenAPI/Swagger fetch + classify. |
| `mcp/` | Local stdio MCP server tool implementations (`tools/`: catalog, generation, schema). |
| `schema/` | The `manifest-v2.schema.json` JSON Schema plus independently versioned schemas. |
| `testing/` | Compatibility/test scaffolding helpers. |
| `cli.py` | The `appbuilder` CLI (`generate`, `assess`). |
| `mcp_server.py` | Local stdio MCP server entrypoint. |

## 5. Getting started (orientation)

> Step-by-step golden path: see **[`docs/quickstart.md`](quickstart.md)** —
> clone → setup → generate → build & run the sample app → exercise its test
> console (~10 min). The commands below are the orientation subset.
>
> **One-liners:** the root `Makefile` wraps routine tasks — `make test`,
> `make generate-sample`, `make mcp` (run `make help` to list them).

Set up from the Engine checkout root selected in the quickstart (Python 3.11,
constrained dependencies):

```bash
python3.11 -m venv --copies .venv
.venv/bin/python -m pip install -c requirements-lock.txt -r requirements.txt
.venv/bin/python -m pip check
```

Run the test suite:

```bash
.venv/bin/python -m pytest -v
```

Generate a sample app from a manifest:

```bash
.venv/bin/python -m appbuilder.cli generate \
  --manifest examples/input-projects/workspace-items/app-definition.yaml \
  --output /tmp/edgeforge-sample-app
```

Run the local Engine MCP server (stdio; thin adapter over the deterministic
Engine functions):

```bash
.venv/bin/python -m appbuilder.mcp_server
```

(The generated app is a standalone Maven Spring Boot project — `mvn clean
compile` inside the output dir builds it. See the root [`README.md`](../README.md)
for the full local-run and MCP-client config detail.)

## 6. Where do I go for X?

| I want to… | Go to |
|---|---|
| Add/extend an **edge-contract family** (file, XML/XSD, SOAP/WSDL, …) | Design first: [`docs/edge-contract-expansion-roadmap.md`](edge-contract-expansion-roadmap.md) + [`docs/edgecontracts/`](edgecontracts/README.md). Then code: `appbuilder/contracts/` (parse/validate) + `appbuilder/generation/` (emit). |
| Change how the **app is generated** | `appbuilder/generation/` |
| Change the **canonical model** | `appbuilder/metadata/` |
| Add/adjust a **target profile** | `appbuilder/target_profiles/catalog.py` |
| Change **validation / quality gates** | `appbuilder/harness/` |
| Change **mapping** or **rules** ingestion | `appbuilder/mapping/` · `appbuilder/rules/` |
| Touch the **local MCP server** | `appbuilder/mcp/` + `appbuilder/mcp_server.py` (bounded surface — design revision required to expand) |
| Change **authoring / review UX** | [Studio](https://github.com/edgeforge-suite/EdgeForgeStudio) |
| Change the **Knowledge Assist user experience** | [Studio](https://github.com/edgeforge-suite/EdgeForgeStudio) |
| Change **indexing or retrieval** | [Knowledge Server](https://github.com/edgeforge-suite/EdgeForgeKnowledgeServer) |
| Change **runtime / scenario checks** | [Engine smoke scripts](https://github.com/edgeforge-suite/EdgeForge/tree/main/scripts/smoke) for generated-app compile, regeneration, and runtime checks, plus L5 orchestration. [Engine tests](https://github.com/edgeforge-suite/EdgeForge/tree/main/tests) for pytest unit and integration coverage and contract fixtures. |
| Change the **manifest / contract schema** | Engine owns [`appbuilder/schema/manifest-v2.schema.json`](../appbuilder/schema/manifest-v2.schema.json); field guide: [`docs/manifest-schema.md`](manifest-schema.md). |
| Understand the **handoff/enterprise-readiness plan** | [`docs/enterprise-readiness-roadmap.md`](enterprise-readiness-roadmap.md) (master tracker) |
| Answer an **import / compliance question** (license, secrets, telemetry, standalone, portability) | [`docs/compliance-and-portability.md`](compliance-and-portability.md) |
| Understand the **trust boundaries / attack surface** (security architect's view) | [`docs/security-boundary-map.md`](security-boundary-map.md) |

## 7. Build & review workflow (conventions)

Summarized from [`CONTRIBUTING.md`](../CONTRIBUTING.md) — **that file is authoritative**:

- **PR-only.** Never push or merge directly to `main`. Every change goes through
  a pull request; review-first by default.
- **Dual-agent loop.** Whoever **authors** a PR is not its primary reviewer —
  build and review are handed across agents.
- **Branch naming:** `<agent>/{feature|fix|docs|chore}/<short-desc>` where
  `<agent>` ∈ `claude | codex | devin | <human>`; plus `generated/<app-name>`
  and `review/<agent>-<topic>`.
- **PR title prefixes:** `[FEATURE]` · `[FIX]` · `[DOCS]` · `[CHORE]` ·
  `[GENERATED]`.
- **PR body** states what changed, why, how it was validated, and any risk to
  contract compatibility / backward compatibility.

## 8. Non-negotiable invariants

Summarized here; [`CONTRIBUTING.md`](../CONTRIBUTING.md) is the source of truth.

- **Public-safe committed content.** Synthetic examples and necessary public
  upstream references/attribution are permitted; private customer/organization
  material is excluded. See the current contribution and source-release policy.
- **Generated apps are standalone.** No runtime dependency on EdgeForge,
  Studio, KS/KA, or MCP. Each generated app is independently buildable with its
  own `README.md` and `Dockerfile`.
- **Canonical model, never API-to-entity.** Map external contracts into the
  canonical internal model; keep external adapters separate from core logic.
- **Deterministic Engine output.** The reviewed package, Engine version and run ID determine the generated files. No generic AI
  inference, no silent auto-apply, no name inference; `active`/explicit mappings
  generate a supported artifact **or fail fast**.
- **Manifest is additive-only after the completed coordinated cut.** V2-E makes Engine
  single-dialect `schema_version: "2.0"`; V2-S makes Studio export `2.0`; paired-branch and
  post-merge V2-X passed. Optional extensions evolve within that active dialect.
- **Edge contracts stay in their arrays.** Use `upstream_interfaces[]` /
  `downstream_interfaces[]`; never add parallel `*_contracts[]` arrays and never
  route file/XML/SOAP edge contracts through `data_handoffs[]` (that stays
  table/datastore-handoff oriented).

## 9. Pointers

- [`docs/README.md`](README.md) — the canonical docs index (start there for the
  full doc set).
- [`docs/enterprise-readiness-roadmap.md`](enterprise-readiness-roadmap.md) —
  the suite-level master tracker for import-readiness and handoff.
- [`docs/edge-contract-expansion-roadmap.md`](edge-contract-expansion-roadmap.md)
  — the strategic roadmap for upstream/downstream edge-contract preservation.
- [`docs/appbuilder-context.md`](appbuilder-context.md) — historical development
  snapshot and later dated notes.
- [`docs/repo-blueprint.md`](repo-blueprint.md) — foundational architecture and
  module detail.
- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — authoritative rules and invariants
  (the `CLAUDE.md` / `AGENTS.md` / Copilot files are thin pointers to it).
