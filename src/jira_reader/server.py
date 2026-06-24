"""
Jira Reader MCP Server
=====================

这是用 Model Context Protocol (MCP) 写的一个 Jira 只读服务。
它做的事:把"读取 Jira ticket"这个能力,变成 LLM(Agent)能直接调用的工具。

【学习要点】一个 MCP server 的本质就是:
    把几个普通 Python 函数,用 @mcp.tool() 装饰器"挂"到一个 server 上。
    客户端(ZCode / Claude Desktop 等)通过 stdio 跟它通信,
    调用这些函数、拿回结果。

运行方式:
    uv run jira-reader-mcp          # 通过 pyproject.toml 里的 [project.scripts]
    uv run mcp dev server.py        # 调试模式(打开 inspector 网页 UI)
"""

# ─────────────────────────────────────────────────────────────
# 0. 导入与全局配置
# ─────────────────────────────────────────────────────────────

import json
import logging
import os
from typing import Any

import httpx

# 从官方 mcp 包导入 FastMCP —— 这是高层 API,比底层 Server 简单得多
# FastMCP 会根据你的函数签名和 docstring,自动生成 JSON schema 给客户端
from mcp.server.fastmcp import FastMCP


# ─────────────────────────────────────────────────────────────
# 1. 配置读取与校验
# ─────────────────────────────────────────────────────────────
#
# 【关键坑 #1】凭证通过环境变量传入,绝对不能写死在代码里。
#   ZCode 配置里的 "env": {...} 会把这些变量注入到 server 进程。
#
# 【关键坑 #2】MCP 用 stdio 传输时,绝对不能用 print() 输出调试信息!
#   因为 stdout 是 MCP 客户端/server 之间传 JSON-RPC 消息的通道,
#   你一旦 print,就会污染协议流,导致客户端解析失败、连接崩溃。
#   所有日志必须走 logging(默认输出到 stderr,不干扰 stdout)。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("jira-reader")


def _require_env(name: str) -> str:
    """从环境变量读取配置,缺失就抛错。

    在 server 启动早期就把缺失的配置暴露出来,比运行到一半才失败好得多。
    """
    value = os.environ.get(name, "").strip()
    if not value:
        # 注意:这里 raise 的异常信息会进 stderr,不会破坏 MCP 协议
        raise RuntimeError(
            f"缺少必需的环境变量 {name}。"
            f"请在 ZCode 的 MCP 配置 env 块里提供它。"
        )
    return value


# 模块加载时就读取一次配置。如果配不全,server 会直接启动失败,
# ZCode 那边会显示连接错误 —— 这是我们想要的"快速失败"行为。
JIRA_URL = _require_env("JIRA_URL").rstrip("/")
JIRA_USERNAME = _require_env("JIRA_USERNAME")
JIRA_API_TOKEN = _require_env("JIRA_API_TOKEN")

logger.info("Jira Reader 配置加载完成: %s (用户: %s)", JIRA_URL, JIRA_USERNAME)


# ─────────────────────────────────────────────────────────────
# 2. 创建 httpx 客户端 + Jira 调用辅助函数
# ─────────────────────────────────────────────────────────────

# 用模块级单例客户端,避免每次调用都重新建连接(性能更好)
# auth=(username, token) 是 Jira Cloud 的 Basic Auth 标准写法:
#   邮箱做用户名,API Token 做密码
_http_client = httpx.Client(
    base_url=JIRA_URL,
    auth=(JIRA_USERNAME, JIRA_API_TOKEN),
    headers={
        "Accept": "application/json",
    },
    timeout=httpx.Timeout(30.0),  # Jira 偶尔会慢,给足 30 秒
)


