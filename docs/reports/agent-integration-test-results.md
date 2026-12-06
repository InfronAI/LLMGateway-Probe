# 客户端接入实测

Claude Code 2.1.332、Codex CLI 0.172.0、opencode 1.19.6 和 pi 1.6.1 使用同一上游 `deepseek-flash`。任务包括修改配置、修复代码、统计行数和解数学题，以最终文件或测试结果判定通过。下表中的分母是任务次数，一次任务可包含多个 API 请求。

| 路线 | 任务通过数 |
|---|---:|
| DeepSeek 直连 | 70/70 |
| LiteLLM，Chat / Responses 上游 | 40/41 |
| CLIProxyAPI，Chat / Responses 上游 | 39/41 |
| new-api，Chat / Responses 上游 | 41/41 |
| Messages 上游，仅 Claude Code | 三个网关各 12/12 |

**LiteLLM 工具回填。** 在 Claude Code 的修复任务中，网关转换后的 Responses 请求在 `function_call` 和 `function_call_output` 之间插入了一条消息。上游返回 HTTP 400，提示找不到配对的工具结果。同一请求在该网关的 Messages 路线上成功。

**CLIProxyAPI 推理档位。** Codex 和 pi 发送 `minimal` 时，网关返回 HTTP 400，列出的可选值为 `low`、`medium`、`high`。上游抓包点未收到这两个请求。

推理用量见[档位采样](agent-reasoning-effort-levels.md)。轻量 benchmark 可单独运行[公开请求样本](../../catalog/probes/client-replays/)。
