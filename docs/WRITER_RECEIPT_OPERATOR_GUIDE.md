# Operator 迁移指南：Writer Receipt、`foreman-plane write` 与 stage 兜底（R30-FIX / R31-FIX / R32-FIX 增补）

> R32-FIX 增补摘要：修正 `__pycache__` 口径（`__pycache__` 属非受管文件，`is_managed_rel` 已排除，
> 同步后存在属正常现状，不影响清单、publish 与归属，不再声称「同步后不存在」）；`write tree`
> 新增写前收据预算预扫描（超预算在动目标前直接报 `oversized`）；`retry_of_op_ids` 落地资源级
> 上限（默认 `10**6`，超限 `receipt_state()` 仍返回 `UNKNOWN` 并暴露 `Ledger.resource_error_code`）。
>
> R31-FIX 增补摘要：`codebuddy` 执行体的 Bash 工具 shell 里 `FOREMAN_WRITE_RECEIPT_FD=3`
> 环境变量在、但 fd 3 被 codebuddy 起子 shell 时关闭（丢在 codebuddy CLI 内部，wrapper 改不了）。
> 这类执行体请**默认走 §7 路径 B（`foreman-plane stage-path`）**，不要退回裸 `cp` 直写 final。

适用读者：任务卡面/薄壳执行器（shell harness、外部 CLI agent、运维脚本）的编写与排障人员。

## 1. 为什么裸 `cp` 会被拒

R29（commit `ab25ba5`）撤销了「CLI 无写者收据时按四因子证据回退采纳」的旧逻辑。
现在，执行体对**已声明的 final 路径**的直写只有满足以下全部条件才会被归为
`authorized_direct_write`（作者已证、字节被采纳、可补偿）：

- 卡面显式声明了高危权限与可写路径（见 §3）；
- 目标字节/目录变更与采集到的窗口内身份（stat / sha256）一致；
- **持有本次调用私有收据 fd（`FOREMAN_WRITE_RECEIPT_FD`）的执行体通过 emitter
  写出了字节并留下了 writer receipt**。

普通的 `cp`、`shutil.copy`、`pathlib.Path.write_bytes()` 只把字节写进了文件，
**不会向收据 fd 写入任何收据**。这些变更因此落入 `unattributed`（silent 通道时
`reason = changed_in_execution_window_without_evidence`；若收据通道被写入非法 JSON
或超过 4 MiB 则为 `reason = writer_receipt_channel_invalid`）。`unattributed` 会进入
`conflicts` 并阻断整批提交：`commit_reason = unattributed_change`、`commit != published`、
`acceptance_ok` 被强制置 False，依赖方看不到已满足的 `done` 事件。

这正是 R29 复评 Major 1 记录的 T-20261224-9650 整批拒单原因：仓库目录靠 emitter
拿到了收据，而报告文件与 venv 目录用裸 `cp` 写、没有收据，连累了整批通过的任务。

R30-FIX **没有**重新打开无收据直写回退（默认仍然 fail-closed），而是提供一条
`cp` 级易用的 emitter CLI 工具，并明确三条交付路径的选择。

---

## 2. 三条交付路径怎么选

| 路径 | 怎么写 | 结果 | 适用场景 |
| --- | --- | --- | --- |
| **A. Emitter 直写 final**（推荐用于必须直写 final 的报告 / 仓库 / venv） | `foreman-plane write file` / `foreman-plane write tree` / `write_direct_bytes` / `write_direct_tree` | `authorized_direct_write`，`attribution_basis="writer_receipt"`，`writer_verified=True` | 卡面是 `scope=system` + `permission=danger-full-access` 且已声明该 final |
| **B. 写进 stage，由 plane 发布**（普通交付物首选；**工具 shell 无收据 fd 时的默认兜底**） | 写到 `foreman-plane stage-path <final>` 输出的路径（等价于 `$FOREMAN_ATTEMPT_DIR/_stage/<绝对路径去掉开头 / >`；相对路径写当前工作目录即 attempt 隔离区） | 走 plane 正常 stage → 验收 → 发布；无需 writer receipt，可回滚 | 非 `danger-full-access` 卡；**codebuddy 等工具 shell 拿不到收据 fd 的 `danger-full-access` 卡** |
| **C. 裸 `cp` 直写 final** | 普通 `cp`、脚本里直接 `open(final, "w")` | `unattributed` → 整批 refused（fail-closed） | **不要用于已声明的 final** |

