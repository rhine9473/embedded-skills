# embedded-skills

面向嵌入式 C / 固件开发的通用 Agent Skills 聚合仓库（遵循 [Agent Skills 规范](https://agentskills.io/specification)），适用于 Pi、Magpie Library、Claude Code、Cursor 等工具。

## Skills 目录

| Skill | 路径 | 说明 |
| :--- | :--- | :--- |
| `embedded-c-style` | `skills/embedded-c-style` | 嵌入式 C 扁平架构、命名、Doxygen/步骤注释、Allman 大括号风格与零依赖 Python 自动巡检门禁 |

## 导入方式

### Magpie Library
在 Magpie Library 中添加 GitHub Skill 源：
- **Repo**：`rhine9473/embedded-skills`
- **Path**：`skills/embedded-c-style`

### 手动 / Pi 本地安装
将 `skills/embedded-c-style` 复制或符号链接到 `~/.pi/agent/skills/` 或项目 `.agents/skills/` 后执行 `/reload`。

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
  "protected_suffixes": [".ld"]
}
```
