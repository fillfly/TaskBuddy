# 架构与运行边界

浏览器和 Windows 桌面窗口共用 FastAPI 服务与静态页面。普通任务通过工具循环处理，多步骤任务由计划服务调度，两条路径都使用 `CodingSession` 管理修改。

```mermaid
flowchart TD
    UI[浏览器或桌面窗口] --> API[FastAPI]
    API --> Agent[单轮任务]
    API --> Plan[计划草稿]
    Plan -->|批准计划| Scheduler[依赖调度]
    Scheduler --> A[步骤 A 的副本]
    Scheduler --> B[步骤 B 的副本]
    A --> Merge[检查版本与冲突]
    B --> Merge
    Agent --> Copy[任务副本]
    Copy --> Review[审阅 Diff]
    Merge -->|通过| Review
    Merge -->|冲突| Hold[保留候选补丁]
    Review -->|批准写回| Check[重新检查源文件]
    Check -->|版本一致| Write[写入并核验]
    Check -->|版本变化| Stop[停止写回]
```

## 同一个文件能改两次吗

假设两个步骤都要修改 `pricing.py`。第一步把单价从 10 改为 12，第二步增加税额。两个步骤都从单价 10 开始编辑时，直接接受第二份补丁可能丢掉第一步的改动。

[PlanStore](../app/plans.py) 在 SQLite 事务中登记步骤和文件占用，避免两个执行者同时取得同一文件的写权限。整合时，[调度服务](../app/orchestration.py) 还会检查两个条件。

1. 前一步是后一步在依赖图中的上游步骤。
2. 后一步读取的文件哈希等于前一步输出的文件哈希。

即使两步按顺序运行，第二步仍可能读到旧文件。这种情况会报告 `STALE_BASE_REWRITE`，保留两份候选补丁并停止整合。[回放测试](../tests/test_checkpoint_replay.py) 从磁盘重新加载计划，分别验证两个版本连续和基线过期的情形。

## 从审阅到写回

[编程会话](../app/coding.py) 记录文件快照和候选内容。精确替换需要匹配读取时的 SHA-256，并且目标文本只能出现一次。审阅时会生成绑定本次差异的 `review_id`。

写回前重新检查源文件。多文件写入过程中如果发生错误，程序依据事务日志尝试回滚。遇到新的外部修改时停止覆盖，将任务留给用户处理。重启恢复不会自动批准补丁。计划执行结束、测试通过、文件写回是三个独立状态。

## 数据与权限

| 内容 | 默认位置或处理方式 |
| --- | --- |
| 会话、计划 | `workspace/sessions.db`、`workspace/plans.db` |
| 任务记录与副本 | `workspace/task_state/`、`workspace/coding_sessions/`、`workspace/subagent_sessions/` |
| 模型配置 | `.env` 和通过界面保存的 `credentials.json` 可能含明文密钥。请勿分享或提交 |
| 数据根目录 | 源码运行时默认为项目根目录，桌面版默认为 `%LOCALAPPDATA%\TaskBuddy`。启动前可设置 `TASKBUDDY_DATA_DIR` |
| 模型与代码 | 用户授权后将任务相关内容发往所选服务。GitHub 检索需单独确认仓库、查询和版本 |

应用面向本机单用户。工作副本只隔离编辑，不能限制任意代码的执行权限。默认执行器拒绝运行目标仓库的测试，也不会回退到宿主机执行。可选的容器后端依赖指定的 WSL 发行版、Rootless Docker、固定镜像和项目授权。没有这些条件时，应按未验证的补丁审查。

插件需要分别安装和启用。`python -I` 启动的进程仍可访问当前用户有权访问的文件，只适合可信插件。相关实现见[插件注册表](../app/plugins.py)和[容器适配器](../app/plugin_sandbox.py)。
