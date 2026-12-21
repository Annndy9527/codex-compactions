# Codex 会话统计

**[下载 Windows x64 免安装版（ZIP）](https://github.com/Annndy9527/codex-compactions/releases/latest/download/CodexCompactions-Windows-x64.zip)** · [最新 Release 和校验文件](https://github.com/Annndy9527/codex-compactions/releases/latest) · [历史版本](https://github.com/Annndy9527/codex-compactions/releases)

这是一个 Windows 托盘工具。打开面板就能看到最近的 Codex 主会话、每个会话的累计 Token、上下文压缩次数和上次压缩时间。数据取自本地，工具不需要 API 密钥，也不向外发送会话数据。

## Windows 免安装版

1. 点击上方的 **下载 Windows x64 免安装版**。完整解压到准备长期使用的可写目录，保留 `_internal` 文件夹。
2. 双击 **CodexCompactions.exe**。首次运行时选择 **是**，启用「随 Codex 启动」。这一步只需设置一次，设置时可以不开 Codex。
3. 打开 Codex 桌面应用，单击任务栏右下角的绿色三层图标查看统计。若 Codex 已经在运行，设置后图标会直接出现。

选择 **否** 会记住手动启动的偏好。以后可以右键托盘图标，选择 **随 Codex 启动…** 开启或取消联动。右键选择「退出托盘」只结束本次运行，保留联动设置。

压缩包自带 Python、Tk 和 Zstandard 解压库，无需安装 Python 或 Git。免安装版未进行代码签名，下载页提供同名的 `.sha256` 校验文件。

## 从源码运行

需要 Windows 桌面环境、Codex 桌面应用和带 Tk 的 64 位 Python 3.12。请将项目放在自己有写入权限的本地目录，打开 Codex 桌面应用，然后在项目根目录的 PowerShell 中运行以下命令。

```powershell
python -I -B -X utf8 .\tray.pyw
```

## 面板操作

单击任务栏通知区域的薄荷绿色三层图标打开面板。图标可能收在 **∧** 里。Codex 桌面主进程退出后，托盘通常会在 2 秒内关闭。如果关闭窗口后 Codex 仍在后台运行，图标也会保留。

- 会话按日志更新时间排序，每页最多 10 个。第一行是最近更新的会话，可能与正在查看的会话不同。
- 按 F5 或单击刷新图标更新。切换「含归档」查看归档会话。用滚轮、左右方向键或底部箭头翻页。
- 鼠标停在省略的标题或用量上，可查看长标题或精确数值。按 Esc、单击 × 或面板外部可收起面板。
- 仅在展开、刷新、翻页或切换归档时读取会话。收起后，当前查询可以完成，之后停止读取。单条日志无法确认时标为「查询失败」，其余会话仍可查看。

## 管理自动启动

免安装版可以直接通过托盘菜单管理联动。启用后，Windows 为当前用户创建名为 `Codex Compactions Tray` 的可见计划任务。它监听 Codex 桌面应用的启动事件，再以当前交互用户的权限运行统计程序，无需保存密码，也没有常驻的启动监听程序。仅运行 Codex CLI 不会触发托盘。

**移动、升级或卸载前**，请先取消联动并退出托盘。移动到新目录或升级后，从新目录运行程序并重新启用。程序不会覆盖其他目录或其他用户的同名任务。

源码版和偏好命令行的用户可以在项目根目录或解压后的程序目录打开 PowerShell，运行下方命令。源码版从 PATH 查找 `pythonw.exe`，也可通过 `-Pythonw` 指定完整路径，后续管理时使用相同参数。

```powershell
.\tray-task.ps1 Install
```

| 操作 | PowerShell 命令 |
| --- | --- |
| 查看任务状态 | `.\tray-task.ps1 Status` |
| 在 Codex 已运行时重新启动托盘 | `.\tray-task.ps1 Start` |
| 移除任务并关闭托盘，保留程序和缓存 | `.\tray-task.ps1 Remove` |

任务监听 `Microsoft-Windows-AppModel-Runtime/Admin` 的事件 201，匹配后延迟 2 秒启动托盘。更换 Python 前也请先移除任务。

## 如何理解统计结果

**累计 Token** 来自会话登记表的 `threads.tokens_used` 字段。多次请求可以重复计入相同的上下文。这个数值不能用来推算当前上下文占用、剩余额度或费用。面板用 M 表示百万，满一百万后四舍五入。非零且不足一百万显示 `<1M`，零显示 `0M`，缺失显示「—」。正在生成的会话可能稍有延迟。

**压缩次数** 只统计日志里顶层类型为 `compacted` 的完整记录。会话正文中出现相同文字不会增加次数。日志文件自身的 Zstandard 压缩也不计入。上次压缩时间以北京时间（UTC+8）显示。

当日志分段时，程序沿 `history_base` 追溯旧段，用会话 ID、段 ID、字节边界和记录序号确认引用范围。分叉会话可能继承历史计数。旧段缺失、引用不唯一或边界不一致时，程序会报错，避免显示不完整的合计。

## 数据与隐私

- 工具在当前用户主目录的 `.codex` 下只读查询 `state_5.sqlite`、`session_index.jsonl`、`sessions` 和 `archived_sessions`。它不会修改 Codex 配置或复制会话数据库、日志。
- 面板默认排除内部审核、子代理和归档记录，保留由代理创建的独立主会话。列表从 SQLite 一次读取，只有当前页进入日志计数。
- 首次查询扫描日志。日志未变化时复用缓存，正常追加时从上一条完整记录末尾继续。检测到替换、截断或校验不一致时重新统计。
- **请勿分享 `runtime/` 或含有真实标题的面板截图。** 本地缓存 `runtime/counts.json` 不保存会话正文，但含有会话 ID、文件路径、文件标识、大小、偏移、计数、时间和校验摘要。退出托盘后可删除该缓存，下次查询会按需重建。
- 反馈问题时请使用合成示例，避免附上原始日志、数据库、任务导出文件或认证信息。

## 兼容性和测试

程序使用 Python 标准库和 Windows 原生接口。读取普通 `.jsonl` 日志无需额外解压库。读取 `.jsonl.zst` 时，免安装版只使用 `_internal` 中的 `libzstd.dll`。源码版先检查当前用户 `.codex/runtimes` 下的 Codex 运行时，再检查注册表中记录的 Git for Windows 安装目录。若未找到可用的库，压缩日志查询会失败。

解压采用流式读取，不落盘保存解压副本。当前支持声明原始长度且解码窗口不超过 8 MiB 的帧。工具依赖 Codex 的本地表结构、日志格式和 Windows 应用标识。升级后若这些信息变化，可能需要调整解析或启动逻辑。

在项目根目录运行测试。测试使用合成会话和内存数据库，不需要提供真实会话。缺少解压库时会跳过相应测试。

```powershell
python -I -B -X utf8 -m unittest discover -s tests -v
```

## 自行打包

构建需要 Windows x64、带 Tk 的 CPython 3.12、PyInstaller 6.22.3 和 Git for Windows。用装有 PyInstaller 的 Python 从源码根目录执行 `python -I -B tools\build_windows.py`。构建脚本在 `runtime/release/` 下创建独立目录，生成 ZIP 和 SHA-256 校验文件。打包前会用合成数据检查 SQLite、Zstandard、Tk 和图标创建，不打开真实会话。

本项目采用 MIT 许可证。免安装版附带的第三方组件许可见压缩包中的 `licenses` 目录。
