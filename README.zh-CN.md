# S-Lean V4

[English](README.md) · 简体中文

**让程序负责排查，让 AI 负责讲清楚。**

## V4 新增内容

- **动态测试引擎（`python -m slean dynamic <OUT> <TARGET>`）**：在隔离环境（临时目录 + Qt 无头渲染）下自动运行目标项目 `pytest`（若存在 `tests/`）并安全探索真实可见 Qt 控件（切换标签页、安全点击非危险控件、拦截模态弹窗并返回与 Qt 一致的返回值），捕获未处理异常与 Qt 警告，输出 `02_slean_verified/dynamic_report.json`，并自动区分 **`code_defect`**（代码/UI 缺陷）与 **`env_missing`**（当前环境缺硬件/外部依赖）。
- **运行时动态控件自动编号**：`capture-live` 自动枚举真实可见且静态未覆盖的交互控件（含循环创建、无 `objectName` 按钮），`capture-ui` 幂等地注册为 `UI-01`… 并绘制蓝框标注写入 `index.html` 可点击坐标。
- **默认降噪**：静态扫描与 `capture-live` 默认跳过 `vendor/`、`third_party/`、`build/`、`dist/`、`slean_report/`。
- **零漏报误报根除**：
  - R1：解析 lambda 默认参数绑定（如 `lambda _, fn=target: fn()`）与函数局部变量/循环变量；
  - R2：`loaded_attrs` 与状态读取同时识别常量字符串 `getattr(self, "attr", ...)`；
  - R6：不再将 `try/except: pass; raise ...`、布尔校验函数 `except ...: return True/False`、`except UnicodeDecodeError: continue` 编码探测循环误报为 `silent_except`。
- **Skill 强化**：强制要求所有输出留存在目标项目目录内（同名追加时间戳、禁止写入 `%TEMP%` 后删除、禁止输出未指定文件），`03_natural_language/index.html` 为必填主交付物，Qt 项目需主动申请 `--live` 授权，且功能说明必须面向用户、避免机械翻译。

