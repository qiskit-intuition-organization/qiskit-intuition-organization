"""Restricted teaching sandbox for learner-written Qiskit code.

Layers of protection:

1. Static AST checks: only allowlisted modules may be imported, dangerous
   builtins are unavailable, and dunder / module-escape attribute access is
   rejected before anything runs.
2. Process isolation: code runs in a fresh Python process with a wall-clock timeout,
   a CPU limit, a memory cap and a minimal environment that holds no secrets.
3. An audit hook in that process (``sandbox_guard``) refuses system files,
   process spawns, sockets and writes outside its own folder, however the
   learner reached them. The worker reports back in plain JSON, never pickle.
4. This server process is made undumpable on Linux, so its environment cannot
   be read through /proc even by a worker that gets past everything else.

Pure-Python sandboxing is best-effort; do not expose this to untrusted users
without an additional OS-level boundary (container, seccomp, etc.).
"""

import ast
import contextlib
import re
import io
import base64
import binascii
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import traceback

os.environ.setdefault("MPLCONFIGDIR", os.path.join(tempfile.gettempdir(), "qiskit-intuition-mpl"))

try:  # Optional: the Vercel backend omits matplotlib to keep its bundle small.
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    plt = None
import numpy as np
import qiskit
from qiskit import QuantumCircuit
from qiskit.quantum_info import Statevector

from backend.core import sandbox_guard

sandbox_guard.make_process_undumpable()

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 15
MAX_OUTPUT_CHARS = 20_000
MAX_FIGURES = 8
# Byte caps on returned images and on the worker's whole result file, so one
# program cannot push hundreds of megabytes through the shared backend.
MAX_FIGURE_BYTES = 2 * 1024 ** 2
MAX_TOTAL_FIGURE_BYTES = 6 * 1024 ** 2
MAX_RESULT_BYTES = 12 * 1024 ** 2
# The worker may write no single file larger than this (its result, or its own
# stderr). The worker folder is deleted after every run.
MAX_WORKER_FILE_BYTES = MAX_RESULT_BYTES + 4 * 1024 ** 2
# How much of a crashed worker's stderr is shown.
CRASH_DETAIL_CHARS = 2000
# Extra memory a learner program may allocate beyond the interpreter's own
# footprint. Stops one heavy program from exhausting a small shared host.
MEMORY_HEADROOM_BYTES = 1024 ** 3
# Keep numerical libraries single-threaded so concurrent learners share CPUs fairly.
_SINGLE_THREAD_ENV = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "RAYON_NUM_THREADS": "1",
}

# Only these top-level packages may be imported by learner code.
ALLOWED_MODULES = {
    "qiskit", "qiskit_aer", "numpy", "matplotlib", "math", "cmath", "random",
    "itertools", "functools", "collections", "fractions", "decimal", "statistics",
    "typing", "dataclasses", "copy", "string", "re", "operator", "json", "time",
}

BLOCKED_CALLS = {
    "eval", "exec", "compile", "open", "__import__", "getattr", "setattr",
    "delattr", "globals", "locals", "vars", "breakpoint", "input",
}

