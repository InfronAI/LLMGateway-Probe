# 边界与来源识别实测

下表使用同一 DeepSeek 上游，比较直连与三条网关路线。数值只适用于所测模型、协议和配置。`≥` 表示请求在搜索上限仍被接受。

| 参数与入站协议 | DeepSeek 直连 | LiteLLM | CLIProxyAPI | new-api |
|---|---:|---:|---:|---:|
| 停止串数量（Chat） | 16 | ≥64 | 16 | 16 |
| temperature（Messages 透传路线） | 2.0 | 2.0 | ≥4.0 | 2.0 |
| max_completion_tokens（Chat） | ≥4,000,000 | ≥4,000,000 | 393,216 | ≥4,000,000 |

上游侧记录解释了三处差异。LiteLLM 收到 64 个停止串，只转发前 4 个。CLIProxyAPI 的 Messages 路线省略了 `temperature`。它的 Chat 路线把 `max_completion_tokens` 改写为 `max_tokens`，触发了上游对后者的校验。

直连样本中，600 张图片被接受，601 张被拒；工具数量测试到 2,048 个仍被接受。结构化输出还须检查返回值是否符合 Schema，单凭 HTTP 200 无法测出有效的 Schema 枚举上限。

该批样本分别出现 `x-litellm-*`、`x-cpa-trace-id` 和 `x-new-api-version`，可用于匹配中间层。DeepSeek 样本中的 `x-amz-cf-id` 标识 CloudFront，单凭这个头无法判定推理由 Bedrock 提供。

离线查看各目标的探针记录：[DeepSeek 直连](../../examples/results/deepseek-direct/)、[LiteLLM](../../examples/results/litellm/)、[CLIProxyAPI](../../examples/results/cliproxyapi/)、[new-api](../../examples/results/new-api/)。

```bash
gwprobe diagnose --from examples/results/litellm --target litellm-anth --protocol anthropic_messages
```