### 选择建议

1. 先判断工具 shell 能否拿到收据 fd（一行命令即可判）：
   `python3 -c 'import os; os.fstat(int(os.environ.get("FOREMAN_WRITE_RECEIPT_FD","93")))'`。
   若 fd 打开 → 用 **路径 A**，把 `cp` / `cp -r` 换成 `foreman-plane write`。
   若报 `Bad file descriptor`（典型：codebuddy 的 Bash 工具 shell）→ **不要重试 emitter，也绝对不要裸 `cp` final**，
   直接用 **路径 B**（`foreman-plane stage-path <final>` 或卡面已改写好的 `_stage` 路径）。
2. 普通文件产出：用 **路径 B** 写 stage（卡面里 plane 会把 final 改写成 stage 路径；
   需要程序里计算时调 `foreman-plane stage-path <final>`，不要手写 `_stage` 前缀以免拼错）。
3. 不要为了「能用」在裸写后期待系统按 stage 字节相同来认领——R29 起这条回退
   已永久撤销，R30 也没有恢复。

---

## 3. 卡面声明与 `receipt_required` 的口径

### 3.1 能被 `authorized_direct_write` 接纳的卡面长这样

```text
【scope】system
【permission】danger-full-access
【id】T-YYYYMMDD-XXXX
【验收】/abs/path/to/report.md::contains=...
【可写路径】/abs/path/to/report.md
【可写路径】/abs/path/to/foreman_plane
干活……
```

缺一不可：
- `【scope】system` 与 `【permission】danger-full-access`（`permission_declared` 为真）；
- 目标路径本身出现在 `【可写路径】` 中（文件或目录）；
- 验收件与 live final 字节一致（`acceptance_sha256 == change.sha256`）。

### 3.2 关于 `receipt_required`（重要：不是豁免开关）

`receipt_required` **不是 foreman-plane 支持的卡面字段**，解析器不会读取它。
在卡面里写 `receipt_required=false` **不会**免除收据要求，也**不会**把无收据
直写从 `unattributed` 变成可提交。

R30-FIX 明确不提供「非交付物无收据直写豁免」。原因是：任何对 `danger-full-access`
直写的豁免都会重新打开 R28 Major 1 的冒名窗口（外部进程在窗口内写入 final，
plane 无法区分是不是执行体写的）。如果某个非交付物路径你不想为它配 emitter，
**请改走路径 B（stage）**，而不是尝试声明豁免字段。

---

## 4. 新工具 `foreman-plane write` 用法

它内置在已有的 `foreman_plane.cli:main` 中，因此：
- 源码树运行：`PYTHONPATH=<repo>/src python3 -m foreman_plane.cli write ...`
- 安装后的 console script：`foreman-plane write ...`（或别名 `gongtou write ...`，同步 venv 后可用）

它只做写文件/拷目录并写收据，**不会**初始化 `Dispatcher`、**不会**触碰 `FOREMAN_HOME`
的 ledger，支持 `--json` 输出机器可读摘要。

### 4.1 写单个文件（等价于 `cp SRC DST`）

```bash
# 从源文件复制到 final（自动创建父目录），并发出 1 条 writer receipt
foreman-plane write file /path/to/generated_report.md /abs/final/report.md

# 从标准输入写入 final
printf 'GOOD\n' | foreman-plane write file - /abs/final/report.md
```

### 4.2 同步目录（等价于 `cp -a SRC/. DST/`，但不删除 DST 多余文件）

