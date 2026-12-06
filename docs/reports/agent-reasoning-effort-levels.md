# 推理档位与 token 用量

四个客户端直连 DeepSeek，在同一数学任务下每档重复 8 次。下表给出每次任务所有请求的推理 token 总和，按档位列出均值 ± 标准差。各档任务均通过。

| 客户端 | 首个带工具请求中的档位字段 | low | medium | high |
|---|---|---:|---:|---:|
| Claude Code | `output_config.effort`，同时发送自适应 thinking | 102 ± 23 | 178 ± 63 | 128 ± 52 |
| Codex CLI | `reasoning.effort` | 217 ± 107 | 170 ± 60 | 155 ± 51 |
| opencode | `reasoning_effort` | 287 ± 113 | 273 ± 97 | 294 ± 64 |
| pi | `reasoning_effort` | 74 ± 17 | 89 ± 14 | 87 ± 14 |

pi 的 `xhigh` 和 `max` 都发送 `high`。opencode 的 `minimal` 和 `max` 均省略推理字段。pi 在 `off` 下同样省略该字段，上游仍报告推理用量，平均 80 个 token。

这组样本中，档位与平均用量没有一致的递增关系。判断网关是否改写档位，应同时检查客户端请求和上游实收字段。测试范围见[客户端接入实测](agent-integration-test-results.md)。