> **创意与设计**由项目发起人 [@cjf312](https://github.com/cjf312) 提出，包括项目理念、检测目标、功能分层和交互方式。
>
> **实现与文档**由 AI 完成，包括程序代码、测试、Skill 和本项目说明。项目发起人提出需求并指导迭代。

*The project initiator [@cjf312](https://github.com/cjf312) conceived S-Lean and directed its design. AI produced the implementation, tests, Skill and documentation, including this README.*

## 为什么做 S-Lean

当用户问“勾选自动保存后，图片一定会写入磁盘吗？”时，按钮名称只说明设计意图。还需要检查设置是否被读取、采集流程是否触发写入，以及写入失败时用户能否得到提示。

S-Lean 借鉴 Lean 将判断建立在明确前提和可检查证据上的思路，把这些问题拆成程序可以重复执行的检查。即使没有大模型，用户仍能获得事实、规则发现和分析盲区。换一个能力较弱的模型，检测依据也保持不变。

这是一个独立的静态分析项目，未集成 Lean 证明器。通用的软件与硬件边界检查是长期目标。目前支持 Python、C 和 MATLAB 的部分语法及常见模式，实时截图面向 Python Qt 项目。

## 核心设计

1. **整理事实。** 把入口、状态、调用关系、资源和外部依赖写入 `facts.json`。用真实窗口截图上的编号连接用户操作和源码位置。
2. **程序核查。** 检查交互冲突、线程争用、数值预算、声明的设备边界及部分代码错误。报告保留证据、问题编号与覆盖缺口。
3. **AI 转述。** [Skill](skills/SKILL.md) 将证据分成“我想完成什么”和“操作后会发生什么”两层。歧义单独列出，程序负责检查编号和风险披露。
4. **自然语言反查。** 输入目标、现象或编号查找相关功能。点击编号可定位控件，点击截图也能返回操作说明。

## 快速开始

在 Python 3.10 以上环境进入本目录。核心静态分析使用标准库。截图标注需要 Pillow。运行测试可用 `python -m pip install -e ".[test]"`。为避免同名包冲突，从本目录调用 `python -m slean`。

## Qt 报告

左侧按窗口切换，右侧按编号、使用目标与风险筛选。点击蓝色编号定位控件，点击截图返回对应说明。

Qt 项目需在可信环境下使用 --live，或在 extract 后运行 capture-live，接着依次运行 capture-ui、verify、draft-nl 和 build-index。自定义驱动需捕获全部目标窗口。缺少真实控件坐标时拒绝发布首页。截图证明可见位置，不能证明设备工作正常。

02_slean_verified/bug_report.json 的 checks 按规则列出相关记录数量与发现编号。no_evidence 表示缺少该类记录或不适用，no_findings 表示未报告问题，两者均不证明正确。首页底部的程序排查清单直接读取此数据。AI 只转述或归纳，不能增删规则发现。需求分解仅在另外提出时进行。

## 分析自己的项目

以下命令适用于非 Qt 项目。分析可信 Qt 项目时请在第一条命令后加上 `--live`，该选项会执行目标项目的代码。

```powershell
python -m slean run-all "D:\项目" --out "D:\分析结果"
python -m slean query "D:\分析结果" "保存"
```

每个版本使用独立输出目录。默认不启动目标。授权执行可信 Qt 项目时可加 --live，必要时用 --driver 指定打开子窗口的脚本。缺图清单在 01_ui_screenshots/manual_screenshot_guide.json。截图仅供定位，不能证明按钮生效。

将 [Skill](skills/SKILL.md) 和输出目录交给 AI。例如“请按 skills/SKILL.md 审阅 D:\分析结果，整理两层功能指南，核查风险，生成并反查首页”。本地程序不会自动调用云模型。未填写 catalog.json 时首页显示初步操作清单。

1. 01_facts 存放 facts.json 和 ui_manifest.json。operations 记录 Python 二元表达式与索引摘要、部分 C 与 MATLAB 可疑表达式。原始证据可能含源码、常量和本机路径，分享前请复核。
2. 02_slean_verified 存放 verified_features.json 和 bug_report.json。VERIFIED_OK 为兼容旧版的内部枚举，仅表示已运行规则未发现问题。全局问题不一定能定位到按钮。应同时查看 meta.coverage 和 blind_spots。
3. 03_natural_language 下保留草稿。AI 将 catalog.draft.json 写成 catalog.json，并将 features_nl.draft.md 审阅为 features_nl.md。前者驱动页面两层内容，后者提供详细文字与检索补充。目标和操作为多对多关系。状态与关联问题取自程序，页面不接受 AI 覆盖。版本指纹、编号和术语检查不能保证语义正确，需逐项对照证据。
4. 执行以下命令。校验失败时旧页面可能仍存在，应以本次退出码为准。

```powershell
python -m slean lint-nl "D:\分析结果"
python -m slean build-index "D:\分析结果"
python -m slean query "D:\分析结果" "M-03 会影响什么" --json
```

打开 03_natural_language/index.html。命令行和 04_query_index 面向技术审阅，保留源位置。网页面向普通用户，真实截图中的原有文字不会被自动抹除。

## 预算与设备条件

原有约束继续使用 --constraints 指定 YAML。另可在目标根目录放置 slean_limits.json，每条条件填写 kind、value 和对应单位或网段。各行独立，可选 ports 数组关联已核对的编号，省略时属于项目级条件。数值范围含端点，min 默认 0，max 必填。带宽为十进制 MB/s，功率 W，脉宽 us，处理时间 ms/frame，吞吐 fps，线程数 workers。IP 检查仅判断地址格式与网段归属。值应来自规格或测量记录，注意区分需求和允许范围。没有数据时保持缺项。

## 检测范围与限制

保留 V2 的入口、配置、冲突、并发、故障桩、资源和预算规则。新增 R10 静态计算风险、R11 解析失败、R12 声明边界检查。Python 支持字面量除零、部分字面量索引越界和加法类型不匹配。C 和 MATLAB 使用有限的文本模式，未覆盖所有宏、字符串、矩阵语法和跨函数传值。其他语言仅提示部分常见后缀。调用深度、事件预算和递归截断记录在盲区。扫描的表达式可能不可达、被异常处理或具有重载语义。报告需要复现确认。

本版本未实现通用形式化证明、动态压测、实机电气测量或自动判断任意算法是否符合需求。运行 `python -m pytest -q` 验证回归样例。

## 开源许可

[MIT License](LICENSE)