```bash
# 把 SRC_DIR 下所有「受管文件」逐个用 write_direct_bytes 写到 DST_DIR
foreman-plane write tree /path/to/repo/src/foreman_plane /abs/path/to/venv/foreman_plane
```

目录同步语义（重要）：
- 只拷贝 `is_managed_rel(rel)` 为真的常规文件：自动跳过 `__pycache__/`
  目录、`.pyc` / `.pyo`、带 `.bak-` 的备份名以及符号链接。
- **只新增/覆盖，不删除目标目录里已有的文件**。这正好匹配 plane 对
  `dir_written` 的安全规则：一个目录要被收据证明为 `authorized_direct_write`，
  其所有**发生变化的受管文件**都必须有收据，且受管文件删除数 `removed` 必须为空。
- `__pycache__` 属非受管文件（`is_managed_rel` 已排除），不影响受管清单、发布校验与归属。
  **同步后目标目录里仍存在 `__pycache__` 是正常现状**（如生产 venv 包目录长期存在顶层
  `__pycache__/`），不要求也不承诺「同步后 `__pycache__` 不存在」；如需减少陈旧 `.pyc`
  干扰排障，可在写完后单独 `rm -rf <dst>/__pycache__`（可选清理，非门禁条件）。
- `write tree` 预扫描与 4 MiB 收据预算（R32-FIX 起）：CLI 先只扫描受管相对路径（不把文件
  字节一次性读入内存），按 `预估收据字节 ≈ 文件数 × 250B` 与 4 MiB 通道上限比较；预估超限
  时在读取文件内容、创建/改写目标目录、写收据 fd **之前**直接以退出码 1 报错：
  `write_direct_failed: oversized: write tree pre-scan ... destination left untouched ...`。
  看到该报错请分批调用 `write tree`，或改走 §7 路径 B（stage）整树交付。

### 4.3 Python 内调用

进程内（最简单，不涉及 fd 跨进程继承问题）：

```python
from foreman_plane.isolation import write_direct_bytes, write_direct_tree

write_direct_bytes("/abs/final/report.md", b"GOOD\n")
write_direct_tree("/abs/venv/foreman_plane", {"cli.py": b"...", "ledger.py": b"..."})
```

或者调用 CLI 入口：

```python
from foreman_plane.cli import main
raise SystemExit(main(["write", "file", src, dst]))
```

### 4.4 fd 继承规则（薄壳排障最常见坑）

`Runner` 通过 `subprocess.Popen(..., pass_fds=(write_receipt_fd,))` 把收据 fd
传给**直接子进程**（即执行体脚本本身），并设置环境变量
`FOREMAN_WRITE_RECEIPT_FD=<fd>`。

- **Shell 脚本里直接运行 `foreman-plane write ...`**：shell 的 fork/exec 默认保留
  可继承 fd，直接可用。
- **执行体是 Python，且它内部又用 `subprocess.run([...])` 起孙进程调用工具**：
  Python 的 `subprocess` 默认 `close_fds=True`，孙进程会**收不到 fd**（尽管
  环境变量还在）！必须显式 `pass_fds`：

```python
import os, subprocess, sys
fd = int(os.environ["FOREMAN_WRITE_RECEIPT_FD"])
subprocess.run(
    [sys.executable, "-m", "foreman_plane.cli", "write", "file", src, dst],
    check=True,
    pass_fds=(fd,),
    env={**os.environ, "PYTHONPATH": "<repo>/src"},  # 若孙进程未装包则加上
)
```

---

## 5. 报错长什么样、怎么排查

### 5.1 工具自身报错（在写任何目标字节之前就失败退出）

返回码为 `1`（`EXIT_ERROR`），stderr 形如：

```text
writer_receipt_fd_unavailable: FOREMAN_WRITE_RECEIPT_FD is not a writable inherited descriptor ([Errno 9] Bad file descriptor); destination left untouched. Run inside a foreman-plane execution body, or write into the attempt stage instead.
```

