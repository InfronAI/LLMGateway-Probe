# 工具调用与结构化输出

| 检查项 | 探针 | 观察重点 |
|---|---|---|
| 单工具往返 | [A1-single-tool-roundtrip](../../catalog/probes/tool-calling/single-tool-roundtrip.yaml) | 首轮参数能否解析，回填结果后能否继续回复。 |
| 并行调用 | [A2-parallel-tools](../../catalog/probes/tool-calling/parallel-tools.yaml) | 同轮是否返回多个调用，每个结果能否匹配对应调用。 |
| 流式工具事件 | [D1-stream-tool-call](../../catalog/probes/streaming/tool-call.yaml) | 事件中的调用标识和参数片段能否组装为完整调用。 |
| Schema 约束 | [E4b-json-schema-nested-nullable](../../catalog/probes/structured-output/nested-nullable.yaml) | 成功响应是否满足嵌套字段的类型、必填项和可空约束。 |
| 响应字段 | [A5-response-fields](../../catalog/probes/responses/field-presence-and-types.yaml) | 同协议成功响应中，哪些字段缺失、为 null 或改变类型。 |

按协议检查原始载荷。Chat 的函数参数位于 `tool_calls[].function.arguments`，Responses 使用 `function_call.arguments`，Messages 使用 `tool_use.input`，Gemini 使用 `functionCall.args`。前两者的函数参数是 JSON 字符串，后两者通常是对象。

结构化输出分三步检查：端点是否接受 Schema、返回内容能否解析为 JSON、解析后的值是否通过 Schema 校验。要定位网关改写了哪个字段，还需核对上游实收载荷。
