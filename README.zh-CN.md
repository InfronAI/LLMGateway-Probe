# LLMGateway-Probe

[English](README.md) · 中文

LLMGateway-Probe 是一个轻量的 Python 黑盒 benchmark，用探针检查网关是否符合协议规则，也可将网关响应与直连基线对照。支持 **OpenAI Chat Completions、OpenAI Responses、Anthropic Messages、Gemini generateContent**。每项结论都可回到相应协议的探针记录。

![CLI 和 Web 控制台从目录选择探针。引擎按协议发送请求、记录响应并检查协议约束。直连基线可用于对照，模拟上游日志可用于核对转发。图中基线实例的 completion_tokens 为 null，total_tokens 缺失。](docs/assets/architecture.zh-CN.svg)

执行器也可复用已保存的直连基线。右下角展示同一次受控模拟测量中的两项判定。 [探针定义](catalog/probes/responses/field-presence-and-types.yaml) · [测量记录](examples/results/mock-usage-fields/results.json)

## 项目背景

OpenRouter、LiteLLM、new-api / one-api、CLIProxyAPI、sub2api 等网关，以及 vLLM、SGLang、llama.cpp 等推理服务，都可能接收同一种 API 请求。客户端能完成一次普通对话，仍可能在第二轮回填工具结果时失败。网关也可能接受一整组停止串，却只把其中一部分发给上游。这些差异会影响应用能否在端点之间迁移。

## 对社区的价值

- **应用和 SDK 开发者**可以用实际依赖的功能筛选探针，在切换端点前检查工具调用、流式解析和结构化输出。
- **网关维护者**可以用探针 ID、请求样本和直连结果复现兼容性问题，再用同一探针验证修复并加入回归测试。
- **社区贡献者**可以把遇到的差异写成 YAML 探针，附上协议、模型、网关版本和脱敏结果。其他人能在自己的部署上复测，确认问题出现在哪些条件下。

## 探针从哪里来

本项目的所有探针都来自我们在维护 infron.ai 时修复过的兼容性问题。

## 检测范围

| 要回答的问题 | 采集的证据 |
|---|---|
| 网关改写了哪些请求或响应？ | 对照两端的工具回传、JSON Schema、流式事件、推理、错误信封和 Usage。接入受控 mock 上游后，可直接核对它实际收到的请求。 |
| 参数规模边界差多少？ | 分别搜索枚举、图片、工具、工具名和停止串的上限；报告区分准确上限、下界和无法判断的情况。 |
| 模型家族及推理供应商是谁？ | 按协议匹配响应形状、错误和已观测到的来源特征，分别展示模型家族和部署来源候选，例如 Claude 与 Bedrock。 |
| 能否识别网关或服务框架？ | 独立匹配网关档案。LiteLLM、new-api、CLIProxyAPI、sub2api 有实测档案；OpenRouter、one-api、vLLM、SGLang、llama.cpp 可用明确的 HTTP Server 自报值作为弱线索。 |
| 哪些差异会影响兼容性？ | 依据字段缺失、类型变化、协议约束、配对响应与边界差异生成发现，并保留证据和未确定项。 |

不同服务即使接受同一种入站协议，也可能采用不同的转换和推理实现。来源匹配是黑盒推断。仅凭通用响应形状、缺少某个响应头或相同得分的候选，无法唯一确认部署方。

## 按协议诊断

`diagnosis` 预设在一次运行中采集工具调用、结构化输出、流式事件、推理、错误、Usage 和来源信号，并搜索枚举、图片、工具、停止串的数量边界。边界搜索属于高成本测试。可以先离线查看仓库中的历史样例：

```bash
python -m pip install -e .
gwprobe diagnose --from examples/results/litellm --target litellm-anth --protocol anthropic_messages
```

配置网关和同模型直连目标后，运行以下命令。将目标名替换成 `targets.yaml` 中的名称。

```bash
gwprobe run --target newapi --baseline openai --preset diagnosis --out out/diagnosis
gwprobe diagnose --from out/diagnosis --json
```

技术报告按协议列出观测和探针 ID。直连样本能显示字段、类型和行为差异；网关连接受控 mock 时，还能核对上游实际收到的请求。边界两侧都精确收敛时显示数值差，单侧只测到下界时保留范围。模型家族、部署供应商和网关框架分别展示，并附档案匹配证据。

### 维护诊断探针

内置探针按功能放在 [catalog/probes](catalog/probes/) 下，目录和文件名使用小写英文和连字符。例如 [单工具往返](catalog/probes/tool-calling/single-tool-roundtrip.yaml) 的 ID 是 `A1-single-tool-roundtrip`。用 ID 筛选探针，预设、报告和基线也使用这个 ID。