含义与处理：
- 环境变量未设置 → 你不在 plane 的执行体环境里运行；请改走 stage 或到执行体内运行。
- 环境变量有值但 fd 未打开（Errno 9 Bad file descriptor）→ 常见于：
  (a) 手工 `export` 了一个 fd 号但当前 shell 并没有继承该 fd；
  (b) 孙进程用了默认 `subprocess.run` 没带 `pass_fds`；
  (c) **codebuddy 的 Bash 工具 shell**：codebuddy 主进程和 `run_cli_agent.sh` wrapper 都持有 fd 3，
      但 codebuddy 起 `/bin/sh -c ...` 工具子进程时只传 stdio 0/1/2，关掉了 fd 3（见 §7，wrapper 侧无法修复）。
  对 (a)(b) 修复：在执行体 shell 中直接调用或给孙进程传 `pass_fds`。
  对 (c) 修复：**改走 §7 路径 B（`foreman-plane stage-path`）**，不要裸写 final。
- 该预检（`os.fstat(fd)` + `os.write(fd, b"")` 零字节写）保证：**fd 无效时目标文件
  一个字节都不会被改动**。

其他写失败（如源目录不存在、目标无权限、`unmanaged relative path`）stderr 以
`write_direct_failed: ...` 开头，返回码同样为 `1`。由于单个文件在写收据前
若发生 `_writer_receipt` 异常（例如目标是硬链接 `st_nlink != 1` 或写入中被替换
`writer displaced`），该文件不会留下收据 → 该变更最终仍会被 plane 判为
`unattributed`（fail-closed，不会误放）。

### 5.2 Plane 拒单时的分类与证据字段

在 dispatch 返回的 receipt 中查看 `change_classification`：

| 现象 | 含义 | 排查/修复 |
| --- | --- | --- |
| `class == "authorized_direct_write"`, `evidence.attribution_basis == "writer_receipt"`, `evidence.writer_verified == True` | 正常：有有效 writer receipt | 无需处理；审计字段已持久化到 `done.published_version.attribution` 和 authority sidecar，并绑定进 `commit_id` |
| `class == "unattributed"`, `reason == "changed_in_execution_window_without_evidence"` | 通道是 silent（或部分文件没发收据）：写文件时没走 emitter，或孙进程没继承 fd | 把 `cp` 换成 `foreman-plane write`；检查孙进程 `pass_fds` |
| `class == "unattributed"`, `reason == "writer_receipt_channel_invalid"` | 收据通道为 `malformed` 或 `oversized`：有人往 fd 写了非 JSON 行/坏字段，或整个调用收据总量 > 4 MiB | 不要向 `FOREMAN_WRITE_RECEIPT_FD` 打印调试日志；文件数特别多时改用 stage 或分批 attempt |
| `class == "external_conflict"` | 变更 stat 不在执行窗口内，属于外部改动 | 检查是否有外部进程/守护进程在改同一目标 |
| `commit_reason == "unattributed_change"`, `commit != "published"` | 上述 `unattributed` 进入 conflicts，整批被拒 | 修好收据来源或改走 stage 后重派 |

注意：`writer_verified=false` 和 `author` 不是 `"execution_body"` 的审计标注始终与
真实证据一致；`bytes_adopted`、`author_proven`、`compensatable` 三能力分离字段会随
归因记录持久化。

---

## 6. 协作式威胁模型（模型边界说明，与 R25 一致）

`write_direct_bytes` / `write_direct_tree`（以及包装它们的 `foreman-plane write`）
是**协作式**写者证明：

- 收据绑定的是「写者自己仍然打开的文件描述符的 `fstat` 身份」：`S_ISREG`、
  `st_nlink == 1`、`dev/ino/size/mtime_ns/ctime_ns` 与路径 `lstat` 一致，且
  收据前后两次身份检查一致、重算 sha256 等于预期字节。
