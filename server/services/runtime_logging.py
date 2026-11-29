"""Windows 服务重定向输出时默认可能是 GBK，日志不能因番名字符中断业务。"""
import sys


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
            except (OSError, ValueError):
                # 测试捕获或已关闭的流可能不允许重新配置。
                pass