命令行和 Web 控制台共用 [catalog/presets.yaml](catalog/presets.yaml) 中的预设。五个问题与探针 ID 的对应关系在 [catalog/diagnostics.yaml](catalog/diagnostics.yaml)。`diagnosis` 取五组探针的并集，每个探针只在声明支持的协议中执行。例如 Responses 的边界清单不包含 `stop`。下面的命令可检查选择规则、查看各协议的覆盖数，并用本地 mock 验证结果。

```bash
gwprobe lint
gwprobe coverage --by-question
gwprobe selfcheck --preset diagnosis --out out/mock-diagnosis
gwprobe ui
```

浏览器打开 [本地控制台](http://127.0.0.1:7788)，可按 Mock 或有发现筛选检测记录，查看协议边界、候选来源及完整证据。`A5-response-fields` 在两端成功响应之间逐协议比较字段的存在性与 JSON 类型，区分字段缺失和显式 `null`。例如，本地 Bedrock 与 Anthropic 两个模拟配置的图片上限分别为 20 和 600，这组值用于验证探针和报告。实际服务的边界需要实测。

仓库保存了两份可复核的模拟记录，换一台机器也可以离线查看：

```bash
gwprobe diagnose --from examples/results/mock-claude-limits
gwprobe render --from examples/results/mock-usage-fields --out out/mock-usage-fields
```


## 它实际测出过什么

下面这些都是在本机用 DeepSeek 作上游、对三个真实网关实测得到的，并用网关上游一侧的抓包核实过原因（测试时间 2026-11，版本：LiteLLM 1.111.0、new-api v1.0.0-rc.51）：

| 发现 | 怎么发现的 |
|---|---|
| LiteLLM 把 `stop` 数组**截断成前 4 个**再转发（客户端发 64 个，上游只收到 4 个） | `LIM-stop-seqs` 边界搜索：直连上限 16，经 LiteLLM 却"接受 64 个"——上限没放宽，是请求被改了 |
| CLIProxyAPI 的 Anthropic 透传路线**丢掉 `temperature`**（发 4.0，上游请求体里根本没有这个字段） | `LIM-temperature`：直连上限为 2.0，经它却接受 4.0 |
| CLIProxyAPI 的 Chat 路线把 `max_completion_tokens` **改写成 `max_tokens`**，于是触发了上游对 `max_tokens` 的上限，而另外两个网关原样转发 | `LIM-max-tokens` 与 `LIM-max-tokens-legacy` 两个探针的结果不同 |
| 某上游对 `response_format` 在 Anthropic / Responses 路线上**静默忽略**——枚举 5000 项也返回 200，只看状态码会得出"没有上限" | `verify: schema_valid`：2xx 还要求响应真的满足 schema，否则标"被忽略" |
| 三个网关的响应头各有稳定的指纹：`x-litellm-*`、`x-cpa-trace-id`、`x-new-api-version` | `gwprobe profile-from-run` 从一次真实运行里学出中间层档案，直连得到"没有中间层" |

边界数据与样本范围见[边界与来源识别实测](docs/reports/evaluation-coverage-and-provider-attribution.md)。

## 快速开始

需要 Python 3.11 或更高版本。在仓库根目录运行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
gwprobe selfcheck --preset quick --out out/quick
gwprobe list
gwprobe ui
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活环境。命令行也支持 `python -m gwprobe`。Web 控制台默认在本机 7788 端口运行。

对真实目标测试：

```bash
cp examples/config/targets.example.yaml targets.yaml    # 填 base_url 与模型名
cp examples/config/.env.example .env                    # 填 key（只写进本机 .env，不进命令行、不进仓库）

# 网关 vs 原厂：逐字段比较
gwprobe run --target newapi --baseline openai --max-cost low

# 规模边界 + 来源识别（会发较多小请求，成本标为 high）
gwprobe run --target newapi --only LIM,ID- --max-cost high --out out/limits
gwprobe attribute --from out/limits --target newapi
```

**不想花钱、先看看效果**（零成本、不需要任何 key）：

```bash
gwprobe mock --port 8790 &                       # 起 mock 上游
gwprobe run --targets examples/config/targets.mock.example.yaml --target mock-bedrock-claude,mock-anthropic-1p --only LIM-images-count,LIM-temperature --max-cost high --protocol anthropic_messages

# 离线重放仓库里自带的真实实测结果（DeepSeek 直连 + LiteLLM / CLIProxyAPI / new-api）
gwprobe attribute --from examples/results/litellm --target litellm-anth
```

已有 LiteLLM、CLIProxyAPI 或 new-api 实例时，可按 `examples/config/targets.gateways.example.yaml` 配置目标地址和模型。

直连基线可以存成快照复用，不必每次重复花钱；也支持 CI 门禁与跨版本回归对比：

```bash
gwprobe baseline --target openai --out baselines/openai
gwprobe run --target newapi --baseline-dir baselines/openai --fail-on limited
gwprobe diff out/before out/after --fail-on regression
```

## 能力一览

- **声明式 YAML 探针**覆盖工具调用、`json_schema`、流式事件、推理、缓存和错误。自动探针提供字段请求夹具，手写场景断言回合结果与原生协议细节。用 `gwprobe list` 查看当前清单。
- **三档判定**：静态不变量（协议规定的类型、信封、流式语法、usage 算术）→ 直连基线逐字段差分 → mock 上游日志（网关把请求改成了什么、推理签名是否原样回传）。
- **边界自动二分**（`limit:` 探针）：把 `${n}` 从小加到大再二分，收敛到"最大被接受的取值"，同时记下拒绝时的错误原文。只把 400 / 413 / 422 当作"被拒"，限流与连接错误不会被误读成上限；`verify` 防止"功能被静默忽略"被误读成"没有上限"。
- **来源识别**：自动抽取响应 id 形状、响应头、usage 字段集、错误措辞、边界数值等特征，用档案（`catalog/profiles/*.yaml`）打分，给出排序、命中/不符证据、支持度与覆盖率；**证据不够时明说"不认识"**，不会硬挑一个。上游来源与中间层分开判定。
- **完整性审计**：`gwprobe spec-diff` 拿官方机器可读的请求面（OpenAI / Anthropic 官方 SDK 类型、Gemini discovery 文档）逐字段、逐枚举值对照现有探针，列出确定的缺口；`spec-gen` 为每个顶层字段、枚举值、工具类型、`anthropic-beta` 头自动生成接受度探针。官方新增了什么，重跑一次就知道。
- **可插拔**：新能力 = 往 `catalog/packs/` 加 YAML（探针、能力清单、来源档案，必要时一个 `plugin.py`），不改核心代码。
- **mock 上游**：会说四种协议，确定性地吐出各种边界响应、下发并校验推理签名、模拟缓存，还能扮演 `anthropic-1p`、`bedrock-claude`、`azure-openai` 等"人格"来验证检测机制本身。
- **Web 控制台**：配置目标、选择协议和探针、启动后台测量、打开历史报告与下载原始结果。

## 诚实性

- **没有实测的东西不会被当成结论。** 来自厂商文档、没有对真实服务测过的规则，在档案里一律 `verified: false`，报告里标 ◌；对真实服务跑一次后用 `profile-from-run` 才会变成实测规则（✔）。
- HTTP `Server` 自报规则只识别响应中明确给出的软件名。通用代理名、被隐藏的头和未声明身份的实现会留下证据空缺；自报规则标记为未实测。
- 仓库里的**实测档案涵盖 DeepSeek 与四个网关**（`catalog/profiles/measured/`：其中 `examples/results/` 收录了 DeepSeek 直连与 LiteLLM / CLIProxyAPI / new-api 的离线实测结果，`gateway-sub2api` 为单实例实测的手工精简档案）。Anthropic 官方 / Bedrock / Vertex / Azure / OpenAI / Gemini 的档案目前都是文档假设——欢迎有这些服务访问权限的人跑一遍、提交实测档案。
- "语义探针"（带可判定预期）与"接受度探针"（只说明字段被接受/转发）在 `gwprobe coverage` 里分开统计，后者不证明功能生效。
- 响应头指纹会随网关版本变化；`spec-diff` 的"覆盖"按名字匹配，会高估。

## 扩展

```
catalog/packs/<名字>/
  probes/       探针 YAML（可用 $gen 生成器、limit、http、signals、capability）
  capabilities/ 能力清单
  profiles/     来源档案
  plugin.py    可选：register(catalog) 注册生成器
```

```bash
gwprobe packs          # 已加载的包
gwprobe lint           # 引用、信号、档案规则是否悬空
gwprobe coverage       # 能力清单 × 探针
python specs/fetch.py && gwprobe spec-diff --openai-sdk specs/openai-sdk-types --gemini specs/gemini.json --anthropic-sdk specs/anthropic-sdk-types
```

运行命令、结果解读和探针示例见[使用指南](docs/guide.md)。

## 目录

| 目录 | 内容 |
|---|---|
| `catalog/` | 内置探针（`probes/`）、扩展包（`packs/`）、实测来源档案（`profiles/`） |
| `src/gwprobe/` | Python 包，包含 CLI、协议适配、引擎、判定、来源识别和报告 |
| `examples/` | `config/` 中是目标和环境变量示例，`results/` 中是可离线重放的测量结果 |
| `specs/` | 官方协议描述的获取脚本、覆盖率基线和忽略规则 |
| `tests/` | 检测器回归测试与固定样本 |
| `docs/` | 使用指南与研究报告 |

## 安全与成本

- key 只放环境变量或本机 `.env`（已在 `.gitignore`），控制台用环境变量名引用 key。
- 边界探针（`LIM-*`，成本 `high`）每个会发二十次左右的小请求，有的请求体可达十几 MB；默认 `--max-cost low` 不会运行它们。
