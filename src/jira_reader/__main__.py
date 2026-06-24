# 这个文件让 server 支持 `python -m jira_reader` 启动方式
# (虽然我们主要用 uv run 入口,但这是 Python 打包的标准实践,顺便支持)
from jira_reader.server import main

if __name__ == "__main__":
    main()
