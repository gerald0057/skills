# 结果 JSON

成功结果的 `schema_version` 当前为 `1`，主要字段如下：

- `source`：绝对路径、格式、采样率、样本数、通道和归档规模；
- `validation`：本地预检以及 DSL 的 gx inspect/validate 结果；
- `request`：实际通道、窗口和事件明细路径；
- `work_plan`：扫描通道数、估算输入字节和生效的资源限制；
- `measurements[]`：每个通道的边沿、电平覆盖、完整脉宽、周期和极值；
- `warnings`：边界、精度和不可用指标；
- `runtime`：实际分析耗时；
- `event_detail`：仅在显式生成 JSONL 时出现，包含路径、数量、字节数和 SHA-256。

## 下游脚本消费完整事件

`event_detail` 包含 `file`（绝对路径）、`format`（`jsonl`）、`count`、`bytes` 和 `sha256`。成功发布的事件文件覆盖 `request.window` 中全部已选通道；`measurements[].edges.first/last` 只是有限样例，不能替代完整事件。

每行是一个边沿：

```json
{"channel":3,"sample":1050,"time_seconds":0.000042,"edge":"rising","new_level":1}
```

消费者先核对版本、状态、文件大小、SHA-256、计数和通道，再重建时序。`sample` 为权威位置，`time_seconds` 是按 `source.samplerate_hz` 换算的派生值。窗口为 `[start_sample, end_sample)`。

事件仅保证单通道 sample 递增，不保证全局时间排序：DSL 可按通道成块输出，CSV 可按时间交错。需要多通道关系时应流式归并或使用有界临时存储，同 sample 的边沿不能由文件行序推断先后。

`measurements[].initial_level` 是重建窗口的起始状态，`final_level` 是窗口末端之前的电平。窗口首点恰有实测边沿时，DSL 的初始状态可已包含该转换，CSV 的初始状态可为转换前电平；消费者先应用首点事件再开始累积时长，允许该事件的 `new_level` 与 `initial_level` 相同。首点之外仍须按电平切换校验。首尾未观察到完整起止边沿的区间属截断区间。

DSL 的 `physical_id` 是物理通道编号；CSV 的 `physical_id` 是信号列的零起始索引，原名称在 `name` 中保留。下游映射应使用本次结果中的 ID，不根据名称推定原 DSL 编号。沿用 `warnings` 中的采样边界限制，尤其是 CSV 尾部样本数来源。

## 错误和采集结果

失败输出不创建结果文件，stdout 返回：

```json
{
  "status": "error",
  "error": {
    "stage": "container_preflight",
    "code": "DSL_BLOCK_SIZE_MISMATCH",
    "message": "...",
    "retryable": false,
    "details": {}
  }
}
```

自动化必须以 `code` 分类。`message` 用于人类阅读，可能改写。

`acquire` 成功时不创建分析结果 JSON，只在 stdout 返回紧凑的采集结果：

```json
{
  "status": "success",
  "capture_file": "/absolute/capture.dsl",
  "samplerate_hz": 25000000,
  "requested_samples": 65536,
  "actual_samples": 65536,
  "channels": [4, 7],
  "trigger_position": 0
}
```

字段不可由底层工具确认时可以为 `null`；`capture_file` 是后续 `inspect` 或 `analyze` 的输入。
