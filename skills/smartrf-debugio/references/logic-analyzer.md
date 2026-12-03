# 通用波形输入与分析接口

## 与 logic-analyzer 协作

使用已安装的 `logic-analyzer` skill 取得脚本路径和当前规则。它负责设备控制、文件预检、DSL/CSV 解析和基础统计；DebugIO 工具不导入其内部模块，也不含硬件控制后备路径。

已有受支持波形时，在 `logic-analyzer` 目录执行，或使用其脚本的绝对路径：

```bash
python3 scripts/waveform_tool.py preflight /absolute/capture.dsl
python3 scripts/waveform_tool.py analyze /absolute/capture.dsl \
  --output /absolute/waveform.json \
  --events-output /absolute/events.jsonl
```

DSView transition CSV 使用相同的 `analyze` 参数。需要通道子集或 sample window 时使用该工具的筛选参数；仅使用的窗口不能代表整段采集全过程。所有输出使用新的绝对路径并保留原始波形。

用户要求新采集时，由模型遵循 `logic-analyzer` 的 `acquire` 流程取得 `.dsl`，随后运行上面的分析。采样参数按目标观察窗口和设备能力决定，本 skill 不提供固定设备号、采样率或主机动态库配置。开始与结束提示在对话中给出，不能仅依靠 CLI 输出。

## 输入契约

`debugio_tool.py` 接收成功的 `logic-analyzer` schema v1 结果 JSON。所需信息包括：

| 字段 | 用途 |
| --- | --- |
| `schema_version`、`status` | 确认可消费的结果版本与完成状态 |
| `source` | 来源格式、采样率、采样点数和通道 |
| `request.window` | 本次实际分析的 `[start_sample, end_sample)` 范围 |
| `measurements[]` | 通道 ID、初始/结束电平、边沿数量及基础统计 |
| `event_detail` | 完整 JSONL 的 `file`、`format`、`count`、`bytes`、`sha256` |
| `warnings`、`validation` | 上游检查与采样边界限制 |

`event_detail` 是所选通道和窗口内的全部边沿，不是 `edges.first/last` 的样例拼接。工具校验文件字节数、摘要、事件计数、通道、单通道时间顺序与电平一致性后才分析；摘要用于检测文件错配或变更，不证明来源可信。

每个事件形如：

```json
{"channel":3,"sample":1050,"time_seconds":0.000042,"edge":"rising","new_level":1}
```

`sample` 与采样率是时间计算依据，浮点秒值只是派生信息。事件只保证各通道内递增，不保证全局时间有序。DSL 输出可按通道成块排列，CSV 输出可交错；工具以有界临时存储整理后合并，同 sample 的跨通道边沿作为同时观测处理。

`initial_level` 是重建窗口的起始状态。窗口首点恰有实测边沿时，DSL 可记录转换后状态，CSV 可记录转换前状态；先应用首点事件再累积时长，该首事件的 `new_level` 可以等于 `initial_level`。未观察到起点或终点的高电平区间属于截断事务，不进入完整持续时间统计。

DSL 的通道 ID 是物理编号；CSV 的 ID 是信号列的零起始索引。映射以本次 `measurements[].physical_id` 为准，不依据名称推定原始物理编号。单次结果内的通道共享采样时钟；不同采集文件未经同步校准不能直接计算对端延迟。

## 可选映射

```json
{
  "devices": [
    {"id":"A","signals":{"TXEN":0,"RXEN":1,"SYNC_WIN":2,"SYNC_PUL":3}},
    {"id":"B","signals":{"RXEN":5,"SYNC_PUL":null}}
  ]
}
```

角色名称固定为 `TXEN`、`RXEN`、`SYNC_WIN`、`SYNC_PUL`。整数锁定本次结果中的通道；`null` 表示明确未采集该设备的该信号；省略角色允许自动推断。不能给两个设备或角色重复分配同一通道。未提供映射时自动生成分组候选；映射是用户输入依据，不是算法识别准确率的证明。

## 命令与结果

```bash
python3 scripts/debugio_tool.py analyze \
  --waveform-result /absolute/waveform.json \
  --mapping /absolute/mapping.json \
  --output /absolute/debugio.json
```

省略 `--mapping` 即启用完整自动推断。stdout 返回 `schema_version`、`status`、`interpretation_status`、`hardware_timing_validation`、`result_file`、设备数 `devices`、候选数 `candidates` 和边沿数 `events`。结果写到 `--output`，拒绝覆盖已有文件；目标父目录必须存在。

结果 JSON 的 `schema_version` 为 `1`：

