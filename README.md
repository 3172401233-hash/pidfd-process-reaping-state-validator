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

## 安装与运行

无需安装依赖，在仓库根目录执行：

```sh
python3 -m unittest discover -s tests -v
python3 -m pidfd_validator
python3 -m pidfd_validator --json
```

在 Python 3.8.2 环境中可将 `python3` 替换为 `python3.8`。

当前实现仅使用标准库和 Python 3.8 兼容语法；26 个 unittest 已分别在系统 Python 3.14 与便携 CPython 3.8.2 下运行通过。

## 事件输入

所有事件均为 frozen dataclass，定义在 `pidfd_validator/events.py`：

| 事件 | 字段 | 语义 |
| --- | --- | --- |
| `Spawn` | `pidfd, pid, start_time` | 父进程创建子进程并持有对应 pidfd |
| `Exit` | `pid, start_time, exit_status=None, exit_signal=None` | 指定唯一进程实例退出，成为僵尸 |
| `WaitidByPid` | `pid, intended_start_time=None` | 有缺陷的裸 PID `waitid` 路径 |
| `WaitidByPidfd` | `pidfd` | 安全的 pidfd `waitid` 路径 |
| `SendSignal` | `pid, sig, intended_start_time=None` | 按裸 PID 发送信号 |
| `Restart` | `old_pidfd, new_pidfd, new_pid, new_start_time` | supervisor 重启服务，关闭旧 fd 并登记新实例 |
| `CloseFd` | `pidfd` | 关闭一个 pidfd 记录 |

事件顺序就是竞争顺序；模拟器每处理一个事件推进一个逻辑时钟 `clock`。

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
- `leaked_fds`：进程已退出/回收但仍打开的 pidfd 编号。
- `orphaned_pids`：fd 在僵尸被回收前关闭、当前等待 init/subreaper 处理的 PID。
- `errors`：非法或不可能的事件，例如重复退出、退出已回收进程、PID 仍被僵尸占用时重用、对已关闭 fd 操作、回收后再次 `waitid`。
- `recovery_order`：确定性恢复步骤，每项包含 `order`、`action`、`pidfd`、`pid`、`start_time`、`generation` 和原因。

错误事件通常写入 `report.errors` 而不是中断回放；未知事件类型会抛出 `TypeError`。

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
  __main__.py       # python -m pidfd_validator
tests/
  test_pid_reuse.py
  test_exit_race.py
  test_cli.py
README.md
```

## 边界说明

本仓库是状态验证工具，不是进程管理器，也不模拟真实内核调度时序。它按输入事件的顺序判断竞争结果；真实系统中还需要结合 `pidfd_getfd`、`pidfd_send_signal`、`waitid` 的具体 flags、进程命名空间、subreaper 关系和权限模型。生产代码应优先使用 pidfd 上的 `waitid`/`pidfd_send_signal`，避免保存裸 PID 作为长期进程身份。
