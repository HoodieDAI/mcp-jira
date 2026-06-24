# Jira Reader MCP —— 学习笔记

这是我（Gavin）从零写的第一个 MCP server，记录整个过程的核心知识点和踩过的坑。

---

## 一、MCP 到底是什么？（一句话理解）

> **MCP 是给 LLM 用的"USB 接口标准"。**

你的电脑有很多 USB 接口，任何符合 USB 标准的设备（鼠标、键盘、U盘）插上就能用，不用每个设备单独写驱动。

MCP 一样：
- **客户端**（ZCode、Claude Desktop）= 电脑
- **Server**（你写的 jira-reader）= USB 设备
- **协议**（JSON-RPC over stdio）= USB 标准

只要你的 server 符合 MCP 协议，任何 MCP 客户端都能调用它，不用为每个客户端单独适配。

---

## 二、MCP 的三层核心概念

| 概念 | 在本项目里的体现 | 作用 |
|---|---|---|
| **Server** | `FastMCP("jira-reader")` | 一个进程，对外提供能力 |
| **Tool** | `@mcp.tool()` 装饰的函数 | LLM 能"调用"的一个动作（如 get_issue） |
| **Transport** | `mcp.run(transport="stdio")` | server 和 client 怎么通信（本地用 stdio） |

**整个流程**：
```
ZCode(Agent)  --stdin-->  你的 server  --httpx-->  Jira API
             <--stdout--             <--httpx--
```

Agent 想读 ticket → 通过 stdin 发 JSON-RPC 消息 `{method: "tools/call", name: "get_issue", arguments: {issue_key: "SP-5974"}}` → 你的 server 收到 → 调 Jira → 把结果通过 stdout 回传。

---

## 三、FastMCP 的"魔法"（最重要的知识点）

这是 MCP 最省心的地方。看你写的代码：

```python
@mcp.tool()
def get_issue(issue_key: str) -> str:
    """获取单个 Jira issue 的详细信息。

    Args:
        issue_key: Jira issue 的 key，例如 "SP-5974"。
    """
    ...
```

FastMCP **自动**做了这些事：
1. 读函数名 → 工具名 `get_issue`
2. 读类型注解 `issue_key: str` → JSON schema `{issue_key: {type: "string", required: true}}`
3. 读 docstring → 工具描述（LLM 靠这个判断"什么时候该用这个工具"）

所以 LLM 看到的是这样的 schema（我们在测试里验证过）：
```json
{
  "name": "get_issue",
  "description": "获取单个 Jira issue 的详细信息...",
  "inputSchema": {
    "properties": {"issue_key": {"type": "string"}},
    "required": ["issue_key"]
  }
}
```

**结论**：写 MCP tool = 写普通 Python 函数 + 加装饰器 + 写好 docstring。类型注解越准，LLM 用得越准。

---

## 四、踩过的 3 个关键坑（务必记住）

### 坑 1：stdio 模式绝对不能用 print()
```python
# ❌ 千万别这样
print("调试信息")

# ✅ 用 logging
logger.info("调试信息")
```
**原因**：stdio 模式下，stdout 是 MCP 协议的传输通道（JSON-RPC 消息走这里）。你一旦 `print`，就把非 JSON 内容塞进了协议流，客户端解析直接崩溃。

所有日志走 `logging`（默认输出到 stderr，不干扰 stdout）。

### 坑 2：凭证用环境变量，不要硬编码
```python
# ❌ 不能写死
JIRA_API_TOKEN = "ATATT3xFfGF0..."

# ✅ 从环境变量读（ZCode 配置的 env 块会注入）
JIRA_API_TOKEN = os.environ["JIRA_API_TOKEN"]
```
Token 进代码 = 进 git = 泄露。而且换账号/换环境时不用改代码。

### 坑 3：用新版搜索端点
```python
# ❌ 旧端点，2025-08 已废弃
/rest/api/3/search

# ✅ 新端点
/rest/api/3/search/jql
```
Atlassian 在持续废弃旧端点，新实现要紧跟文档。

---

## 五、项目结构（src layout）

```
jira-reader-mcp/
├── pyproject.toml              # 项目元数据 + 依赖 + 入口脚本
├── .python-version             # uv 用，指定 Python 版本
├── src/jira_reader/
│   ├── __init__.py             # 让目录成为 Python 包
│   ├── __main__.py             # 支持 python -m jira_reader
│   └── server.py               # 核心：FastMCP + 2 个工具
└── LEARNING_NOTES.md           # 本文件
```

**为什么用 src layout**（代码在 `src/` 下而不是项目根）？
- 避免导入歧义：强制"必须安装才能 import"，能及早发现打包问题
- 是现代 Python 项目的标准做法

---

## 六、几个关键文件的作用

### `pyproject.toml` 的两个关键配置

```toml
# 1. 声明依赖
dependencies = ["mcp>=1.27,<2", "httpx>=0.27"]

# 2. 控制台入口（让 uv run jira-reader-mcp 能启动）
[project.scripts]
jira-reader-mcp = "jira_reader.server:main"
#                 ↑ 这行 = "运行 jira_reader.server 模块的 main 函数"
```

### ZCode 配置怎么找到你的 server
```json
"jira": {
  "command": "uv",
  "args": ["run", "--directory", "C:\\...\\jira-reader-mcp", "jira-reader-mcp"]
}
```
- `uv run --directory <路径>` = 在指定项目目录里运行
- `jira-reader-mcp` = 调用 `[project.scripts]` 里注册的入口
- `env` 块 = 把环境变量注入给 server 进程

---

## 七、调试方法

### 方法 1：MCP Inspector（可视化，最推荐）
```bash
uv run mcp dev src/jira_reader/server.py
```
会打开一个网页 UI，能：
- 看到所有工具
- 填参数、点调用、看返回
- 看 server 日志

### 方法 2：手动 stdio 测试（命令行）
```bash
printf '{"jsonrpc":"2.0","id":1,...}' | uv run jira-reader-mcp
```
适合自动化 / 快速验证。

---

## 八、如果要做更多（进阶方向）

想扩展这个 server，可以：
1. **加更多 tool**：`get_comments`、`get_transitions`、`get_sprint_issues`...（照葫芦画瓢，加 `@mcp.tool()` 函数）
2. **加 resource**：用 `@mcp.resource("jira://issue/{key}")` 暴露资源（resource 是"数据"，tool 是"动作"）
3. **加 prompt**：用 `@mcp.prompt()` 提供预设提示词模板
4. **发布到 PyPI**：`uv build && uv publish`，然后别人能 `uvx jira-reader-mcp` 用你的包
5. **加缓存**：频繁读的 ticket 缓存一下，减少 Jira API 调用

---

## 九、本次学到的工具链小结

| 工具 | 用途 |
|---|---|
| **uv** | Python 包管理 + 运行（比 pip 快，自动管虚拟环境） |
| **uvx** | 临时跑 PyPI 上的包（不安装到全局） |
| **uv run --directory** | 在指定项目目录里运行 |
| **httpx** | 现代 HTTP 客户端（替代 requests） |
| **FastMCP** | 官方 MCP SDK 的高层 API |

---

## 十、安全提醒

API Token = Jira 账号的访问凭证。本次过程中 Token 曾暴露在对话里，
**记得定期轮换**：https://id.atlassian.com/manage-profile/security/api-tokens
