# LLMGateway-Probe

English · [中文](README.zh-CN.md)

LLMGateway-Probe is a lightweight Python benchmark that tests an LLM gateway against protocol rules and can compare its responses with a direct baseline. It supports **OpenAI Chat Completions, OpenAI Responses, Anthropic Messages and Gemini generateContent**. Each finding points back to a probe record for the protocol tested.

![The CLI and web console select catalog probes. The runner sends protocol-specific requests and records replies. It checks contracts, optionally compares direct baselines, and inspects forwarding with a mock upstream. In the recorded baseline comparison, completion_tokens is null and total_tokens is absent.](docs/assets/architecture.svg)

The runner can reuse a saved direct baseline. The inset shows two findings from a controlled mock run. [Probe definition](catalog/probes/responses/field-presence-and-types.yaml) · [Recorded evidence](examples/results/mock-usage-fields/results.json)

## Project background

Gateways such as OpenRouter, LiteLLM, new-api / one-api, CLIProxyAPI and sub2api, and inference servers such as vLLM, SGLang and llama.cpp, can accept the same API request. An ordinary chat may succeed while a second turn that returns a tool result fails. A gateway may also accept an entire array of stop sequences and forward only part of it. These differences affect whether an application can move between endpoints.

## Value to the community

- **Application and SDK developers** can select probes for the features they depend on and check tool calls, stream parsing and structured output before switching endpoints.
- **Gateway maintainers** can reproduce an issue using its probe ID, sample request and direct result, then run the same probe to verify a fix and catch regressions.
- **Contributors** can turn a difference they encounter into a YAML probe and share the protocol, model, gateway version and redacted results. Others can repeat the measurement on their own deployments to establish when the issue occurs.

## Where the probes come from

Every probe in this project comes from a compatibility bug we fixed while maintaining infron.ai.

## What it measures

| Question | Evidence |
|---|---|
| Which requests or responses does the gateway change? | Compare tool results, JSON Schema, streaming events, reasoning fields, error envelopes and usage. A controlled mock upstream can record the request it received. |
| How far do parameter limits differ? | Search limits for enum items, images, tools, tool-name length and stop sequences. Reports distinguish exact limits, lower bounds and inconclusive searches. |
| Which model family and inference provider may be serving the request? | Match response shapes, errors and observed signals by protocol. Model family and hosting platform appear separately, for example Claude and Bedrock. |
| Can the gateway or serving framework be identified? | Match gateway profiles independently. Measured profiles cover LiteLLM, new-api, CLIProxyAPI and sub2api. An explicit HTTP Server header can provide a weak clue for OpenRouter, one-api, vLLM, SGLang or llama.cpp. |
| Which differences affect compatibility? | Findings cite missing fields, type changes, protocol constraints, paired responses and limit differences. Unresolved observations remain visible. |

Services accepting the same protocol may use different translation and inference implementations. Attribution is a black-box inference. A generic response shape, an absent header or a tie between candidates leaves the deployment provider unresolved.

## Diagnose by protocol

The `diagnosis` preset probes tool calls, structured output, streaming, reasoning, errors, usage and attribution signals. It also searches limits on enum items, images, tools and stop sequences. Limit searches are high-cost tests. To inspect a recorded run offline, use the bundled sample.

```bash
python -m pip install -e .
gwprobe diagnose --from examples/results/litellm --target litellm-anth --protocol anthropic_messages
```

Configure the gateway and a direct endpoint serving the same model. Substitute the target names from your `targets.yaml`.

```bash
gwprobe run --target newapi --baseline openai --preset diagnosis --out out/diagnosis
gwprobe diagnose --from out/diagnosis --json
```

The report lists observations and probe IDs by protocol. Paired runs show field, type and behavior differences. A controlled upstream records what the gateway sent. The report gives a numerical difference when both limits are exact and keeps a range when one side has only a lower bound. Model family, hosting provider and gateway framework each have their own evidence.

### Maintain diagnostic probes

Core probe paths use lowercase English words separated by hyphens and are grouped by behavior. The single-tool round trip has the ID `A1-single-tool-roundtrip`. CLI filters, presets, reports and baselines use that ID. [Probe catalog](catalog/probes/) · [Single-tool round trip](catalog/probes/tool-calling/single-tool-roundtrip.yaml)

