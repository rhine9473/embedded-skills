# embedded-skills

面向嵌入式 C / 固件开发的领域包：既是标准的 **Pi Package**（同时提供 Skill 规范、Python 巡检脚本与 Harness 自动门禁），其 `skills/` 目录也遵循开放的 [Agent Skills 规范](https://agentskills.io/specification)，可供 Magpie Library、Claude Code、Cursor 等其他工具单独引用。

## 包含内容

| 类型 | 名称 | 路径 | 说明 |
| :--- | :--- | :--- | :--- |
| **Skill** | `embedded-c-style` | `skills/embedded-c-style` | 嵌入式 C 裸机分层架构、命名、Doxygen/步骤注释、左大括号换行风格与零依赖 Python 自动巡检脚本（`scripts/check_c_guard.py`） |
| **Pi Extension** | `pi-tool-c-guard` | `extensions/pi-tool-c-guard` | Pi Harness 级 `.c`/`.h` 门禁：首次 `read` 提醒加载规范、`edit`/`write` 命中受保护底层路径（`hal/`、`bsp/`、`port/`、`drivers/`、`.ioc` 等）前先弹窗确认（支持按目录/按文件本次会话临时放行，非交互模式直接阻断，`/c-guard reset` 可重置）、写前强制已读 `SKILL.md`、落盘后自动调用同包内的 `check_c_guard.py`（自动跳过 `%TEMP%`，老文件仅检相对 Git `HEAD` 的改动行 + 文件级规则） |

## 安装方式

### Pi Coding Agent（推荐：Skill + Harness 门禁一体化）
直接作为 Pi Package 安装：

```bash
pi install git:github.com/rhine9473/embedded-skills
```

> 若此前通过 Magpie Library 或 `~/.pi/agent/skills/` 单独同步过 `embedded-c-style` 到 Pi，建议取消那份对 Pi 的勾选，避免加载两份同名 Skill。

### Magpie Library / 其他 Agent（仅使用 Skill）
其他不支持 Pi Package 的工具仍可直接拉取标准 Skill 目录：
- **Repo**：`rhine9473/embedded-skills`
- **Path**：`skills/embedded-c-style`

或将 `skills/embedded-c-style` 复制/软链到对应工具的 skills 目录（如 `.agents/skills/`）。

## 项目私有规则扩展（不污染公开仓）

`skills/embedded-c-style/scripts/check_c_guard.py` 默认只内置通用嵌入式 C 检查。若某个私有工程需要追加特定禁用缩写或受保护目录，可在该工程根目录放置本地 `.c-guard.json`（或通过 `--extra-rules` 指定），例如：

```json
{
  "forbidden_abbr": {
    "tmp": "temp_value"
  },
  "fuzzy_names": ["mgr"],
  "protected_dirs": ["sdk"],
  "protected_prefixes": ["drv_"],
  "protected_suffixes": [".ld"],
  "allowed_protected_paths": ["app/hal/components/ota/"]
}
```

> `allowed_protected_paths` 使用相对项目根目录的 POSIX 路径，匹配目录前缀或精确文件；命中后 `pi-tool-c-guard` 写前不再弹窗、`check_c_guard.py` 也不再报 `PROTECTED_PATH`，但仍会照常校验代码风格与换行符。

## 本地验证

```bash
npm test
```
