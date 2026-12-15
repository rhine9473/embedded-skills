---
name: embedded-c-style
description: 嵌入式 C 语言的裸机工程架构、命名、注释、左大括号换行布局规范与自动巡检门禁。在编写、重构或审查嵌入式 C 代码（.c/.h）前加载；其中第 1 节工程架构仅限裸机工程，RTOS 工程仅复用第 2~6 节编码规范与门禁。
---

# 嵌入式 C 架构与代码风格

编写或重构 `.c` / `.h` 前遵循本规范；改完后**必须**运行本目录下的 `scripts/check_c_guard.py` 通过再交差。

## 1. 工程整体架构（仅限裸机工程）

> **适用范围**：本节仅适用于**裸机（Bare-Metal / 超级循环）**工程。若项目基于 RTOS（如 FreeRTOS / Zephyr / RT-Thread / ESP-IDF），**不要生搬硬套本节的主循环与裸机异步模型**，请遵循项目既有 RTOS 架构，仅复用第 2~6 节的 C 编码规范与门禁脚本。

- **树形分层与单向依赖**：整体按 `主入口/总控编排 (app) → 业务模块 (apps) → 硬件抽象层 (hal) → 芯片 SDK/外设驱动` 组织；上层编排下层，严禁业务层跨过 HAL 直接操作寄存器/外设，避免业务模块间网状互引。
- **核心逻辑与硬件解耦**：纯算法、协议解析、存储/状态管理等可脱离硬件的模块抽离为独立组件，不依赖芯片头文件，保证可在宿主机（PC）离线编译与回归测试。
- **裸机异步机制清晰**：中断只负责置事件标志或写入缓冲，由主循环按确定顺序消费；周期与延时任务统一由软件定时器调度，不散落阻塞延时。
- **每层只做一件事**：新增或改动功能按「底层能力 → HAL 封装 → 业务编排 → 展示/对外接口」分层推进，不跨层塞逻辑。
- **模块状态归属单一**：每个 `app` 业务模块的核心运行状态收口到单一顶层状态结构体，原则上仅由本模块写入，跨模块尽量只读或通过接口操作（数据绑定表等明确约定场景除外）。

## 2. 模块与函数设计
- **扁平优先**：优先使用直观的扁平结构体组织强关联数据（替代平行数组），不为追求“面向对象”而堆叠单实现封装层。
- **状态收口与栈内存**：跨函数共享状态或大块缓冲收口到模块内 `static` 结构体（使用具体业务名，避免 `ctx`/`work` 等无语义泛称）；单函数内的小临时缓冲留在栈上，嵌入式主循环中避免动态堆分配（`malloc`/`free`）。
- **边界严检、内部简洁**：外部输入与持久化读取边界必须校验长度、范围与完整性；前置条件已由内部保证的私有函数不做重复空指针/越界兜底；纯计算函数直接 `return` 有效值，不用 `status + out_*` 冗余出参；日常小整数直接写 `0`/`1`/`2`，禁用防御性 `U` 后缀（仅在 `1U << 31` 防移位 UB、超过 32 位 `int` 范围的大常量或消除实际编译警告时加 `U`/`UL`/`ULL`）。
- **回调与函数指针表**：仅在多硬件/多实现解耦场景使用操作表，统一命名为 `*_ops_t`；异步事件回调统一以 `*_cb` 结尾。

## 3. 命名约定
- **直观全称**：禁用生造缩写与晦涩数学符号（如 `sig`、`denom`、`ch`、`τ` 等），改用 `signal`、`denominator`、`channel` 等直观英文全称。
- **全链路同词同后缀**：同一个业务量或传感器量，在采集、计算、函数形参、结构体字段与存储/协议之间保持同一词根，不跨层乱换同义词（例如统一用 `battery_voltage_mv`，不要在 HAL 层叫 `adc_val`、算法里叫 `raw`、结构体里又叫 `v_bat`，保证全局搜索一条线追到底）；若单位或缩放倍率变化，用后缀显式区分（如 `_mv` / `_v`、`_ms` / `_s`、`_x100`）。
- **`app` 层业务模块顶层状态**：新建 `app` 层业务模块时，其顶层状态结构体类型默认命名为 `app_<module>_t`（对应模块状态实例 `app_<module>`），并在骨架设计阶段向用户确认；模块内子结构及独立组件仍按 `<module>_*_t` 命名。修改既有工程时若原代码已有不同命名惯例，先向用户确认后再动手。
- **文件级 `static`**：变量与函数统一带前导 `_`（小写开头，沿用目标文件已有分组前缀）。

## 4. 注释与布局
- **Doxygen 位置**（无参数/返回值时省略对应标签）：
  - 对外接口：只写在 `.h` 声明处，`.c` 实现处不重复写；
  - `static` 内部函数：只写在 `.c` 实现处，顶部前置声明处不写。
- **类型与步骤注释**：
  - 结构体/枚举头用单行 `//`；
  - 关键局部变量声明处用行尾 `//` 对齐标清含义与单位（短词组，不写长句）；
  - 每个步骤/分支块前用一句 `//` 大白话点明目的或中文直觉，关键退出/降级分支行尾写清原因；
  - 禁用论文黑话、生硬翻译腔（如“自适应线性加权映射”“安全边界裕度”）和字面废话（如“循环索引”）；重构保留原有步骤注释；禁用 `// ====`、`// ----` 分隔条。
