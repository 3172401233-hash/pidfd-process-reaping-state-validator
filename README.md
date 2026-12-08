# pidfd-process-reaping-state-validator

用于推演和校验 `pidfd`、PID 重用、`waitid` 竞争、信号误投、fd 泄漏与孤儿进程回收顺序的**纯 Python 状态机模拟器**。实现目标兼容 Python 3.8.2，仅使用标准库。

> **重要：本项目不管理真实进程。**
>
> 它不会调用 `fork`、`waitid`、`pidfd_open`、`kill`、`close` 等操作系统接口，不会创建、信号、回收或关闭任何真实进程/文件描述符。所有 `Spawn`、`Exit`、`WaitidByPid`、`WaitidByPidfd`、`SendSignal`、`Restart`、`CloseFd` 都只是调用方提供的事件记录；程序只对事件序列做确定性状态推演，用于验证 supervisor / init / 回收线程的逻辑是否安全。

## 解决的问题

内核中的 pidfd 绑定到一个具体进程实例，可以近似用 `(pid, start_time)` 标识；裸 PID 则可能在旧进程被回收后被新进程重用。典型错误链路是：

1. 父进程为子进程 A 持有 `pidfd=3`，A 的 PID 为 `100`、启动时间为 `1000`。
2. A 退出并被回收，PID `100` 被释放。
3. 新进程 B 重用 PID `100`，启动时间为 `2000`，父进程又持有 `pidfd=4`。
4. 有缺陷的回收路径仍用旧 PID `100` 和旧启动时间 `1000` 调用 `waitid(P_PID, 100)`，于是命中 B：
   - B 已是僵尸时，会发生 `reaped_wrong_process`（错误回收）；
   - B 仍在运行时，调用会阻塞在错误的重用进程上，记录为 `would_block_on_reused_pid`。
5. 另一个子进程退出或被回收后，其 pidfd 没有执行 `CloseFd`，最终分类为 `LEAKED`。

还有一类同样危险的描述符层面的重用：pidfd **编号** 在 `close` 之后会被内核重新分配。若旧实例 A 的 `pidfd=3` 被关闭、编号 `3` 又被新实例 B 打开，一条迟到的、仍携带编号 `3` 的回收/关闭事件就可能静默作用到 B。模拟器通过在 `WaitidByPidfd`/`CloseFd` 上携带可选的实例身份 `(pid, start_time)` 来识别这种错配，记为 `wrong_process_binding`，并拒绝让该事件触碰新实例，从而既不错杀也不错收 B。

需要强调：当一个 pidfd 编号已被新实例重新打开时，**不带身份字段**的事件在数学上无法区分“新句柄自己的合法操作”和“旧句柄的迟到事件”——两者看到的编号完全相同。因此要彻底消除错绑，生产路径必须在每次 pidfd 操作时带上 `(pid, start_time)` 身份令牌；模拟器对带令牌的错配一律拦截并计数，对无令牌事件维持既有内核语义（按当前打开的句柄解析），不会臆造归属。

## 安装与运行

无需安装依赖，在仓库根目录执行：

```sh
python3 -m unittest discover -s tests -v
python3 -m pidfd_validator
python3 -m pidfd_validator --json
python3 -m pidfd_validator --input examples/pid_reuse_scenario.json
python3 -m pidfd_validator --input examples/pid_reuse_scenario.json --json
cat examples/pid_reuse_scenario.json | python3 -m pidfd_validator --input - --json
python3 -m pidfd_validator --stress
```

在 Python 3.8.2 环境中可将 `python3` 替换为 `python3.8`。`--stress` 会驱动持续 churn 与多次 supervisor 重启，输出延迟百分位、工作负载常驻内存和违规计数，可用 `--cycles`、`--restarts` 调整规模、`--json` 输出机器可读结果。

当前实现仅使用标准库和 Python 3.8 兼容语法；53 个 unittest 覆盖正确性、加载、CLI、回收不变量和性能/内存预算。

## 事件输入

所有事件均为 frozen dataclass，定义在 `pidfd_validator/events.py`：

| 事件 | 字段 | 语义 |
| --- | --- | --- |
| `Spawn` | `pidfd, pid, start_time` | 父进程创建子进程并持有对应 pidfd |
| `Exit` | `pid, start_time, exit_status=None, exit_signal=None` | 指定唯一进程实例退出，成为僵尸 |
| `WaitidByPid` | `pid, intended_start_time=None` | 有缺陷的裸 PID `waitid` 路径 |
| `WaitidByPidfd` | `pidfd, pid=None, start_time=None` | 安全的 pidfd `waitid` 路径；可选身份用于拒绝错绑 |
| `SendSignal` | `pid, sig, intended_start_time=None` | 按裸 PID 发送信号 |
| `Restart` | `old_pidfd, new_pidfd, new_pid, new_start_time` | supervisor 重启服务，关闭旧 fd 并登记新实例 |
| `CloseFd` | `pidfd, pid=None, start_time=None` | 关闭一个 pidfd 记录；带身份时拒绝错绑 |

