# 独立纯代码回归复验套件（C1 / C2 / R1–R7）

本目录为考研数学学习工作台的长期可运行独立回归测试套件，面向关键缺陷（`C1`、`C2`、`R1`–`R7`）提供纯代码层自动化复验。

- **完全隔离**：后端测试使用临时目录 SQLite 与随机端口 `0`，前端测试在纯 Node 内存 Mini-DOM + Mock `fetch` + 可控计时器中运行，不触碰浏览器、桌面、默认 `18650` 服务或项目真实 `data/` 目录。
- **零外部依赖**：仅使用 Python 3 标准库与 Node.js 内置 `node:test`。
- **可移植路径**：默认自动按相对脚本位置定位上两级项目根目录，同时支持 `--target` 与 `WORKBENCH_DIR` 环境变量覆盖。

---

## 文件清单

| 文件 | 用途与覆盖范围 |
|---|---|
| `run_reverify.py` | 统一复验入口；支持 `--target` 指定目标目录与 `--include-project-tests` 联动跑通项目自带检查 |
| `verify_backend.py` | 13 项后端与 API 回归：`C2` 防双计（DB/HTTP/混记）、V1 旧库无缝迁移、备份往返防外键报错、旧版 JSON 导入兼容；`R2` 计划改期；`R4` 删改解绑回扣计划用时；`R5` 非法约束/断链外键/非白名单图片返回 `400` 且保留原库 |
| `verify_math_render.mjs` | 6 项公式渲染回归：`C1` 末尾反斜杠超时防死循环与 XSS 转义、`R7-4` `\begin{array}{cc}` 列声明跳过不吞尾 |
| `verify_frontend_state.mjs` | 9 项前端交互状态回归：`R1` 计时器切模式重置、`R2` 计划改期提交 `plan_date`、`R3` 非首题复习完续题与切页暂停秒表、`R4` 表单重置/解绑传 `plan_id: null`、`R6` 遮罩监听不泄漏、`R7-1/2/3` 块级公式快捷符/中文时间线/倒计时即时刷新 |

---

## 目标目录解析优先级

1. 命令行参数 `--target <目标项目路径>`
2. 环境变量 `WORKBENCH_DIR`
3. 相对脚本位置的默认项目根目录（`../..`）

---

## 复验执行命令

以下示例均在项目根目录执行（适配 Windows PowerShell 5.1，不使用 `&&`）：

### 1. 一键运行独立复验套件

```powershell
python tests/reverify/run_reverify.py
```

### 2. 联动运行独立复验 + 项目自带全套语法与测试

```powershell
python tests/reverify/run_reverify.py --include-project-tests
```

### 3. 指定其他工作台副本目录

```powershell
# 方式一：命令行参数
python tests/reverify/run_reverify.py --target <目标项目路径> --include-project-tests

# 方式二：环境变量（PowerShell）
$env:WORKBENCH_DIR = "<目标项目路径>" ; python tests/reverify/run_reverify.py
```

### 4. 分项单独执行

```powershell
python -m unittest discover -s tests/reverify -p "verify_*.py" -v
node --test tests/reverify/verify_math_render.mjs
node --test tests/reverify/verify_frontend_state.mjs
```

### 5. 脚本语法检查

```powershell
python -m py_compile tests/reverify/verify_backend.py tests/reverify/run_reverify.py
node --check tests/reverify/verify_math_render.mjs
node --check tests/reverify/verify_frontend_state.mjs
```