def _jira_get(path: str, params: dict[str, Any] | None = None) -> dict:
    """统一的 Jira GET 请求封装。

    所有工具都通过这个函数调 Jira,好处是:
      - 统一处理错误码(401/404/500 都转成清晰的报错信息)
      - 统一处理超时和异常
      - 业务代码只管调它、拿 dict

    返回 Jira 的 JSON 响应(dict);出错时抛 RuntimeError,
    FastMCP 会把异常信息返回给 LLM,LLM 能据此判断怎么办。
    """
    try:
        resp = _http_client.get(path, params=params)
    except httpx.HTTPError as e:
        # 网络层错误(连接失败、超时等)
        raise RuntimeError(f"请求 Jira 失败(网络错误): {e}") from e

    # 根据状态码给出有意义的报错
    if resp.status_code == 401:
        raise RuntimeError(
            "Jira 认证失败(401)。请检查 JIRA_USERNAME 和 JIRA_API_TOKEN 是否正确。"
        )
    if resp.status_code == 403:
        raise RuntimeError(
            f"无权限访问该资源(403)。你的账号可能没有对应项目的权限。请求: {path}"
        )
    if resp.status_code == 404:
        raise RuntimeError(f"找不到资源(404)。请求: {path}")
    if resp.status_code >= 400:
        # 其它 4xx/5xx,把响应体带上方便排查
        raise RuntimeError(
            f"Jira 返回错误 {resp.status_code}: {resp.text[:500]}"
        )

    return resp.json()


# ─────────────────────────────────────────────────────────────
# 3. 创建 MCP Server 实例
# ─────────────────────────────────────────────────────────────

# 一行创建 server。字符串 "jira-reader" 是 server 的名字,
# 会出现在客户端的 server 信息里。
mcp = FastMCP("jira-reader")


# ─────────────────────────────────────────────────────────────
# 4. 数据提取辅助函数
# ─────────────────────────────────────────────────────────────
#
# Jira REST API 返回的 JSON 非常"脏":几十个 customfield_*、嵌套很深、
# 还有大量 null。直接全量返回给 LLM 既浪费 token 又难读。
# 下面这些 helper 把原始响应"瘦身"成人类/LLM 都好读的精简结构。


def _extract_user(user_obj: dict | None) -> str | None:
    """从 Jira 的 user 对象里提取显示名。"""
    if not user_obj:
        return None
    return user_obj.get("displayName")


def _extract_description(doc: dict | None) -> str:
    """把 Jira 的 Atlassian Document Format (ADF) 描述转成纯文本。

    Jira v3 API 的描述是一个嵌套的"文档"结构(type=doc, content=[...]),
    里面是 paragraph/bulletList/heading 等节点。这里做一个简单递归提取文本。
    生产级实现会保留格式,但学习版先做最简单的纯文本提取。
    """
    if not doc or not isinstance(doc, dict):
        return ""

    def _walk(node: dict) -> str:
        if not isinstance(node, dict):
            return ""
        # 文本节点:直接取 text
        if node.get("type") == "text":
            return node.get("text", "")
        # 其它节点:递归拼接所有子节点
        parts = [_walk(child) for child in node.get("content", [])]
        text = "".join(parts)
        # 列表项/段落之间加换行,更可读
        if node.get("type") in ("listItem", "paragraph"):
            text = text + "\n"
        return text

    return _walk(doc).strip()


def _extract_issue_summary(issue: dict) -> dict:
    """把一个完整的 issue 对象提取成精简的 dict。

    这是工具返回给 LLM 的最终形态。只保留最有用的字段,
    删掉几十个 customfield 噪音。
    """
    fields = issue.get("fields", {})
    return {
        "key": issue.get("key"),
        "summary": fields.get("summary"),
        "type": fields.get("issuetype", {}).get("name") if fields.get("issuetype") else None,
        "status": fields.get("status", {}).get("name") if fields.get("status") else None,
        "priority": fields.get("priority", {}).get("name") if fields.get("priority") else None,
        "assignee": _extract_user(fields.get("assignee")),
        "reporter": _extract_user(fields.get("reporter")),
        "created": fields.get("created"),
        "updated": fields.get("updated"),
        "labels": fields.get("labels", []),
        "description": _extract_description(fields.get("description")),
    }