- **文件与大括号布局**：
  - **不滥用 `#define` 抽宏**：文件顶部 `#define` 只放以后可能会改的配置项（如通道数、缓冲大小、报警阈值、功能开关）；公式里固定的常数（如单位换算 `1000`、防除零的 `1e-6f` 等）直接写在原地并写清注释，不要为了“消灭魔数”把每个数字都提到文件头，看代码来回翻；
  - **`.c` 文件顺序**：`static` 函数前置声明（无注释） → 对外接口实现 → `static` 函数实现；
  - **左大括号单独换行**：函数、`struct`/`enum`/`union`、`if`/`else`/`for`/`while`/`switch`/`do` 的左大括号 `{` 一律另起一行独占，不跟在行尾；单句 `if`/`for` 必须保留 `{ }`；短条件尽量单行；局部变量在首次使用处就近声明并初始化；严格保持目标文件原换行符（如 LF 或 CRLF）。

## 5. 黄金范例（直接对齐此风格）

`voltage_filter.h`：
```c
#pragma once
#include <stdint.h>

#define VOLTAGE_CHANNEL_COUNT 4  // ADC 采集通道数
#define VOLTAGE_WINDOW_SIZE   8  // 滑窗采样点数

// 单通道电压滤波状态
typedef struct
{
    uint16_t samples[VOLTAGE_WINDOW_SIZE];  // 历史采样电压窗口 (mV)
    uint8_t count;                          // 当前有效样本数
    uint8_t write_index;                    // 下次写入下标
} voltage_window_t;

/**
 * @brief 写入新电压采样并计算去极值均值
 *
 * @param channel 采样通道号 (0..3)
 * @param voltage_mv 本次采样电压 (mV)
 * @return 去极值后的平滑电压 (mV)
 */
uint16_t voltage_filter_update(uint8_t channel, uint16_t voltage_mv);
```

`voltage_filter.c`：
```c
#include "voltage_filter.h"

static voltage_window_t _voltage_windows[VOLTAGE_CHANNEL_COUNT];  // 各通道电压滤波缓存

static void _voltage_window_push(voltage_window_t *window, uint16_t voltage_mv);
static uint16_t _voltage_window_trimmed_avg(const voltage_window_t *window);

uint16_t voltage_filter_update(uint8_t channel, uint16_t voltage_mv)
{
    voltage_window_t *window = &_voltage_windows[channel];

    // 写入最新采样，队列满时覆盖最旧值
    _voltage_window_push(window, voltage_mv);

    // 样本不足 3 个时无法去极值，直接返回当前值
    if (window->count < 3)
    {
        return voltage_mv;  // 刚上电样本未攒够
    }

    return _voltage_window_trimmed_avg(window);
}

/**
 * @brief 往环形窗口写入一个电压采样
 *
 * @param window 通道窗口指针
 * @param voltage_mv 本次采样电压 (mV)
 */
static void _voltage_window_push(voltage_window_t *window, uint16_t voltage_mv)
{
    window->samples[window->write_index] = voltage_mv;
    window->write_index = (uint8_t)((window->write_index + 1) % VOLTAGE_WINDOW_SIZE);
    if (window->count < VOLTAGE_WINDOW_SIZE)
    {
        window->count++;
    }
}

/**
 * @brief 计算去掉一个最大值和一个最小值后的平均电压
 *
 * @param window 通道窗口指针
 * @return 去极值均值 (mV)
 */
static uint16_t _voltage_window_trimmed_avg(const voltage_window_t *window)
{
    uint32_t sum = 0;                            // 窗口电压总和 (mV)
    uint16_t min_voltage = window->samples[0];   // 最小电压 (mV)
    uint16_t max_voltage = window->samples[0];   // 最大电压 (mV)

    // 一次遍历累计总和并找出极值
    for (uint8_t i = 0; i < window->count; i++)
    {
        uint16_t value = window->samples[i];
        sum += value;
        if (value < min_voltage)
        {
            min_voltage = value;
        }
        if (value > max_voltage)
        {
            max_voltage = value;
        }
    }

    // (总和 - 极值和) / (总数 - 极值数)
    return (uint16_t)((sum - min_voltage - max_voltage) / (window->count - 2));
}
```

## 6. 写盘后硬门禁（必跑）

每次改完 `.c` / `.h` 后，运行本 skill 目录下的 `scripts/check_c_guard.py`，**所有 `[ERROR]` 清零后再交差**：

```powershell
# 检查本次修改的文件（按目标文件原有换行符传 lf 或 crlf）
python <skill_dir>/scripts/check_c_guard.py --expect-eol lf path/to/file.c path/to/file.h

# 若在 Git 仓库中，可直接扫描本次未提交改动（自动对比 HEAD 原换行符，若仓库根目录存在 .c-guard.json 会自动加载）
python <skill_dir>/scripts/check_c_guard.py --git-diff --repo path/to/repo

# 需要附加私有项目扩展词表或受保护目录时，可指定本地规则 JSON
python <skill_dir>/scripts/check_c_guard.py --extra-rules path/to/.c-guard.json path/to/file.c
```