| 字段 | 含义 |
| --- | --- |
| `interpretation_status` | 成功结果固定为 `pending_user_confirmation`；完成自主判定后仍须在会话中请求确认，即使映射由用户提供，也不表示新的过程结论已确认 |
| `hardware_timing_validation` | 固定为 `not_performed`；工具不接收硬件配置，未核对 RX/TX rampup、`rxtov_us`、空口时长或接收窗口对完整 syncword 的覆盖；会话核对须另行说明证据范围 |
| `source` | 上游结果路径、事件 SHA-256、采样率，以及保留的 `waveform_source` 和 `validation` |
| `coverage` | `start_sample`、`end_sample`、`events` 和窗口扫描 `complete` |
| `parameters` | `ruleset_version`、active-high、设备上限、按采样率换算的窄脉冲/关闭容差及本次启发式阈值；`scores_are_probabilities=false` |
| `channels[]` | 高电平占比、完整/边界区间数、完整高脉宽 `high_width`、上升沿周期 `rising_period` |
| `devices[]` | 分组 ID、`signals`、关系 `evidence`、`transactions`、`phases` 和分组警告 |
| `candidates[]` | 仍有竞争力的整体角色/设备组合；有锚点时先按 `receive_anchors` 比较完整三联数，再按 `score` 比较；没有角色锚点的交替活动候选可没有此字段 |
| `peer_links[]` | 设备间候选对应、匹配/歧义/无对应计数、`peer_tx_to_sync` 统计和有限样例 |
| `unassigned_channels` | 未得到确定归属的通道 ID |
| `warnings` | 上游采样边界警告和全局解释限制 |

`devices[].signals` 的每个角色包含 `channel`、`status`、`candidates`。`transactions.counts` 给出 `tx`、`rx`、`sync_observed`、`no_sync_observed`、`timeout_candidate`、`ambiguous_rx` 和 `boundary`。这些计数不全是互斥分类：`rx` 包括歧义 RX，超时候选也是无同步标记 RX。`examples` 是有限事务样例，`examples_truncated` 说明是否省略其他明细；`metrics` 为各时长的 count、min、max、mean、总体 stddev，均同时给出 sample 和 second 单位，没有百分位数。

`evidence.conflicts` 保留同设备 TX/RX 重叠、窗口不在 RX 内、标记不在 RX 或窗口内的计数和有限 sample 范围样例。`warnings` 同时提示冲突，用户映射保持不变。`phases` 给出证据达到门槛后的阶段范围，不代表精确的协议状态转换时间。先核对这些限制，再解释事务和 `peer_links`；读取目标片段即可，不必把整个结果放入上下文。

自动三联的 `evidence.complete_sync_cycles` 记录不同 RX 中完整且无歧义的窗口/标记周期数；`support` 为 `repeated` 或 `single_cycle`，后者只有一次完整周期支撑，角色仍是推断。`marker_ratio` 为有效周期数除以完整标记数，`window_sync_ratio` 为有效周期数除以完整窗口数。`preparation_mean_samples`、`preparation_spread_samples` 和 `stable_preparation` 描述本设备观测 RX rampup，不证明符合配置。`hardware-v3` 不再输出旧版的 `peer_preparation_delta_samples`，不使用两端延迟相近来决定归属。`peer_sync_during_tx` 仅是设备间的弱排序证据，不是 syncword 对齐、物理身份或包身份确认。角色有歧义时，设备的 `evidence` 是代表性候选的证据，不代表所有候选都共享这些值。

资源参数和默认值：

| 参数 | 默认值 |
| --- | ---: |
| `--max-seconds` | 120 秒 |
| `--max-input-bytes` | 1073741824（1 GiB，结果清单与事件文件合计） |
| `--max-events` | 10000000 |
| `--max-temp-bytes` | 268435456（256 MiB） |
| `--max-result-bytes` | 8388608（8 MiB） |
| `--examples` | 每台设备事务、每类冲突和每条对端关系各至多 20 条样例，最大 1000 |

最多输入 16 个通道、推断两台设备；候选搜索也有固定上限。上游结果 JSON 最大 8 MiB，映射 JSON 最大 64 KiB，单条事件行最大 64 KiB。参数以 `analyze --help` 为准。超限返回结构化错误，不把部分扫描发布为完整成功结果。缩小分析窗口后必须在结论中说明覆盖范围；增加预算不能提高语义置信度。

成功只说明计算完成。未知或歧义结果仍是有效分析，不能据此声称所有通道均被识别。失败 stdout 为 `{"schema_version":1,"status":"error","error":{"code":"...","stage":"...","message":"..."}}`，退出码为 2，不发布部分结果。按 `error.code` 与 `error.stage` 处理文件、参数或资源问题，不匹配英文 message；`CANDIDATE_LIMIT` 可通过映射或减少通道解除，不能用低置信度猜测替代。
