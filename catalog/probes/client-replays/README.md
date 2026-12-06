# 真实 Agent 流量回放探针

这些 YAML 探针保存了真实客户端的请求样本。运行 `gwprobe run --target <目标名> --baseline <直连名> --only KR`，即可重放请求并与直连基线比较。

这里只收录**许可证允许再分发**的 Agent 的捕获，请求体里包含它们各自的系统提示词与工具定义：

| Agent | 版本 | 许可证 |
|---|---|---|
| Codex CLI | 0.172.0 | Apache-2.0 |
| opencode | 1.19.6 | MIT |
| pi (`@earendil-works/pi-coding-agent`) | 1.6.1 | MIT |

本机 Claude Code 捕获放在 `claude-code/`，使用 `KR-claude-*` ID。该目录仅供本地回放，Git 和发布包均排除其内容。
