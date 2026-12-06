# 使用指南

## 运行检测

在仓库根目录使用 Python 3.11 或更高版本。以下命令运行本地 mock 自检，无需 API key。

```bash
python -m pip install -e .
gwprobe selfcheck --preset quick --out out/quick
gwprobe diagnose --from out/quick
```

运行 `gwprobe ui` 打开 [Web 控制台](http://127.0.0.1:7788)，可以配置目标、选择协议和探针、查看报告。

测量真实网关时，将目标与同模型的直连端点配对。在 [目标配置示例](../examples/config/targets.example.yaml) 中选择两者都支持的协议。下面以 OpenAI Chat Completions 为例，复制配置后填写实际地址、模型名和密钥。

```bash
cp examples/config/targets.example.yaml targets.yaml
cp examples/config/.env.example .env
gwprobe run --target newapi --baseline openai --protocol openai_chat --preset quick --out out/comparison
gwprobe diagnose --from out/comparison
```

`--protocol` 可取 `openai_chat`、`openai_responses`、`anthropic_messages`、`gemini_generate`。`--only` 按探针 ID 前缀筛选。`--preset diagnosis` 包含边界搜索，会为同一参数发送多次请求。

## 解读结果

每份诊断按目标和入站协议分组。原始记录在输出目录的 `results.json`。

| 诊断项 | 如何解读 |
|---|---|
| 请求与响应 | 直连对照可定位客户端看到的差异。将网关指向受控 mock 并配置 `upstream_mock.journal_url`，才能核对上游实际收到的字段。 |
| 参数边界 | 同时记录已接受值和已拒绝值。到达搜索上限仍成功时，只能报告下界。两端都有精确上限时才计算差值。 |
| 模型与供应商 | 分别查看模型家族与部署来源的候选、匹配信号及冲突。同一模型可能由多个平台提供。 |
| 网关框架 | 查看中间层候选和命中的响应头、错误等证据。单个自报头只能作为线索。 |
| 兼容性问题 | 按探针 ID 核对断言、请求和响应。字段缺失、显式 `null` 和类型变化分别记录。 |

## 维护探针

在 [catalog/probes](../catalog/probes/) 下按行为选目录，文件名使用小写英文单词和连字符。例如 [单工具调用往返](../catalog/probes/tool-calling/single-tool-roundtrip.yaml) 的 ID 是 `A1-single-tool-roundtrip`。命令、预设和基线引用 YAML 的 `id`。共享工具集存放在 [\_tools](../catalog/probes/_tools/)，`tools_ref` 使用文件名去掉扩展名后的值。

| 配置 | 用途 |
|---|---|
| [工具调用探针](../catalog/probes/tool-calling/single-tool-roundtrip.yaml) | `protocols` 指定协议，`request` 定义输入，`followup` 回填工具结果，`expect_first` 和 `expect` 分别检查首轮与末轮。 |
| [响应字段探针](../catalog/probes/responses/field-presence-and-types.yaml) | `compare_fields` 按协议列出需要和直连响应比较的 JSON 路径。 |
| [停止串数量边界](../catalog/packs/boundaries/probes/LIM-stop-seqs.yaml) | `limit` 定义搜索区间，生成器按变量构造请求。 |
| [客户端场景](../catalog/probes/client-scenarios/)与[请求回放](../catalog/probes/client-replays/) | 前者构造客户端行为，后者收录实际捕获的请求样本。 |
| [预设](../catalog/presets.yaml)与[诊断分组](../catalog/diagnostics.yaml) | 预设指定运行范围，诊断分组将探针 ID 对应到五个问题。 |

```bash
gwprobe lint
gwprobe coverage --by-question
gwprobe selfcheck --only A1-single-tool-roundtrip --out out/single-tool
```
