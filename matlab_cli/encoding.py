"""Windows 编码处理。

平台事实（实测，Windows 中文环境）：ANSI 代码页 ACP = 936（GBK），而 MATLAB 的控制台
标准输出/标准错误与命令行参数都跟随 ACP。于是：

  - MATLAB 控制台输出是 GBK 字节，UTF-8 解码会得到 U+FFFD 乱码；
  - 传给 -batch 的命令行参数里的非 ASCII 会被按 GBK 解释而变形
    （实测 disp("中文") 直接报"文本字符无效"）。

对策（本 CLI 的既定纪律）：
  1. **数据不走控制台** —— 参数与结果只经 UTF-8 文件交换（mc_read_utf8/mc_write_utf8）。
  2. 需要读 MATLAB 原始字节时（-batch 的 stderr），按 ACP 解码，不用 UTF-8 硬解。
"""

import os


def system_acp():
    """Windows ANSI 代码页编号（本机实测 936）；非 Windows 返回 None。

    以前非 Windows 上 `ctypes.windll` 不存在 ⇒ AttributeError 被吞 ⇒ 恒返回 936，
    doctor 于是在 Linux/macOS 上也宣称 "ACP=936"。没有的东西就报 None。
    """
    if os.name != "nt":
        return None
    import ctypes  # 只有 Windows 真要问 ACP 时才用（ctypes 导入约 7 ms）
    try:
        return int(ctypes.windll.kernel32.GetACP())
    except Exception:
        return None


def decode_native(data):
    """把 MATLAB 原生字节流解成文本：先 UTF-8，失败再按 ACP。

    MATLAB 的报错里常常混着中文，UTF-8 硬解会把整段变乱码。
    """
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if not data:
        return ""
    candidates = ["utf-8", "gbk"]
    acp = system_acp()
    if acp is not None:
        candidates.append("cp%d" % acp)
    candidates.append("cp1252")
    for enc in candidates:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def read_text_auto(path):
    """读文件：先 UTF-8，失败再按 ACP（用于读 MATLAB 生成的日志/文本）。"""
    with open(path, "rb") as f:
        return decode_native(f.read())