- 它证明的是：**「持有本次调用私有 `FOREMAN_WRITE_RECEIPT_FD` 的进程（树）写入了
  这些字节」**，而不是「对机器上任意时刻任意写者的密码学归属」。
- 它**不防**：
  - 内核级或 root 级恶意执行器篡改内存、fd 或伪造系统调用结果；
  - 执行体主动把自己的私有 fd 转交/复用给外部进程（跨进程 fd 传递）；
  - 最后一次 receipt/stat 核验与后续发布/账本写入之间的非原子窗口（物理断电、
    远端文件系统异常、不守锁的外部写入者）。

这一模型边界自 R25 起就明确存在，R29 收紧无收据回退、R30 增加 emitter CLI 工具
都**没有扩大**该边界。运维上应保证：任务卡只授予完成工作所需的最小权限与最小
`【可写路径】` 集合；非必要直写的产出优先走 stage。

---

## 7. R31-FIX：codebuddy 工具 shell 丢 fd 的定位结论与 stage 默认兜底

### 7.1 丢在哪一环（内核 `/proc` 现场证据）

以 T-20261224-9654-a01 现场（`run_cli_agent.sh` → `codebuddy -p` → Bash 工具 shell）为例：

| 进程 | 角色 | `/proc/<pid>/fd/3` |
| --- | --- | --- |
| runner 进程（`foreman-plane dispatch` 的 Python） | 开 `TemporaryFile` 收据通道，`pass_fds` + `FOREMAN_WRITE_RECEIPT_FD=3` | 打开（dev=64513, ino=2268665） |
| `run_cli_agent.sh` 主 bash 与其 `( cd ... && "${ARGV[@]}" )` 子 shell | 纯 bash fork/exec 起 CLI，无 `exec 3>&-`、无 `close_fds` | 打开（同一 dev/ino） |
| `codebuddy` 主进程（ELF） | 继承并一直保留 fd 3 | 打开（同一 dev/ino） |
| codebuddy 的 Bash 工具 shell（`/bin/sh -c ...`） | codebuddy 内部按子进程 stdio 0/1/2 启动，未映射 fd 3 | **关闭**（`os.fstat(3)` → `Errno 9`） |

结论：
- **丢在 codebuddy CLI 内部（我们改不了）**，不是 `run_cli_agent.sh` 或 Python `pass_fds` 丢的；R31 **不改 `run_cli_agent.sh`**。
- 环境变量 `FOREMAN_ATTEMPT_DIR` / `FOREMAN_ATTEMPT_ID` / `FOREMAN_WORKDIR` 在工具 shell 中**仍然存在且正确**（env 会传，只有非 stdio fd 被关）。
- 收据通道是一次 dispatch 私有的匿名临时文件；`FOREMAN_WRITE_RECEIPT_FD` 只是它的 fd 编号。工具 shell 拿不到这个 fd，就不能合法发射 writer receipt；R29 门槛下也不允许伪造或绕过。

只读诊断探针（不写收据 fd、不碰账本，任何工具 shell 可跑）：

```bash
python3 <repo>/scripts/check_receipt_fd_chain.py
# 或机器可读：python3 <repo>/scripts/check_receipt_fd_chain.py --json
```

输出包含当前进程 `fd_open`、`fstat_error`、各层祖先进程 `fd_open` 与首个关 fd 的位置，以及下一步提示。

### 7.2 `foreman-plane stage-path`：路径 B 地址解析小工具

当工具 shell 拿不到收据 fd 时，**默认走路径 B**：把交付物写进本 attempt 的 stage 副本，由 plane 在验收通过后原子发布到 final（无需 writer receipt，也不产生 `unattributed_change`）。

