#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF 自定义代码执行器。
允许 AI 通过 MCP 协议直接执行 Python 代码片段，形成闭环。

安全机制：
1. AST 语义校验：import 仅限白名单模块，禁止访问进程创建/反序列化/模块句柄类属性与私有属性
2. 限制执行超时（默认 120 秒）
3. 限制输出大小（默认 1MB）
4. 执行层约束：代码执行期间禁止进程创建/网络/FFI，文件读写限制在工作目录内
"""
import ast
import builtins
import os
import runpy
import sys
import tempfile
import threading

COMMAND = "exec_python"
DESCRIPTION = "安全执行用户 Python 代码片段，支持白名单模块导入和超时控制。"
CATEGORY = "meta"
PARAMS = [
    {"name": "code", "type": "str", "required": True, "help": "要执行的 Python 代码"},
    {"name": "timeout", "type": "int", "required": False, "default": 120, "help": "超时秒数"},
    {"name": "working_dir", "type": "str", "required": False, "help": "工作目录（默认系统临时目录）"},
    {"name": "variables", "type": "json", "required": False, "help": "预注入的变量（JSON 对象）"},
]

# 允许导入的模块白名单（仅纯 PDF/图片库与无副作用的基础库）
# shutil/tempfile/pathlib/glob/io 可读写任意文件，numpy/pandas 可反序列化执行，
# reportlab 提供 recursiveImport 绕过导入白名单，均不再放行
ALLOWED_MODULES = {
    # PDF 处理库
    "fitz", "PyPDF2", "pypdf", "pdfplumber", "pikepdf",
    "pdf2docx",
    # 图片处理
    "PIL", "Pillow",
    # 数据处理
    "json", "csv", "re", "math", "statistics",
    "collections", "itertools", "functools",
    "datetime", "time", "hashlib", "base64",
}

# 禁止的内置函数：动态执行、反射（可绕过属性校验取回危险对象）、交互入口（pdb/help 可执行任意代码）
BLOCKED_BUILTINS = {
    "exec", "eval", "compile", "__import__",
    "getattr", "setattr", "delattr", "vars", "globals", "locals",
    "breakpoint", "help", "input",
}

# 禁止访问的属性名：进程创建、反序列化、FFI、模块句柄等危险能力的入口
# 按 AST 属性名精确匹配，别名赋值（o = shutil.os）与字符串拼接都绕不过
FORBIDDEN_ATTRS = {
    "system", "popen",
    "execv", "execve", "execl", "execle", "execlp", "execlpe", "execvp", "execvpe",
    "spawnv", "spawnve", "spawnl", "spawnlp", "spawnvp", "spawnlpe", "spawnvpe",
    "posix_spawn", "posix_spawnp", "startfile", "fork", "forkpty",
    "load", "read_pickle", "recursiveImport", "build_and_import_extension",
    "CDLL", "PyDLL", "pythonapi", "ctypes",
    "os", "sys", "modules", "importlib", "import_module", "builtins", "subprocess",
}

MAX_OUTPUT_SIZE = 1 * 1024 * 1024  # 1MB 输出限制

# ── 执行层约束（审计钩子）─────────────────────────────────────
# AST 校验拦的是"写法"，无法穷举库模块树里通向 os/sys 的别名链。这里在"效果"层兜底：
# 代码执行期间，进程创建 / 网络 / FFI 一律禁止；文件写入只允许发生在工作目录内，
# 文件读取除工作目录外仅放行解释器与已安装库自身的文件、以及 PDF/图片类文档。
PROCESS_EVENTS = {
    "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty",
    "os.startfile", "subprocess.Popen", "_winapi.CreateProcess",
}
PATH_EVENTS = {
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.truncate",
    "shutil.rmtree", "shutil.move", "shutil.copyfile",
}
DOCUMENT_SUFFIXES = (
    ".pdf", ".xps", ".oxps", ".epub", ".mobi", ".fb2", ".cbz", ".svg",
    ".png", ".jpg", ".jpeg", ".jp2", ".jpx", ".j2k", ".tif", ".tiff", ".bmp", ".gif", ".webp",
)
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

_guard = threading.local()  # 仅约束当前正在执行用户代码的线程，不影响宿主进程的其他线程
_hook_installed = False


def _realpath(path) -> str:
    return os.path.realpath(os.fsdecode(path))


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _audit_hook(event, args):
    if not getattr(_guard, "active", False):
        return
    if event in PROCESS_EVENTS or event.startswith(("ctypes.", "socket.")):
        raise PermissionError(f"exec_python 禁止的操作: {event}")
    if event == "open":
        path, mode, flags = args
        if isinstance(path, int):  # 已打开的文件描述符，不涉及新路径
            return
        real = _realpath(path)
        writing = ((isinstance(mode, str) and any(c in mode for c in "wax+"))
                   or (isinstance(flags, int) and flags & WRITE_FLAGS))
        if writing:
            allowed = _under(real, _guard.jail)
        else:
            allowed = (_under(real, _guard.jail) or real in _guard.extra_reads
                       or any(_under(real, root) for root in _guard.read_roots)
                       or real.lower().endswith(DOCUMENT_SUFFIXES))
        if not allowed:
            raise PermissionError(
                f"exec_python 禁止{'写入' if writing else '读取'}工作目录之外的文件: {real}")
    elif event in PATH_EVENTS:
        for path in args:
            if isinstance(path, (str, bytes)) and not _under(_realpath(path), _guard.jail):
                raise PermissionError(f"exec_python 禁止操作工作目录之外的路径: {os.fsdecode(path)}")


def validate_semantics(code: str) -> None:
    """AST 语义校验：import 仅限白名单模块，禁止访问 FORBIDDEN_ATTRS 与私有属性。

    子串黑名单可被别名赋值（o = shutil.os）和字符串拼接（'sub' + 'process'）绕过，
    这里按语法树节点判断，不依赖源码文本。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise ValueError(f"代码语法错误: {e}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_MODULES:
                    raise ValueError(f"禁止 import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in ALLOWED_MODULES:
                raise ValueError(f"禁止 import: {node.module}")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                raise ValueError(f"禁止属性: {node.attr}")
            if node.attr.startswith("_"):
                raise ValueError(f"禁止访问私有属性: {node.attr}")
        elif isinstance(node, ast.Name) and node.id in BLOCKED_BUILTINS:
            raise ValueError(f"禁止使用: {node.id}")


def safe_import(name, *args, **kwargs):
    """安全导入：只允许白名单中的模块"""
    top_level = name.split(".")[0]
    if top_level not in ALLOWED_MODULES:
        raise ImportError(
            f"模块 '{name}' 不在允许列表中。"
            f"允许的模块: {', '.join(sorted(ALLOWED_MODULES))}"
        )
    return builtins.__import__(name, *args, **kwargs)


def handler(params):
    """执行用户提供的 Python 代码片段。

    Args:
        params: dict，包含：
            - code (str): 要执行的 Python 代码
            - timeout (int): 超时秒数，默认 120
            - working_dir (str): 工作目录，默认系统临时目录
            - variables (dict): 预注入的变量

    Returns:
        dict: 执行结果
    """
    import io
    import signal
    import traceback

    code = params.get("code", "")
    if not code or not code.strip():
        raise ValueError("'code' 参数不能为空")

    timeout = params.get("timeout", 120)
    working_dir = params.get("working_dir") or tempfile.gettempdir()
    variables = params.get("variables", {})

    # 安全检查：AST 语义校验
    validate_semantics(code)

    # 切换工作目录
    original_dir = os.getcwd()
    os.makedirs(working_dir, exist_ok=True)
    os.chdir(working_dir)

    # 构建安全的执行环境
    safe_builtins = {}
    for name in dir(builtins):
        if name not in BLOCKED_BUILTINS and not name.startswith("_"):
            safe_builtins[name] = getattr(builtins, name)
    safe_builtins["__import__"] = safe_import

    global _hook_installed
    if hasattr(sys, "addaudithook"):
        if not _hook_installed:
            sys.addaudithook(_audit_hook)
            _hook_installed = True
    else:
        # 无审计钩子时无法约束文件访问，直接移除 open
        safe_builtins.pop("open", None)
    safe_builtins["__builtins__"] = safe_builtins

    # 预注入常用模块和变量
    exec_globals = {
        "__builtins__": safe_builtins,
        "__name__": "__main__",
    }

    # 注入用户变量
    if isinstance(variables, dict):
        exec_globals.update(variables)

    # 执行层约束的边界：工作目录即文件读写的活动范围
    _guard.jail = os.path.realpath(working_dir)
    _guard.read_roots = {os.path.realpath(p) for p in (
        sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, *sys.path) if p}

    # 捕获 stdout
    captured_stdout = io.StringIO()
    captured_stderr = io.StringIO()

    # 设置超时
    timed_out = False
    _use_sigalrm = hasattr(signal, "SIGALRM")
    old_handler = None

    if _use_sigalrm:
        # Unix: 使用 SIGALRM
        def timeout_handler(signum, frame):
            nonlocal timed_out
            timed_out = True
            raise TimeoutError(f"代码执行超时（{timeout}秒）")
        old_handler = signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(timeout)
    else:
        # Windows: 使用 threading.Timer 中断主线程
        import threading
        import ctypes

        def _win_timeout():
            nonlocal timed_out
            timed_out = True
            # 向主线程注入 KeyboardInterrupt 以中断执行
            try:
                # 使用 c_ulonglong 以兼容 64 位 Windows（c_ulong 在 Windows 上只有 32 位）
                tid = threading.main_thread().ident
                ctypes.pythonapi.PyThreadState_SetAsyncExc(
                    ctypes.c_ulonglong(tid),
                    ctypes.py_object(TimeoutError),
                )
            except Exception:
                pass

        _timer = threading.Timer(timeout, _win_timeout)
        _timer.daemon = True
        _timer.start()

    exec_error = None
    exec_traceback = None
    return_value = None

    try:
        # 重定向 stdout/stderr
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = captured_stdout
        sys.stderr = captured_stderr

        try:
            # 代码写入临时脚本文件，由 runpy 加载执行；安全 builtins、预注入变量与 result 变量的语义不变
            with tempfile.NamedTemporaryFile('w', suffix='.py', encoding='utf-8', delete=False) as f:
                f.write(code)
                script_path = f.name
            _guard.extra_reads = {os.path.realpath(script_path)}
            _guard.active = True
            try:
                ns = runpy.run_path(script_path, run_name="__main__", init_globals=exec_globals)
            finally:
                _guard.active = False
                os.remove(script_path)

            # 检查是否有 result 变量作为返回值
            if "result" in ns:
                return_value = ns["result"]
        except TimeoutError as e:
            exec_error = str(e) if str(e) else f"代码执行超时（{timeout}秒）"
        except Exception as e:
            exec_error = str(e)
            exec_traceback = traceback.format_exc()
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
    finally:
        # 恢复工作目录和信号/定时器
        os.chdir(original_dir)
        if _use_sigalrm:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)
        else:
            _timer.cancel()

    # 构建结果
    stdout_text = captured_stdout.getvalue()
    stderr_text = captured_stderr.getvalue()

    # 限制输出大小
    if len(stdout_text) > MAX_OUTPUT_SIZE:
        stdout_text = stdout_text[:MAX_OUTPUT_SIZE] + f"\n... [输出被截断，超过 {MAX_OUTPUT_SIZE // 1024}KB 限制]"
    if len(stderr_text) > MAX_OUTPUT_SIZE:
        stderr_text = stderr_text[:MAX_OUTPUT_SIZE] + "\n... [输出被截断]"

    result = {
        "success": exec_error is None,
        "stdout": stdout_text,
        "stderr": stderr_text,
    }

    if return_value is not None:
        try:
            # 尝试 JSON 序列化 result 变量
            import json
            json.dumps(return_value)  # 测试是否可序列化
            result["return_value"] = return_value
        except (TypeError, ValueError):
            result["return_value"] = str(return_value)

    if exec_error:
        result["error"] = exec_error
        if exec_traceback:
            result["traceback"] = exec_traceback

    # 收集执行过程中创建的文件
    if working_dir != tempfile.gettempdir():
        created_files = []
        for f in os.listdir(working_dir):
            fpath = os.path.join(working_dir, f)
            if os.path.isfile(fpath):
                created_files.append({
                    "path": fpath,
                    "size": os.path.getsize(fpath),
                })
        if created_files:
            result["created_files"] = created_files

    return result


if __name__ == "__main__":
    from pdfkit.base import main
    main(handler, params_schema=PARAMS, description=DESCRIPTION)