# Attribute names that reach the OS, the interpreter, or the filesystem
# (e.g. ``matplotlib.os`` or ``np.loadtxt``).
BLOCKED_ATTRS = {
    "os", "sys", "subprocess", "shutil", "socket", "importlib", "builtins",
    "pathlib", "io", "ctypes", "pickle", "marshal", "signal", "threading",
    "multiprocessing", "system", "popen", "spawn", "fork",
    "load", "loads", "loadtxt", "genfromtxt", "fromfile", "tofile", "memmap",
    "save", "savez", "savez_compressed", "savetxt", "savefig", "ctypeslib",
    # str.format templates walk attributes ("{0.__init__.__globals__}") at run
    # time, out of reach of the AST check. f-strings are checked, so they stay.
    "format", "format_map", "vformat", "Formatter",
    # Library helpers that open a path the learner names. The audit hook in the
    # worker stops these anyway; refusing them here gives a clearer message.
    "DataSource", "fromregex", "recfromcsv", "recfromtxt", "from_qasm_file",
    "rc_params_from_file", "rc_file", "open", "imread", "get_sample_data",
    # Attribute access by string, out of reach of this check.
    "attrgetter", "methodcaller",
    # Raw memory views that can read or rewrite any part of the process.
    "as_strided", "stride_tricks",
    # The QASM parsers read include files in Rust, below the audit hook.
    "qasm2", "qasm3", "from_qasm_str", "qasm",
    # The real builtins under other names, and attribute access by string.
    "bltns", "getattr", "setattr", "delattr", "eval", "exec", "vars", "globals",
    "locals", "breakpoint",
    # Frames, code objects and tracebacks lead back to this module's globals and
    # the real builtins; gc, inspect and friends hand out any live object.
    "f_back", "f_globals", "f_builtins", "f_locals", "f_code", "f_trace", "f_lineno",
    "gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "ag_code",
    "tb_frame", "tb_next", "co_code", "co_consts", "co_names",
    "currentframe", "getframe", "settrace", "getouterframes", "getinnerframes",
    "gc", "get_objects", "get_referrers", "get_referents", "inspect", "getmembers",
    "enum", "types", "logging", "dill", "pointers", "importlib", "modules",
    "get_type_hints", "ForwardRef", "sympify", "parse_expr", "literal_eval",
    # singledispatch evaluates string annotations; these build classes or set
    # attributes from names chosen at run time, out of reach of this check.
    "singledispatch", "singledispatchmethod", "update_wrapper", "wraps",
    "make_dataclass", "new_class",
    # numpy.testing.measure() exec()s a string in the caller's namespace, which
    # skips every check above; f2py compiles and loads native code.
    "testing", "rundocs", "f2py", "distutils",
    # SimpleNamespace (re-exported by qiskit_aer) and qiskit's from_dict helpers set
    # attributes named at run time; a numpy __array_interface__ set that way reads
    # and writes raw memory. psutil changes the server process's priority and limits.
    "SimpleNamespace", "CircuitHeader", "backend_utils", "from_dict", "psutil",
}
# Metaclasses (ABCMeta, NamedTupleMeta, ...) build classes from a dict of names
# chosen at run time, like a three-argument type().
METACLASS_SUFFIXES = ("Meta", "MetaClass", "Metaclass")
FORMAT_ATTRS = {"format", "format_map"}

# The only parts of this process's environment the worker needs. Everything
# else (account secrets, database tokens, API keys) stays out of its reach.
CHILD_ENV_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "MPLCONFIGDIR",
)

# Dunder attributes learners legitimately read.
ALLOWED_DUNDERS = {"__name__", "__doc__", "__version__", "__init__", "__len__"}
# Special methods a learner's own class may define. Others are refused: numpy
# reads raw memory at any address a class's __array_interface__ names.
ALLOWED_METHOD_DUNDERS = ALLOWED_DUNDERS | {
    "__repr__", "__str__", "__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__",
    "__hash__", "__bool__", "__call__", "__iter__", "__next__", "__contains__",
    "__getitem__", "__setitem__", "__delitem__", "__add__", "__radd__", "__sub__",
    "__rsub__", "__mul__", "__rmul__", "__matmul__", "__rmatmul__", "__truediv__",
    "__rtruediv__", "__floordiv__", "__mod__", "__pow__", "__neg__", "__pos__",
    "__abs__", "__invert__", "__and__", "__or__", "__xor__", "__enter__", "__exit__",
    "__post_init__", "__rfloordiv__", "__rmod__", "__rpow__", "__rand__", "__ror__",
    "__rxor__", "__iadd__", "__isub__", "__imul__", "__imatmul__", "__itruediv__",
    "__ifloordiv__", "__imod__", "__ipow__", "__iand__", "__ior__", "__ixor__",
    "__round__", "__float__", "__int__", "__complex__",
}
# Dunder names inside string literals ("__main__" is the usual one).
_DUNDER_IN_TEXT = re.compile(r"__\w+__")
# Text may mention any special method a learner may define, e.g. a docstring on __repr__.
ALLOWED_TEXT_DUNDERS = ALLOWED_METHOD_DUNDERS | {"__main__", "__sandbox__"}

BLOCKED_KEYWORDS = {"filename", "file", "fname"}

_orig_import = __import__


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name.split(".")[0] not in ALLOWED_MODULES:
        raise ImportError(f"Security Restriction: Module '{name}' is not available in the sandbox.")
    return _orig_import(name, globals, locals, fromlist, level)