```bash
# 纯地址计算：打印 <attempt_dir>/_stage/<final 去掉首斜杠>，不碰 final、不读账本
foreman-plane stage-path /abs/path/to/final

# JSON 输出（推荐脚本里用）
foreman-plane stage-path /abs/path/to/final --json
# {"final": "...", "staged": "...", "attempt_dir": "..."}

# 顺手创建 stage 目标文件的父目录（只在 stage 内 mkdir，绝不碰 final）
foreman-plane stage-path /abs/path/to/final --mkdir-parents

# 未继承 FOREMAN_ATTEMPT_DIR 时可显式指定
foreman-plane stage-path /abs/path/to/final --attempt-dir /abs/attempt_dir
```

行为保证：
- `attempt_dir` 优先取 `--attempt-dir`，其次取环境变量 `FOREMAN_ATTEMPT_DIR`；两者都没有或不是绝对路径时返回退出码 1，stderr 打 `stage_path_error`，不写任何文件。
- 与 `isolation.staged_path_for` 同一函数计算：绝对路径映射到 `_stage/<abs>`；相对路径映射到 `<attempt_dir>/<relative>`（含 `..` 越界时落到 `_stage/escape/<hash>/` 防逃逸）。
- 它**不初始化 `Dispatcher`、不读 `FOREMAN_HOME` 账本、不需要收据 fd、绝不写 final**。
- 在源码仓库未同步 venv 前也可直接运行：
  `PYTHONPATH=<repo>/src python3 -m foreman_plane.cli stage-path <final> --json`。

### 7.3 卡面与执行体的标准 Path B 模板（照抄即可）

卡面【可写路径】照常写真实 final 路径（plane 的 `rewrite` 会自动把它们改写成 `_stage/...` 发给 agent），并补一句指引：

```text
【可写路径】/abs/path/to/repo_dir
【可写路径】/abs/path/to/venv/foreman_plane
【验收】/abs/path/to/report.md
本卡若工具 shell 无收据 fd（os.fstat 报 Bad file descriptor），所有交付物一律写到
foreman-plane stage-path <对应真实路径> 返回的 stage 路径（卡面中的 _stage 路径即为验收路径），
不要直写真实 final，不要裸 cp 到真实 final。完成后正常结束，由 plane 验收并发布 stage。
```

执行体 shell 写法：

```bash
# 报告
DST_REPORT=$(foreman-plane stage-path "$FINAL_REPORT")
mkdir -p "$(dirname "$DST_REPORT")"
# 生成报告到 "$DST_REPORT"

# 目录（例：同步 17 个包文件到 stage 的 venv 目录，绝不碰真实 venv）
# 注意：若该目录未 seed（untrusted），不能只拷顶层 *.py！必须先从开局快照/现物
# 拷入完整目录树（保留 _r26_backup/ 等其余受管文件与目录结构），再覆盖 17 个 .py。
DST_VENV=$(foreman-plane stage-path "$FINAL_VENV")
mkdir -p "$DST_VENV"
cp -a <本单 _control/snapshot 中对应的 venv 已验证目录>/. "$DST_VENV"/
cp <已测试仓库>/src/foreman_plane/*.py "$DST_VENV"/
# __pycache__ 非受管，可留可删；清理与否都不影响 publish 清单与归属：
# rm -rf "$DST_VENV/__pycache__"
```

### 7.4 目录目标处于 `untrusted`（前单 `unattributed_change`）时的 stage 发布规则

若上一单对某个目录 final 做过无收据裸写，该目录会在账本里被打上 `unattributed_change` 未证明标记，本单会出现两个现象：
1. `untrusted_targets` 包含该目录，plane **不向 `_stage` 预拷贝（seed）它**，所以开局 `_stage/...` 下看不到该目录——这是设计行为，不是环境损坏。
2. 本单**在 stage 里自产完整目录树**即可发布（`publish` 把 `staged` 中的文件视为本批自产，不要求 writer receipt），但有两条硬规则必须遵守，否则会被提交端门禁（`_validate_published_manifest`）整批拒掉或卡住：
   - **受管文件集合必须完整**：发布后 plane 校验 `现物受管文件集合 == stage 受管文件集合`（一个不多、一个不少）。由于 stage 发布只写文件、不删除现物多余受管文件，往 stage 放目录树时**必须包含该 final 现物（或 `_control/snapshot` 里已验证副本）的全部受管文件**（只排除 `__pycache__`、`*.pyc`、`*.pyo`、名字含 `.bak-` 的文件），不能偷懒只放改过的几个文件，否则现物多余文件会导致集合不等。
   - **权限位与缓存**：plane 的 `publish` 用临时文件替换写入（默认 umask 0644），**不会保留可执行位**，也不发布 `__pycache__`。因此 pytest、`git commit` 等需要在 stage 仓库副本里先做完再交给 plane；含 `.git` 的仓库目录在 commit 时建议加 `-c gc.auto=0` 防止自动打包清理松散对象造成 `.git` 受管文件集合变动。
