# TaskBuddy

TaskBuddy 是一个在本机运行的编程助手。你可以先让模型只读分析项目，再让它在副本里修改代码。工作台会展示完整的 Diff，等你批准后才写回源文件。

如果你在审阅期间用编辑器改过同一个文件，TaskBuddy 会拒绝写回，保留你的改动。多个 Agent 协作时也有类似的检查。后一个步骤必须基于前一个步骤的修改继续工作，否则两份补丁会保留给你处理。

## 先试一次代码审阅

下面的示例使用 Windows PowerShell、Python 3.11 和 Git。在项目根目录执行以下命令。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m examples.review
```

示例会在临时目录创建一个算错商品小计的函数，调用应用的读写工具生成补丁。整个过程无需模型密钥。

```diff
 def subtotal(price, quantity):
-    return price + quantity
+    return price * quantity
```

按回车保留原文件，输入 `y` 写入修改。终端会打印最终内容，退出后清理临时目录。可以从 [示例源码](examples/review.py) 追到 [审阅与写回实现](app/coding.py)。

## 启动工作台

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8790
```

打开 [本地工作台](http://127.0.0.1:8790/)。服务启动时会创建 `workspace/`。无需配置模型就能查看界面和 [API 文档](http://127.0.0.1:8790/docs)。

要发送任务，请在设置中配置模型，或将 [配置模板](.env.example) 复制为 `.env`，填写后重启服务。

| 变量 | 用途 |
| --- | --- |
| `LLM_BASE_URL` | 服务商提供的 OpenAI 兼容接口根地址，通常以 `/v1` 结尾。留空时默认使用 OpenCode Go |
| `LLM_MODEL` | 支持工具调用的模型 ID |
| `LLM_API_KEY` | 与上述接口对应的密钥 |
| `OPENCODE_GO_API_KEY` | 可选，供 OpenCode Go 模型目录使用 |

**请先核对接口地址，再填写密钥。** 模型服务会收到任务描述和授权范围内的代码片段。仅在本机使用，避免授权包含私人文件或密钥的目录。

### 两种用法

- **代码审阅**　打开一个小型 Python 项目，在 Plan 模式下要求定位问题。切换到 Build 后让模型生成补丁，在 Diff 面板检查修改、冲突和测试状态。
- **销售统计**　将 [sales.csv](examples/sales.csv) 复制到 `workspace/input/`，在[经典视图](http://127.0.0.1:8790/legacy)中要求按商品汇总销售额。示例中键盘合计 747.00 元，鼠标合计 449.50 元。确认后可查看 Markdown 和 CSV 报告。

## 实现

| 关注点 | 实现与测试 |
| --- | --- |
| 编辑期间文件被改动 | [文件快照、哈希检查和回滚](app/coding.py) · [并发编辑与写入失败](tests/test_coding.py) |
| 多个步骤修改同一文件 | [SQLite 任务依赖和文件占用](app/plans.py) · [补丁整合](app/orchestration.py) · [检查点回放](tests/test_checkpoint_replay.py) |
| 长任务中断后继续 | [会话存储](app/session_store.py) · [任务恢复](app/state.py) · [恢复测试](tests/test_persistence.py) |
| 模型服务切换 | [接口选择与模型目录](app/model_providers.py) · [协议适配](app/model_adapters.py) · [配置测试](tests/test_settings.py) |

更多细节见[架构与运行边界](docs/architecture.md)和[第三方参考资料](THIRD_PARTY_NOTICES.md)。

## 测试与桌面构建

```powershell
python -m pytest -q -rs
```

离线测试使用临时工作区和模拟模型。符号链接测试取决于系统权限。默认不运行容器集成测试，仓库也不分发预配置的 WSL 环境或测试镜像。

Windows 桌面版使用 pywebview 嵌入本地服务。构建脚本使用独立的虚拟环境。

```powershell
py -3.11 -m venv .desktop-venv
.\.desktop-venv\Scripts\python.exe -m pip install -r requirements.txt pywebview pyinstaller
.\build_desktop.ps1
```

启动 `dist\TaskBuddy\TaskBuddy.exe` 时需保留同目录下的依赖文件。