SAFE_BUILTINS = {
    "__import__": _safe_import,
    "__build_class__": __build_class__,
    "__name__": "__sandbox__",
    "abs": abs, "all": all, "any": any, "bin": bin, "bool": bool,
    "callable": callable, "chr": chr, "complex": complex, "dict": dict,
    "divmod": divmod, "enumerate": enumerate, "filter": filter, "float": float,
    "format": format, "frozenset": frozenset, "hasattr": hasattr, "hash": hash,
    "hex": hex, "int": int, "isinstance": isinstance, "issubclass": issubclass,
    "iter": iter, "len": len, "list": list, "map": map, "max": max, "min": min,
    "next": next, "object": object, "oct": oct, "ord": ord, "pow": pow,
    "print": print, "property": property, "range": range, "repr": repr,
    "reversed": reversed, "round": round, "set": set, "slice": slice,
    "sorted": sorted, "staticmethod": staticmethod, "classmethod": classmethod,
    "str": str, "sum": sum, "super": super, "tuple": tuple, "type": type, "zip": zip,
    "True": True, "False": False, "None": None,
    "Exception": Exception, "ArithmeticError": ArithmeticError,
    "AssertionError": AssertionError, "AttributeError": AttributeError,
    "ImportError": ImportError, "IndexError": IndexError, "KeyError": KeyError,
    "NameError": NameError, "NotImplementedError": NotImplementedError,
    "RuntimeError": RuntimeError, "StopIteration": StopIteration,
    "TypeError": TypeError, "ValueError": ValueError,
    "ZeroDivisionError": ZeroDivisionError,
}


def _safe_type(obj, *more):
    """``type(x)`` for learners: no class building, and no metaclasses.

    Three-argument ``type()`` (or a metaclass called the same way) builds a
    class from names made at run time, which the AST check cannot see.
    """
    if more:
        raise TypeError("Security Restriction: building classes with type() is not available "
                        "in the sandbox. Use a class statement instead.")
    found = type(obj)
    if issubclass(found, type):
        raise TypeError("Security Restriction: the type of a class is not available in the sandbox.")
    return found


SAFE_BUILTINS["type"] = _safe_type