3. 绝对不要为了「帮 plane 省一步」去直写真实 final（那只会再次制造新的 `unattributed_change` 未证明标记并再次拒单）。
4. 回归锁定（R32-FIX `tests/test_r32_stage_and_resource_limits.py`）：已用「untrusted 目录 + 真实 `.git` 松散对象 + 数百受管文件 + 大文件」跑通 `stage-path`（无收据 fd 孙进程）→ 自产完整树（含 `git -c gc.auto=0` 提交）→ publish 全链路；并用「stage 缺现物受管文件 + publish 只增写不删」与 `_validate_published_manifest` 直接单测锁定「集合不等必拒，绝不静默少发布」。

---

## 8. 已知边界与遗留项（如实说明）

1. **`write_direct_tree` 不删多余文件与 `removed` 非空不可证**（R30 已述，R31 未改代码）：
   - `write_direct_tree` 只新增/覆盖受管文件，不删除目标目录多余文件。若执行体改用其他方式删除了受管文件，`dir_written` 的 `removed` 非空，plane 对目录的 `author_proven` 判据要求 `removed` 为空，因此**含删除的目录直写无法靠 writer receipt 证明**，会落 `unattributed`。
   - 解决方式：涉及删除/重命名受管文件的目录交付**走路径 B（stage）**——在 stage 树里删好后整树提交给 plane，由 plane 的 stage 发布机制处理；不要在 final 上先删文件再指望收据证明。
2. **`retry_of_op_ids` 资源级上限与独立错误码（R32-FIX 已落地）**：
   - 常量集中在 `ledger.py`：`RETRY_OF_OP_IDS_RESOURCE_LIMIT = 10**6`、`LEDGER_RESOURCE_LIMIT_ERROR_CODE = "ledger_resource_limit"`；可在构造时配置：`Ledger(path, retry_of_op_ids_limit=...)`（`_valid_receipt` 仍只做元素类型校验，保留 R29「格式不设固定长度上限」语义）。
   - 任一收据行的 `retry_of_op_ids` 长度 **严格大于** 上限时，`_load_receipts` 在逐项扫描前拒绝并返回 `([], ReceiptState.UNKNOWN)`：`receipt_state()` 仍为 `UNKNOWN`、`DecisionSnapshot.source_proven` 为 `False`、runner 租约/提交准入仍按 `UNKNOWN` 判 `unknown_state` 拒单、写前意图 `_store_receipt` 同样拒绝写入（全链路 fail-closed，未新增任何绕过 `UNKNOWN` 判据的枚举值）。
   - 诊断字段：`Ledger.resource_error_code == "ledger_resource_limit"`，`Ledger.resource_error_reason` 记录实际长度、上限、行下标与 `op_id`（`DecisionSnapshot` 同步镜像这两个只读字段）；表恢复正常后下次读取自动清回 `None`。超限拒单与未超限正常路径测试见 `tests/test_r32_stage_and_resource_limits.py`。
3. **`foreman-plane stage-path` 的信任边界**：它与路径 B 本身一样是治理层协作协议的一部分，只负责算准隔离区路径、避免手写 `_stage` 路径出错，不会替代 plane 在 commit 阶段的验收、窗口检查与清单核验。
