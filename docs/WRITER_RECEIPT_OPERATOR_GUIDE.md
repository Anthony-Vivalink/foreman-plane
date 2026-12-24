# Operator 迁移指南：Writer Receipt 与 `foreman-plane write`（R30-FIX）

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
| **B. 写进 stage，由 plane 发布**（普通交付物的首选） | 写到 `$FOREMAN_ATTEMPT_DIR/_stage/<绝对路径去掉开头 / >`（相对路径则写当前工作目录，即 attempt 隔离区） | 走 plane 正常 stage → 验收 → 发布；无需 writer receipt，可回滚 | 非 `danger-full-access` 卡；执行体/工具链无法改用的普通文件产出 |
| **C. 裸 `cp` 直写 final** | 普通 `cp`、脚本里直接 `open(final, "w")` | `unattributed` → 整批 refused（fail-closed） | **不要用于已声明的 final** |

### 选择建议

1. 如果你的卡是 `danger-full-access` 且必须把报告写到真实 final（如 outbox 报告）、
   同步代码仓库目录或 venv 目录：用 **路径 A**，把原来的 `cp` / `cp -r` 换成
   `foreman-plane write`。
2. 如果你的产出是普通文件、不必须落 final：用 **路径 B** 写 stage（卡面里
   plane 会把 final 改写成 stage 路径；或自行写到
   `<attempt_dir>/_stage/<final 去掉首斜杠>`）。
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
- 清理字节码缓存 `__pycache__` 不影响受管清单（`__pycache__` 不在受管范围），
  如需清缓存可在写完后单独 `rm -rf <dst>/__pycache__`。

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
  (b) 孙进程用了默认 `subprocess.run` 没带 `pass_fds`。
  修复：在执行体 shell 中直接调用，或给孙进程传 `pass_fds`。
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