def _is_private(name: str) -> bool:
    """Library internals (``random._os`` is ``os``) are walled off; lessons never need them."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _blocked_name(name: str) -> bool:
    return name in BLOCKED_ATTRS or _is_private(name) or name.endswith(METACLASS_SUFFIXES)


def _blocked_path(dotted: str) -> bool:
    return any(_blocked_name(part) for part in dotted.split("."))


def _forbidden_dunder(dotted: str) -> bool:
    """A dunder anywhere in a name or import path, other than the few learners read.

    ``from numpy import __builtins__`` would hand over the real builtins.
    """
    return any(part.startswith("__") and part not in ALLOWED_DUNDERS for part in dotted.split("."))


def _is_dunder(name) -> bool:
    return isinstance(name, str) and name.startswith("__") and name.endswith("__")


_TYPE_PARAMS = tuple(getattr(ast, name) for name in ("TypeVar", "ParamSpec", "TypeVarTuple") if hasattr(ast, name))


def _bound_names(node) -> list:
    """Names a statement binds that the AST stores as plain strings, not Name nodes.

    In a class body, binding ``__array_interface__`` this way (``case __x__:``,
    ``import m as __x__``, ``except E as __x__``) makes it a special attribute.
    """
    if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler, *_TYPE_PARAMS)):
        return [node.name]
    if isinstance(node, ast.MatchMapping):
        return [node.rest]
    if isinstance(node, ast.alias):
        return [node.asname or node.name]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return node.names
    return []


def _definition_violation(node) -> str | None:
    """Names a learner defines, or reads through a pattern, rather than writes as an attribute."""
    for name in _bound_names(node):
        if name and _forbidden_dunder(name):
            return f"Security Restriction: Name '{name}' is prohibited in the sandbox."
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if _is_dunder(node.name) and node.name not in ALLOWED_METHOD_DUNDERS:
            return f"Security Restriction: Defining '{node.name}' is prohibited in the sandbox."
        if isinstance(node, ast.ClassDef) and node.keywords:
            return "Security Restriction: Class keywords such as 'metaclass=' are not available in the sandbox."
    elif isinstance(node, ast.arg):
        if node.arg.startswith("__") and node.arg not in ALLOWED_DUNDERS:
            return f"Security Restriction: Name '{node.arg}' is prohibited in the sandbox."
    elif isinstance(node, ast.keyword):
        if node.arg and node.arg.startswith("__") and node.arg not in ALLOWED_DUNDERS:
            return f"Security Restriction: Name '{node.arg}' is prohibited in the sandbox."
    elif isinstance(node, ast.MatchClass):
        # case object(name=x) reads obj.name: judge it as an attribute.
        for attr in node.kwd_attrs:
            if _blocked_name(attr) or (_is_dunder(attr) and attr not in ALLOWED_DUNDERS):
                return f"Security Restriction: Accessing '{attr}' is prohibited in the sandbox."
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        for found in _DUNDER_IN_TEXT.findall(node.value):
            if found not in ALLOWED_TEXT_DUNDERS:
                return f"Security Restriction: The name '{found}' is prohibited in the sandbox."
    return None


def _literal_keywords(node) -> bool:
    """A dict written out with plain text keys, which this check can read.

    Keys built at run time could name a dunder such as __array_interface__.
    """
    return isinstance(node, ast.Dict) and all(
        isinstance(key, ast.Constant) and isinstance(key.value, str) for key in node.keys
    )


def validate_code_safety(code_string: str):
    """Return an error message if the code uses anything outside the sandbox, else None."""
    try:
        tree = ast.parse(code_string)
    except SyntaxError as e:
        return f"Syntax Error: {e.msg} at line {e.lineno}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_MODULES:
                    return f"Security Restriction: Importing '{alias.name}' is not available in the sandbox."
                if _blocked_path(alias.name) or _forbidden_dunder(alias.name):
                    return f"Security Restriction: Importing '{alias.name}' is prohibited in the sandbox."
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module or node.module.split(".")[0] not in ALLOWED_MODULES:
                return f"Security Restriction: Importing from '{node.module}' is not available in the sandbox."
            if _blocked_path(node.module) or _forbidden_dunder(node.module):
                return f"Security Restriction: Importing from '{node.module}' is prohibited in the sandbox."
            for alias in node.names:
                if alias.name == "*":
                    return "Security Restriction: 'import *' is not available in the sandbox. Import the names you need."
                if _blocked_name(alias.name) or _forbidden_dunder(alias.name):
                    return f"Security Restriction: Importing '{alias.name}' is prohibited in the sandbox."
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_CALLS:
                return f"Security Restriction: Function '{node.func.id}()' is prohibited in the sandbox."
            for kw in node.keywords:
                if kw.arg in BLOCKED_KEYWORDS:
                    return f"Security Restriction: Writing files ('{kw.arg}=') is prohibited in the sandbox."
                if kw.arg is None and not _literal_keywords(kw.value):
                    return (
                        "Security Restriction: '**' in a call is only available with a dictionary "
                        "written out in full, for example f(**{'shots': 1024})."
                    )
        elif isinstance(node, ast.Attribute):
            attr = node.attr
            is_dunder = attr.startswith("__") and attr.endswith("__")
            if attr in FORMAT_ATTRS:
                return (
                    f"Security Restriction: '.{attr}()' is not available in the sandbox. "
                    'Use an f-string instead, for example f"{p:.3f}".'
                )
            if _blocked_name(attr) or (is_dunder and attr not in ALLOWED_DUNDERS):
                return f"Security Restriction: Accessing '{attr}' is prohibited in the sandbox."
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id not in ALLOWED_DUNDERS:
                return f"Security Restriction: Name '{node.id}' is prohibited in the sandbox."
        else:
            violation = _definition_violation(node)
            if violation:
                return violation

    return None


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + f"\n... output truncated after {MAX_OUTPUT_CHARS} characters"


def _figure_to_png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    return buf.getvalue()


def _run(code_string: str) -> dict:
    """Execute code in the current process and return a picklable result."""
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    existing_figs = set(plt.get_fignums()) if plt else set()

    # A single namespace so functions defined by the learner can see
    # module-level names (separate globals/locals breaks closures).
    namespace = {
        "__builtins__": SAFE_BUILTINS,
        "__name__": "__sandbox__",
        "np": np,
        "qiskit": qiskit,
        "QuantumCircuit": QuantumCircuit,
        "Statevector": Statevector,
    }
    if plt:
        namespace["plt"] = plt

    # Print numpy scalars as plain numbers (numpy 2 shows np.float64(...)).
    with contextlib.suppress(Exception):
        np.set_printoptions(legacy="1.25")

    success = True
    error_message = None
    with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
        try:
            exec(compile(code_string, "<sandbox>", "exec"), namespace)
        except MemoryError:
            success = False
            error_message = (
                f"Memory limit: the program tried to use more than about {MEMORY_HEADROOM_BYTES // 1024 ** 3} GB. "
                "Use fewer qubits or shots, or smaller arrays. (Each extra qubit doubles a statevector's size.)"
            )
        except Exception:
            success = False
            error_message = _truncate(traceback.format_exc())

    figures = []
    notes = []
    for num in sorted(set(plt.get_fignums()) - existing_figs) if plt else []:
        fig = plt.figure(num)
        if len(figures) < MAX_FIGURES:
            try:
                png = _figure_to_png(fig)
            except Exception:
                png = None
            if png is not None and (
                len(png) > MAX_FIGURE_BYTES or sum(map(len, figures)) + len(png) > MAX_TOTAL_FIGURE_BYTES
            ):
                notes.append(f"Figure {num} was not shown: the image is too large. Use a smaller figure or fewer points.")
            elif png is not None:
                figures.append(png)
        plt.close(num)

    return {
        "success": success,
        "stdout": _truncate(stdout_buffer.getvalue()),
        "stderr": _truncate("".join(note + "\n" for note in notes) + stderr_buffer.getvalue()),
        "error": error_message,
        "figures": figures,
    }


def _failure(message: str) -> dict:
    return {"success": False, "stdout": "", "stderr": message, "error": message, "figures": []}


def _read_result(path: str) -> dict:
    """Load the worker's JSON result, trusting nothing about its shape.

    Learner code shares the worker's folder, so it could overwrite this file.
    JSON can only ever carry data, and the checks below keep forged output to
    what the learner could have printed anyway.
    """
    try:
        # The learner could swap the file for a FIFO (open would block forever) or a
        # link to something else, so open it without following links or waiting,
        # and accept only a regular file of bounded size.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with open(fd, encoding="utf-8", closefd=True) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return _failure("The sandbox returned an unreadable result.")
            if info.st_size > MAX_RESULT_BYTES:
                return _failure("The program's output was too large to return.")
            data = json.load(handle)
        figures = data["figures"]
        valid = (
            isinstance(data["success"], bool)
            and isinstance(data["stdout"], str)
            and isinstance(data["stderr"], str)
            and (data["error"] is None or isinstance(data["error"], str))
            and isinstance(figures, list)
            and len(figures) <= MAX_FIGURES
            and all(isinstance(figure, str) for figure in figures)
        )
        if not valid:
            return _failure("The sandbox returned an unreadable result.")
        _note_kernel_guard(data.get("guard"))
        return {
            "success": data["success"],
            "stdout": _truncate(data["stdout"]),
            "stderr": _truncate(data["stderr"]),
            "error": None if data["error"] is None else _truncate(data["error"]),
            "figures": [base64.b64decode(figure, validate=True) for figure in figures],
        }
    except (OSError, ValueError, KeyError, TypeError, binascii.Error):
        return _failure("The sandbox returned an unreadable result.")


# What the most recent worker reported about its kernel layers (Linux only).
# Logged once per server process, never shown to learners.
KERNEL_GUARD: dict = {}
_GUARD_LOGGED = False


def _note_kernel_guard(guard) -> None:
    global KERNEL_GUARD, _GUARD_LOGGED
    layers = ("seccomp", "landlock")
    if not (isinstance(guard, dict) and all(isinstance(guard.get(layer), bool) for layer in layers)):
        return
    KERNEL_GUARD = {layer: guard[layer] for layer in layers}
    if sys.platform.startswith("linux") and not _GUARD_LOGGED:
        _GUARD_LOGGED = True
        state = " ".join(f"{layer}={'on' if KERNEL_GUARD[layer] else 'off'}" for layer in layers)
        reason = guard.get("seccomp_reason")
        if not KERNEL_GUARD["seccomp"] and isinstance(reason, str) and reason:
            state += f" (seccomp: {' '.join(reason.split())[:200]})"
        logger.warning("sandbox kernel guard: %s", state)


def _crash_detail(handle) -> str:
    """The tail of the worker's stderr, read through this server's own descriptor.

    Reading by name would follow whatever the learner put there (a FIFO, a link).
    """
    try:
        end = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, end - 4 * CRASH_DETAIL_CHARS))
        return handle.read().decode("utf-8", "replace").strip()[-CRASH_DETAIL_CHARS:]
    except OSError:
        return ""


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _child_env() -> dict:
    """Environment for the worker: minimal, single-threaded, able to import what we can.

    Only the variables in CHILD_ENV_KEYS are passed on, so learner code never
    sees backend secrets. The worker gets this process's import path as
    PYTHONPATH: hosts that install packages at startup (Vercel) put them on
    this process's ``sys.path`` only, so a plain child would not find numpy.
    """
    env = {key: os.environ[key] for key in CHILD_ENV_KEYS if key in os.environ}
    env.update(_SINGLE_THREAD_ENV)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    paths = [_PROJECT_ROOT, *sys.path, *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path for path in paths if path))
    return env


def execute_notebook_code(code_string, timeout: float = DEFAULT_TIMEOUT_SECONDS):
    """Validate and run learner code in a fresh, time-limited Python process.

    A new interpreter per run (rather than ``fork``) is deliberate: forking the
    multi-threaded app server deadlocks once Qiskit's Rust thread pool has been
    used (e.g. by ``transpile``), and a fresh process never inherits app state.

    Returns a dict with ``success``, ``stdout``, ``stderr``, ``error`` and
    ``figures`` (a list of PNG images as bytes).
    """
    security_violation = validate_code_safety(code_string)
    if security_violation:
        return _failure(security_violation)
    return _run_in_worker(code_string, timeout)


def _run_in_worker(code_string: str, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict:
    """Run already-validated code in a fresh, locked-down Python process."""
    env = _child_env()
    with tempfile.TemporaryDirectory(prefix="qi-sandbox-") as workdir:
        env["TMPDIR"] = workdir
        result_path = os.path.join(workdir, "result.json")
        # Learner code can write to the worker's raw streams (a generator's finally
        # runs after the sandbox restores them). Never read those into this process's
        # memory: stdout is discarded and stderr goes to an unnamed temporary file,
        # which RLIMIT_FSIZE caps at MAX_WORKER_FILE_BYTES.
        with tempfile.TemporaryFile() as stderr_file:
            try:
                subprocess.run(
                    [sys.executable, "-m", "backend.core.notebook_engine", result_path, str(timeout)],
                    input=code_string,
                    text=True,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    timeout=timeout,
                    cwd=workdir,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                return _failure(
                    f"Timeout: execution exceeded {timeout:g} seconds and was stopped. "
                    "Check for infinite loops or reduce the number of shots/qubits."
                )
            if not os.path.lexists(result_path):
                detail = _crash_detail(stderr_file)
                return _failure("The sandbox process exited unexpectedly (possibly out of memory).\n" + detail)
        return _read_result(result_path)


def _current_address_space() -> int | None:
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmSize:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


def _limit_memory(timeout: float) -> None:
    """Cap this process at its current size plus MEMORY_HEADROOM_BYTES (POSIX only)."""
    try:
        import resource
    except ImportError:  # Windows: rely on the timeout alone
        return
    current = _current_address_space()
    if current is not None:
        limit = current + MEMORY_HEADROOM_BYTES
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    cpu = int(timeout) + 2
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_WORKER_FILE_BYTES, MAX_WORKER_FILE_BYTES))


def _worker_main(result_path: str, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> None:
    code_string = sys.stdin.read()
    seccomp = landlock = False
    try:
        _limit_memory(timeout)
        # From here on the kernel refuses to start programs and to open files
        # outside the sandbox (Linux), and only the worker's own folder can be written.
        seccomp = sandbox_guard.lock_down_process()
        landlock = sandbox_guard.confine_files([os.getcwd()])
        sandbox_guard.install([os.getcwd()])
        result = _run(code_string)
    except Exception:
        result = _failure(traceback.format_exc())
    result = {
        **result,
        "figures": [base64.b64encode(png).decode("ascii") for png in result["figures"]],
        "guard": {"seccomp": seccomp, "landlock": landlock, "seccomp_reason": sandbox_guard.SECCOMP_FAILURE},
    }
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle)


if __name__ == "__main__":
    _worker_main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_TIMEOUT_SECONDS)
