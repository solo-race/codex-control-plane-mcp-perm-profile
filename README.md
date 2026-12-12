[![MseeP.ai Security Assessment Badge](https://mseep.net/pr/aresyn-codex-control-plane-mcp-badge.png)](https://mseep.ai/app/aresyn-codex-control-plane-mcp)

# Codex Control Plane MCP

简体中文 | [Русский](README.ru.md)

<!-- mcp-name: io.github.aresyn/codex-control-plane-mcp -->

[![CI](https://github.com/aresyn/codex-control-plane-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/aresyn/codex-control-plane-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/codex-control-plane-mcp.svg)](https://pypi.org/project/codex-control-plane-mcp/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

`codex-control-plane-mcp` 将 Codex Desktop 与 `codex-app-server` 变成一个
可供 MCP 客户端安全驱动的持久化执行器：提交任务后立刻拿到
`operationId` / `workflowId`，轮询状态直到完成，按需处理 Plan Mode 审批，
最后读取结构化报告。

服务端负责薄封装通常甩给调用方的脏活：app-server 启动、线程与回合
（turn）创建、重试安全、重复提交防护、Plan Mode 审批、本地历史、诊断
与修复。所有操作、工作流、回合、钩子与诊断均记录在本地 SQLite 中。

```text
MCP 客户端 / 编排器
  -> 提交任务或启动 Plan Mode 工作流
  <- 立即获得 operationId / workflowId
  -> 轮询状态
  -> 应答审批或批准计划
  <- 读取最终报告、诊断、threadId 与 turnId
```

## 能力概览

- 持久异步任务队列，无小时级阻塞的 MCP 调用。
- `client_request_id` 重试安全：客户端超时重发不会产生重复回合。
- 活跃重复提交检测、SQLite 租约与心跳，支持多个 MCP 进程竞争。
- Plan Mode 工作流：启动、轮询、批准、执行、读取报告。
- 代码审查工作流（`review/start`），支持轮询与最终报告捕获。
- 线程分支（fork）、转向（steer）、归档、压缩等生命周期工具。
- 待审批与提问以可轮询的 MCP 状态暴露。
- 运行时清单：模型、权限配置、沙箱就绪度、账户状态、限流状态等。
- 健康检查、诊断、问题分析与 dry-run 修复工具。
- 结构化 MCP 错误与 `output_schema` 最终报告，便于自动化分支处理。

详细信息见 [docs/API_CONTRACT.md](docs/API_CONTRACT.md) 与
[docs/THIN_WRAPPERS.md](docs/THIN_WRAPPERS.md)。

## 平台与安全

- 完整实况目标：Windows + Codex Desktop + `codex-app-server`；Linux/macOS
  目前仅支持协议级检查。
- 本地优先设计，不要在无认证的情况下将其暴露为网络服务。
- 首次运行建议：不可信仓库用 `read-only`；新工作流测试用 `on-request`；
  保持 `state/`、`logs/`、`.env`、`.codex/` 私有。

## 安装

要求 Python 3.11+。推荐：

```text
pipx install codex-control-plane-mcp
```

或直接运行：

```text
uvx codex-control-plane-mcp
```

或从 GitHub 安装：

```text
python -m pip install "codex-control-plane-mcp @ git+https://github.com/aresyn/codex-control-plane-mcp.git"
```

## 从仓库构建并更新本地安装

已有克隆时，先拉取最新代码：

```bash
git pull
```

**方式一：开发安装（可编辑，改动即时生效）**

```bash
git clone https://github.com/aresyn/codex-control-plane-mcp.git
cd codex-control-plane-mcp
python -m pip install -e ".[dev]"
```

更新时再次执行 `git pull` 即可，无需重装。

**方式二：本地构建 wheel 后更新安装**

```bash
python -m pip install build        # dev 依赖已含 build，可省略
python -m build                    # 产出 dist/ 下的 wheel 与 sdist

# 用构建出的 wheel 更新 pip 安装
python -m pip install --force-reinstall dist/codex_control_plane_mcp-*.whl

# 用构建出的 wheel 更新 pipx 安装
pipx install --force dist/codex_control_plane_mcp-*.whl
```

**方式三：直接从 GitHub 远程更新（无需本地克隆）**

```bash
# 更新 pip 安装
python -m pip install --upgrade "codex-control-plane-mcp @ git+https://github.com/aresyn/codex-control-plane-mcp.git"

# 更新 pipx 安装（PyPI 版本）
pipx upgrade codex-control-plane-mcp

# 或强制从 GitHub 源重装
pipx install --force "codex-control-plane-mcp @ git+https://github.com/aresyn/codex-control-plane-mcp.git"
```

**使用 uv 时等价命令：**

```bash
uv build
uv pip install --force-reinstall dist/codex_control_plane_mcp-*.whl
```

## MCP 客户端配置

安装后生成配置：

```text
codex-control-plane-mcp-admin init --state-db state/codex-mcp-state.sqlite3 --projects-root "$HOME/Projects"
```

最小 stdio 配置：

```json
{
  "mcpServers": {
    "codex-control-plane": {
      "command": "codex-control-plane-mcp",
      "args": []
    }
  }
}
```

更多可复制的配置示例（Claude Desktop、Cursor、VS Code、本地 checkout、
中央 worker 模式）见
[`examples/mcp-client-configs.md`](examples/mcp-client-configs.md)。

运行 MCP stdio 服务：

```text
codex-control-plane-mcp
```

仅安装 Codex 钩子：

```text
codex-control-plane-mcp-hooks install --state-db state/codex-mcp-state.sqlite3
codex-control-plane-mcp-hooks status
codex-control-plane-mcp-hooks doctor
```

## 中央 worker 模式（多客户端场景）

多个 MCP 客户端共享同一 `CODEX_HOME` 与 `CODEX_MCP_STATE_DB`，客户端以
`CODEX_MCP_EXECUTION_MODE=client` 运行，一个长驻 worker 进程独占
app-server、租约与队列：

```bash
export CODEX_MCP_EXECUTION_MODE="worker"
codex-control-plane-mcp-worker
```

状态工具：`codex_get_worker_status`、`codex_get_queue_status`、
`codex_get_concurrency_status`、`codex_get_worker_command_status`。

## 常用环境变量

| 变量 | 说明 |
|---|---|
| `CODEX_HOME` | Codex 主目录，默认 `%USERPROFILE%\.codex` |
| `CODEX_PROJECTS_ROOT` | 目录与读取工具扫描的项目根 |
| `CODEX_ALLOWED_ROOTS` | 分号分隔的路径白名单 |
| `CODEX_MCP_STATE_DB` | 本地 MCP 状态数据库 |
| `CODEX_MCP_PERMISSION_MODE=inherit` | 启用原生权限继承模式 |
| `CODEX_MCP_DEFAULT_SANDBOX` | 默认写沙箱，默认 `read-only` |
| `CODEX_MCP_DEFAULT_APPROVAL_POLICY` | 默认审批策略，默认 `on-request` |
| `CODEX_MCP_DEFAULT_MODEL` | 传给 app-server 的默认模型 |
| `CODEX_CONTROL_PLANE_MCP_CONFIG` | JSON 配置文件路径 |
| `CODEX_MCP_INSTRUCTIONS_FILE` | 随 `initialize` 返回的操作者规则文件 |

完整列表与示例见
[examples/codex-control-plane-mcp.config.json](examples/codex-control-plane-mcp.config.json)。

## 本地检查与测试

```text
python -m pytest -q
python -m compileall -q codex_control_plane_mcp tests scripts
git diff --check
```

协议级冒烟：

```text
python scripts/mcp_live_smoke.py --scenario protocol
```

安全实况冒烟与完整回归见 [docs/EXTERNAL_MCP_CLIENT.md](docs/EXTERNAL_MCP_CLIENT.md)。

## 文档索引

- [API 契约](docs/API_CONTRACT.md)：工具 schema、错误形态、版本规则
- [薄封装对比](docs/THIN_WRAPPERS.md)：选型决策指南
- [外部 MCP 客户端](docs/EXTERNAL_MCP_CLIENT.md)：daemon 命令与实况场景
- [发布清单](docs/RELEASE_CHECKLIST.md)

## 贡献

提 issue 前请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 与
[SECURITY.md](SECURITY.md)。