事件顺序就是竞争顺序；模拟器每处理一个事件推进一个逻辑时钟 `clock`。

除直接构造上述 dataclass 外，`pidfd_validator.loader` 还支持数据驱动输入：

- JSON 数组：`[{"type": "spawn", ...}, ...]`
- 包装对象：`{"events": [...]}`
- JSONL：每行一个事件对象，空行和以 `#` 开头的注释行会被忽略
- CLI：`python3 -m pidfd_validator --input events.json`，或 `--input -` 读取标准输入

事件类型同时接受类名、snake_case 和常见别名，例如 `Spawn`/`spawn`、`waitid_by_pid`、`waitid_by_pidfd`、`send_signal`、`close_pidfd`；字段别名包括 `fd`、`start`、`status`、`signal`、`old_fd` 和 `new_fd`。无法识别的事件或缺少必填字段会抛出 `ValueError`。

## 快速示例

```python
from pidfd_validator import (
    Simulator,
    Spawn,
    Exit,
    WaitidByPid,
)

report = Simulator().run([
    Spawn(pidfd=3, pid=100, start_time=1000),
    Exit(pid=100, start_time=1000, exit_status=0),
    WaitidByPid(pid=100, intended_start_time=1000),  # 正确回收 A，释放 PID 100

    Spawn(pidfd=4, pid=100, start_time=2000),       # B 重用 PID 100
    Exit(pid=100, start_time=2000, exit_status=1),
    WaitidByPid(pid=100, intended_start_time=1000),  # 旧身份命中 B
]).analyze()

assert report.erroneous_reaps[0].kind == "reaped_wrong_process"
assert report.erroneous_reaps[0].actual_start_time == 2000
assert report.erroneous_reaps[0].actual_generation == 1
```

也可以使用便捷函数：

```python
from pidfd_validator import analyze_events

report = analyze_events(events)
payload = report.to_dict()  # JSON-friendly
```

## 状态分类

每个 fd 记录都会关联到唯一进程实例 `(pid, start_time, generation)`：

| 进程状态 | fd 状态 | `ReclaimableState` | 含义 |
| --- | --- | --- | --- |
| `RUNNING` | 打开或已关闭 | `LIVE` | 进程仍运行，当前没有可回收对象 |
| `ZOMBIE` | `OPEN` | `RECLAIMABLE` | 可通过该 pidfd 安全 `waitid` 回收 |
| `ZOMBIE` | `CLOSED` | `ORPHANED` | 安全 fd 已丢失，僵尸由 init/subreaper 兜底 |
| `REAPED` | `OPEN` | `LEAKED` | 进程已回收但 pidfd 未关闭，发生 fd 泄漏 |
| `REAPED` | `CLOSED` | `RECLAIMED` | 回收和关闭均完成 |

`generation` 表示同一个数字 PID 的第几代实例：第一次使用为 `0`，之后每次合法重用递增。

## 报告输出

`Simulator(...).analyze()` 返回 `AnalysisReport`：

- `fd_reports`：每个 fd 记录对应的 `pid`、`start_time`、`generation`、fd 状态和可回收状态；同一数字 fd 关闭后被新记录复用时会保留多条历史记录。
- `erroneous_reaps`：裸 PID `waitid` 的错误回收或阻塞风险，字段包括逻辑时刻、旧启动时间、实际命中实例和类型。
- `misdirected_signals`：通过已重用 PID 发出且命中错误代际的信号。
- `wrong_process_bindings`：pidfd 编号被重新打开后，携带旧实例身份的迟到事件；包含陈旧记录与当前记录各自的 `(pid, start_time)`，该事件被拒绝而不会作用到新实例。
- `leaked_fds`：进程已退出/回收但仍打开的 pidfd 编号。
- `orphaned_pids`：fd 在僵尸被回收前关闭、当前等待 init/subreaper 处理的 PID。
- `errors`：非法或不可能的事件，例如重复退出、退出已回收进程、PID 仍被僵尸占用时重用、对已关闭 fd 操作、回收后再次 `waitid`。
- `recovery_order`：确定性恢复步骤，每项包含 `order`、`action`、`pidfd`、`pid`、`start_time`、`generation` 和原因。
- `instance_verdicts`：每个唯一进程实例 `(pid, start_time)` **有且仅有一个**回收结论（`live`/`reclaimable`/`reclaimed`/`leaked`/`orphaned`），从结构上保证一个实例不会对应两个回收结果。
- `violations`：三类必须为零的失败计数汇总——`wrong_process_bindings`、`erroneous_reaps`、`fd_leaks`，以及它们的 `total`。

错误事件通常写入 `report.errors` 而不是中断回放；未知事件类型会抛出 `TypeError`。

## 三个“必须为零”的不变量

在持续制造进程 churn 并多次重启 supervisor 的场景下，工具会校验：