# ─────────────────────────────────────────────────────────────
# 5. 工具一:获取单个 issue
# ─────────────────────────────────────────────────────────────


@mcp.tool()
def get_issue(issue_key: str) -> str:
    """获取单个 Jira issue(ticket)的详细信息。

    包括:标题、类型、状态、优先级、经办人、报告人、描述、标签、评论数等。

    Args:
        issue_key: Jira issue 的 key,格式通常是 大写字母+数字,例如 "SP-5974"。
    """
    # 调用 Jira REST API v3 的 get issue 端点
    # 文档: https://developer.atlassian.com/cloud/jira/platform/rest/v3/intro/
    data = _jira_get(f"/rest/api/3/issue/{issue_key}")

    # 提取关键字段,顺便单独拉评论
    result = _extract_issue_summary(data)

    # 评论走单独的端点(也可以用 ?fields=comment 一起拉,这里分开更清晰)
    try:
        comments_resp = _jira_get(f"/rest/api/3/issue/{issue_key}/comment")
        raw_comments = comments_resp.get("comments", [])
        result["comments"] = [
            {
                "author": _extract_user(c.get("author")),
                "created": c.get("created"),
                "body": _extract_description(c.get("body")),
            }
            for c in raw_comments
        ]
        result["comment_count"] = len(raw_comments)
    except RuntimeError as e:
        # 评论拉取失败不应该让整个工具失败,记一下但继续返回主信息
        logger.warning("获取评论失败: %s", e)
        result["comments"] = []
        result["comment_count"] = 0

    # FastMCP 会把这个 str 原样返回给 LLM。
    # 用 dict + 序列化是为了结构清晰;LLM 看得懂 JSON。
    return json.dumps(result, ensure_ascii=False, indent=2)


# ─────────────────────────────────────────────────────────────
# 6. 工具二:用 JQL 搜索 issues
# ─────────────────────────────────────────────────────────────


@mcp.tool()
def search_issues(jql: str, max_results: int = 20) -> str:
    """用 JQL(Jira Query Language)搜索 issues。

    适用于:"找出 SP 项目所有 Blocker 的 ticket" 这类批量查询。

    Args:
        jql: JQL 查询语句。例如:
            - 'project = SP AND priority = Blocker'
            - 'assignee = currentUser() AND status != Done'
            - 'sprint in openSprints()'
        max_results: 最多返回多少条,默认 20,上限 100。
    """
    # 限制 max_results,防止一次拉太多撑爆 LLM 上下文
    max_results = max(1, min(max_results, 100))

    # 【关键坑 #3】用新版搜索端点 /rest/api/3/search/jql
    # 旧的 /rest/api/3/search 已经在 2025-08 废弃,新实现必须用 /search/jql
    data = _jira_get(
        "/rest/api/3/search/jql",
        params={"dql": jql, "maxResults": max_results, "fields": "summary,status,priority,assignee,created,updated"},
    )

    # 新端点返回结构是 {"issues": [...], "nextPageToken": ...} 或类似
    # 兼容新旧结构:取 issues 列表
    issues = data.get("issues", []) if isinstance(data, dict) else []

    return json.dumps(
        {
            "total": len(issues),
            "issues": [_extract_issue_summary(i) for i in issues],
        },
        ensure_ascii=False,
        indent=2,
    )


# 把 import json 提到顶部更规范,这里为了教学清晰在用之前才说明;
# 实际上放在文件顶部更好。重新规整一下(已在文件顶部 import)。


# ─────────────────────────────────────────────────────────────
# 7. 启动入口
# ─────────────────────────────────────────────────────────────


def main() -> None:
    """启动 MCP server(stdio 传输)。

    mcp.run() 默认就是 stdio 传输 —— 这正是 ZCode / Claude Desktop
    这类客户端期望的方式:它们会 spawn 一个子进程,通过 stdin/stdout 通信。
    """
    logger.info("启动 Jira Reader MCP server (stdio)...")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