The CLI and web console share presets. The `diagnosis` preset combines the probes for all five questions and runs each probe on its declared protocols. For example, the Responses boundary list omits `stop`. Use the commands below to check selection rules, inspect coverage by protocol and verify results locally. [Presets](catalog/presets.yaml) · [Question-to-probe mapping](catalog/diagnostics.yaml)

```bash
gwprobe lint
gwprobe coverage --by-question
gwprobe selfcheck --preset diagnosis --out out/mock-diagnosis
gwprobe ui
```

In the console, filter for mock runs or runs with findings and inspect protocol limits, candidate providers and evidence. `A5-response-fields` compares field presence and JSON types in paired successful responses. It distinguishes a missing field from an explicit `null`. The Bedrock and Anthropic mock configurations have image limits of 20 and 600 respectively. These values exercise the probe and report. Real limits require a live measurement. [Local console](http://127.0.0.1:7788)

Two bundled mock runs can be inspected offline.

```bash
gwprobe diagnose --from examples/results/mock-claude-limits
gwprobe render --from examples/results/mock-usage-fields --out out/mock-usage-fields
```

## Findings from measured gateways

In November 2026, the project tested three gateways against the same DeepSeek upstream, including LiteLLM 1.111.0 and new-api v1.0.0-rc.51. Upstream-side captures confirmed request rewrites on the tested routes.

| Observation | Evidence |
|---|---|
| LiteLLM forwarded only the first four stop sequences. | The direct endpoint accepted up to 16. LiteLLM accepted all 64 in the `LIM-stop-seqs` request, and the upstream received four. |
| CLIProxyAPI omitted `temperature` on its Anthropic pass-through route. | The direct limit was 2.0. The gateway accepted 4.0 in `LIM-temperature`, and the upstream request omitted the field. |
| On its Chat route, CLIProxyAPI renamed `max_completion_tokens` to `max_tokens`, activating the upstream limit for that field. The other two gateways forwarded the original name. | The `LIM-max-tokens` and `LIM-max-tokens-legacy` probes produced different results. |
| The upstream silently ignored `response_format` on its Anthropic and Responses routes. Even a 5,000-item enum returned HTTP 200. | With `verify: schema_valid`, the probe also checks whether the response satisfies the schema and marks an ignored constraint. |
| Each tested gateway produced a distinct response-header signal. | `profile-from-run` captured `x-litellm-*`, `x-cpa-trace-id` and `x-new-api-version`. The direct run yielded no intermediary match. |

The report gives measured limits and the scope of the sample. [Limits and attribution measurements](docs/reports/evaluation-coverage-and-provider-attribution.md)

## Quick start

Use Python 3.11 or newer. From the repository root, run

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
gwprobe selfcheck --preset quick --out out/quick
gwprobe list
gwprobe ui
```

On Windows PowerShell, activate the environment with `.venv\Scripts\Activate.ps1`. You can also invoke the CLI with `python -m gwprobe`. The web console listens locally on port 7788 by default.

To test a live target, configure its base URL and model name. Keep credentials in your local environment or `.env`.

```bash
cp examples/config/targets.example.yaml targets.yaml
cp examples/config/.env.example .env

# Compare the gateway and direct endpoint field by field
gwprobe run --target newapi --baseline openai --max-cost low

# Search limits and collect attribution evidence
gwprobe run --target newapi --only LIM,ID- --max-cost high --out out/limits
gwprobe attribute --from out/limits --target newapi
```

Try the local mock or inspect recorded measurements without an API key or token charges.

```bash
gwprobe mock --port 8790 &
gwprobe run --targets examples/config/targets.mock.example.yaml --target mock-bedrock-claude,mock-anthropic-1p --only LIM-images-count,LIM-temperature --max-cost high --protocol anthropic_messages

# Inspect an included live measurement offline
gwprobe attribute --from examples/results/litellm --target litellm-anth
```

For an existing LiteLLM, CLIProxyAPI or new-api instance, see `examples/config/targets.gateways.example.yaml` for endpoint and model configuration.

Save a direct baseline to reuse it across runs, apply a CI gate or compare results across versions.

```bash
gwprobe baseline --target openai --out baselines/openai
gwprobe run --target newapi --baseline-dir baselines/openai --fail-on limited
gwprobe diff out/before out/after --fail-on regression
```

## Features

- **Declarative YAML probes** cover tools, JSON Schema, streaming, reasoning, caching and errors. Generated requests exercise individual fields. Handwritten scenarios check turn outcomes and protocol details. Run `gwprobe list` for the catalog.
- **Three sources of verdicts** cover protocol invariants such as types, envelopes, stream syntax and usage arithmetic, field-by-field direct comparisons, and the mock upstream journal for forwarded requests and reasoning signatures.
- **Boundary probes** increase `${n}`, then use binary search to find the largest accepted value and record the rejection. HTTP 400, 413 and 422 count as rejections. Rate limits and connection errors leave the boundary unresolved. A `verify` check can detect an ignored feature.
- **Attribution** scores upstream and gateway profiles separately using response IDs, headers, usage fields, errors and measured limits. The report includes matches, conflicts, support and coverage and can leave the result unknown.
- **Coverage auditing** compares probes with official SDK types and Gemini Discovery via `spec-diff`. The `spec-gen` command generates acceptance probes for top-level fields, enum values, tool types and `anthropic-beta` headers.
- **Extension packs** group probes, capabilities and profiles under `catalog/packs/`, with an optional `plugin.py`.
- **A local mock upstream** supports all four protocols, issues and checks reasoning signatures, simulates caching and provides deterministic boundary responses. Mock profiles include `anthropic-1p`, `bedrock-claude` and `azure-openai`.
- **The web console** configures targets, selects protocols and probes, starts measurements, displays saved reports and downloads raw results.

## Interpreting the evidence

- Profiles based on vendor documentation carry `verified: false` (◌). Rules derived from measured runs using `profile-from-run` are marked as measured (✔).
- HTTP `Server` rules recognize explicitly named software and are marked unverified. Generic proxies, hidden headers and implementations that omit their identity leave gaps.
- Measured profiles in `catalog/profiles/measured/` cover DeepSeek and four gateways. The repository includes offline results for DeepSeek direct, LiteLLM, CLIProxyAPI and new-api. The `gateway-sub2api` profile was distilled manually from one instance. Profiles for Anthropic direct, Bedrock, Vertex, Azure, OpenAI and Gemini are documentation-based hypotheses. Contributions from measured deployments are welcome.
- `gwprobe coverage` counts semantic probes with testable expectations separately from acceptance probes. An accepted field still requires a behavioral check to establish that it took effect.
- Header signals can change across gateway versions. Matching field names in `spec-diff` can overestimate coverage.

## Extend the catalog

```text
catalog/packs/<name>/
  probes/        Probe YAML supporting $gen, limit, http, signals and capability
  capabilities/  Capability definitions
  profiles/      Attribution profiles
  plugin.py      Optional register(catalog) hook for generators
```

```bash
gwprobe packs
gwprobe lint
gwprobe coverage
python specs/fetch.py && gwprobe spec-diff --openai-sdk specs/openai-sdk-types --gemini specs/gemini.json --anthropic-sdk specs/anthropic-sdk-types
```

For commands, result interpretation and probe examples, see the [usage guide (Chinese)](docs/guide.md).

## Repository layout

| Directory | Contents |
|---|---|
| `catalog/` | Core probes in `probes/`, extension packs in `packs/` and measured profiles in `profiles/` |
| `src/gwprobe/` | Python CLI, protocol adapters, execution engine, assessment, attribution and reporting |
| `examples/` | Target and environment configuration in `config/`, offline measurements in `results/` |
| `specs/` | Spec fetcher, coverage baseline and ignore rules |
| `tests/` | Regression tests and fixtures |
| `docs/` | Usage guide and reports |

## Credentials and cost

- Keep API keys in environment variables or a local `.env` covered by `.gitignore`. The console refers to keys by environment variable name.
- Each high-cost `LIM-*` probe can issue around 20 requests, with some payloads exceeding 10 MB. The default `--max-cost low` skips these probes.