1. **错误进程归属为零**：陈旧 pidfd 编号或裸 PID 命中到其他实例时，分别计入 `wrong_process_bindings` / `erroneous_reaps`，安全的 pidfd+身份路径免疫 PID 与 fd 编号重用。
2. **错误 reap 为零**：每个实例只被回收一次，回收结论唯一；重复 `waitid` 进入 `errors` 而不会二次回收。
3. **fd 泄漏为零**：已回收进程仍打开的句柄计入 `fd_leaks` 并出现在恢复计划中。

恢复动作只包含 `reap_via_pidfd`（经 pidfd 等待并取得退出状态）、随后 `close_fd`，以及对孤儿僵尸的 `await_init`；计划中不存在任何 `kill`/`signal`/`terminate`，因此资源清理不依赖错杀仍在运行的进程。

## 性能与内存

回放与核对均为事件数的线性复杂度：代际计数、PID 持有者、按进程的 fd 记录索引都用 O(1) 字典维护，避免了旧实现中每次 spawn 全表扫描导致的 O(n²) 开销。`python -m pidfd_validator --stress --json` 会给出：

- `apply_p99_ms`：固定事件窗口的增量处理延迟；
- `analyze_p99_ms`：在稳态快照上单次状态核对的 P99；
- `workload_rss_mib`：隔离子进程中工作负载相对启动基线的常驻内存增量；
- `violations`：三个零容忍计数。

在一台无争用的参考机器上，数千实例规模的稳态核对 P99 远低于 50 ms，工作负载常驻内存增量在数十 MiB 内（远低于 64 MiB 预算）；共享 CI 上的绝对毫秒数会随调度噪声上浮，因此仓库内的预算测试采用带余量的阈值，并以线性扩展和零违规作为硬性断言。

## 恢复顺序

恢复计划按以下顺序生成，保证依赖关系和确定性：

1. 对所有 `RECLAIMABLE` fd，按僵尸退出逻辑时刻、PID、fd 排序；先输出 `reap_via_pidfd`，再输出同一 fd 的 `close_fd`。
2. 对所有 `LEAKED` fd，按 pidfd 排序输出 `close_fd`。
3. 对所有 `ORPHANED` 进程，按退出时刻和 PID 排序输出 `await_init`；该步骤没有 pidfd，建议由 init/subreaper 回收。

例如包含一个可安全回收僵尸、一个已回收但泄漏的 fd 和一个孤儿僵尸时，动作序列为：

```text
reap_via_pidfd(pidfd=3)
close_fd(pidfd=3)
close_fd(pidfd=4)
await_init(pid=300)
```

## 测试覆盖

- `tests/test_pid_reuse.py`：PID 重用后错误回收、pidfd 路径免疫、泄漏 fd、可回收僵尸、孤儿、非法重用、重复进程身份、误投信号、已回收后的 `waitid`、恢复排序和 fd 号复用。
- `tests/test_exit_race.py`：退出前 `waitid` 阻塞、重试与 PID 重用竞争、重用僵尸的快速退出竞争、重复退出/退出已回收进程、关闭后 `pidfd` 操作、`Restart` 后合法/非法 PID 重用。
- `tests/test_cli.py`：人类可读演示、`--json` 输出和报告序列化。
- `tests/test_loader.py`：JSON 数组、包装对象、字段别名、JSONL/注释、非法输入、示例文件和 stdin CLI 输入。
- `tests/test_reclaim_invariants.py`：错绑拦截、实例级唯一回收结论、reap-once、fd 泄漏、无错杀恢复，以及 churn/重启下的三个零违规。
- `tests/test_stress_budget.py`：大规模零违规、线性扩展和延迟/内存预算护栏。

运行：

```sh
python3 -m unittest discover -s tests -v
```

## 目录结构

```text
pidfd_validator/
  __init__.py      # 公共 API
  events.py         # 输入事件
  model.py          # 进程实例、fd 记录和状态枚举
  report.py         # 分析报告与 JSON 序列化
  simulator.py     # 事件回放、PID 代际解析、分类和恢复计划
  cli.py            # 演示报告与 --json
  loader.py         # JSON/JSONL 事件加载与字段别名
  stress.py         # churn/重启压力场景与延迟、内存测量
  __main__.py       # python -m pidfd_validator
tests/
  test_pid_reuse.py
  test_exit_race.py
  test_cli.py
  test_loader.py
  test_reclaim_invariants.py
  test_stress_budget.py
examples/
  pid_reuse_scenario.json
  fd_rebind_scenario.json
README.md
```

## 边界说明

本仓库是状态验证工具，不是进程管理器，也不模拟真实内核调度时序。它按输入事件的顺序判断竞争结果；真实系统中还需要结合 `pidfd_getfd`、`pidfd_send_signal`、`waitid` 的具体 flags、进程命名空间、subreaper 关系和权限模型。生产代码应优先使用 pidfd 上的 `waitid`/`pidfd_send_signal`，避免保存裸 PID 作为长期进程身份。
