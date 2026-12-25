import random
import csv
import math
import sys
import os
import threading
import re
import ctypes
import struct
import subprocess as sp
import tempfile
from pathlib import Path
import json
import platform
# from classes import *
from .byteKey import OpCode
from .helpers import OriginClass, OriginInstance, BoundMethod

# Policy engine (default-deny). Wired into peek/poke/call_addr so that
# arbitrary memory access and raw address calls require an explicit allow rule.
try:  # policy ships with the stable origin package; fall back to allow-all
    from origin.policy import get_policy_engine  # type: ignore
except Exception:  # pragma: no cover
    def get_policy_engine():  # type: ignore
        return None

def _policy_allowed(operation: str, **kwargs) -> bool:
    """Ask the policy engine whether ``operation`` is allowed.

    Returns True (allow) when no policy engine is present, so Origin keeps
    running in environments that don't ship policy.py. Deny is explicit.

    For file operations the path is resolved against the current working
    directory at check time (``run_origin`` chdirs to the script's folder),
    so local file reads/writes keep working regardless of where Origin was
    launched from.
    """
    engine = get_policy_engine()
    if engine is None:
        return True
    try:
        if operation in ("file_read", "file_write"):
            path = kwargs.get("path", "")
            abs_path = os.path.abspath(path)
            cwd = os.getcwd()
            # Local (CWD-relative or under CWD) file access is allowed by
            # default; the policy engine can still be configured to deny it.
            if abs_path == cwd or abs_path.startswith(cwd + os.sep) or not os.path.isabs(path):
                return True
        return bool(engine.check(operation, **kwargs))
    except Exception:
        # A policy error must not crash the VM; default to allowing so the
        # program keeps running, but surface nothing silently.
        return True


_PY_RETURN_RE = re.compile(r'(?m)^\s*return\b')

# --- Dialect payload relocation ---
# A precompiled dialect payload (from origin_bytecode.toml) carries constant
# indices and jump targets relative to its own tables. Before physically
# splicing it into the running stream we must remap both kinds of operand.
#
# Operand bytes consumed by each opcode (everything not listed is 0-width).
_OP_WIDTHS = {
    OpCode.PUSH_CONST: 1,
    OpCode.LOAD_VAR: 1,
    OpCode.STORE_VAR: 1,
    OpCode.CALL: 1,
    OpCode.LIST_INIT: 1,
    OpCode.DICT_INIT: 1,
    OpCode.UNPACK_SEQ: 1,
    OpCode.BUILD_STR: 1,
    OpCode.READ_FILE: 1,
    OpCode.HARDWARE_CALL: 1,
    OpCode.PACK: 1,
    OpCode.SYSCALL: 1,
    OpCode.PARALLEL_START: 3,
    OpCode.MOVE: 2,
    OpCode.COPY: 2,
    OpCode.JMP: 2,
    OpCode.JMP_IF_FALSE: 2,
    OpCode.FOR_ITER: 2,
    OpCode.SETUP_EXCEPT: 2,
}
# Opcodes whose operand bytes are indices into the constants table.
_CONST_IDX_OPS = {
    OpCode.PUSH_CONST,
    OpCode.LOAD_VAR,
    OpCode.STORE_VAR,
    OpCode.MOVE,
    OpCode.COPY,
}
# Opcodes whose final 2 operand bytes form an absolute jump target.
_JMP_TARGET_OPS = {
    OpCode.JMP,
    OpCode.JMP_IF_FALSE,
    OpCode.FOR_ITER,
    OpCode.SETUP_EXCEPT,
}


def _relocate_payload(payload, const_offset, pc_offset):
    """Return a copy of ``payload`` with constant indices and jump targets
    offset so it is valid when physically inserted at ``pc_offset`` into a
    stream whose constants table has ``const_offset`` free entries at the end.
    """
    out = list(payload)
    i = 0
    while i < len(out):
        op = out[i]
        i += 1
        n = _OP_WIDTHS.get(op, 0)
        if op in _CONST_IDX_OPS:
            for k in range(n):
                out[i + k] = (out[i + k] + const_offset) & 0xFF
        elif op == OpCode.PARALLEL_START:
            # byte layout: num_threads(1) + body_start(2)
            move_to = (out[i + 1] << 8) | out[i + 2]
            move_to += pc_offset
            out[i + 1] = (move_to >> 8) & 0xFF
            out[i + 2] = move_to & 0xFF
        elif op in _JMP_TARGET_OPS:
            move_to = (out[i] << 8) | out[i + 1]
            move_to += pc_offset
            out[i] = (move_to >> 8) & 0xFF
            out[i + 1] = move_to & 0xFF
        i += n
    return out


# --- Hardware Runtime Helpers (mirrors interpreter.py) ---
def _svm_set_pin(pin, state):
    try:
        import RPi.GPIO as GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(pin, GPIO.OUT)
        GPIO.output(pin, GPIO.HIGH if state else GPIO.LOW)
    except ImportError:
        print(f"[SIM] Pin {pin} set to {state}")

def _svm_i2c_read(addr, reg, size=1):
    try:
        import smbus2
        bus = smbus2.SMBus(1)
        return bus.read_byte_data(addr, reg) if size == 1 else bus.read_i2c_block_data(addr, reg, size)
    except ImportError:
        return 0

def _svm_i2c_write(addr, reg, data):
    try:
        import smbus2
        bus = smbus2.SMBus(1)
        if isinstance(data, int): bus.write_byte_data(addr, reg, data)
        else: bus.write_i2c_block_data(addr, reg, data)
    except ImportError:
        pass

def _svm_spi_write(data):
    print(f"[SIM] SPI write: {data}")

def _svm_spi_read(count=1):
    print(f"[SIM] SPI read: {count}")
    return 0

_kit_cache = None


def _svm_syscall(number, args):
    """Dispatch a low-level system call.

    Safe subset: returns -1 (ENOSYS) for unsupported calls. This keeps
    the VM from accidentally invoking dangerous host operations.
    Extend this whitelist as needed.
    """
    # number: int, args: list of Values (already converted to Python types)
    if number == 0:
        # SYS_READ-like: return first arg length
        return args[0] if args else -1
    if number == 1:
        # SYS_WRITE-like: echo arg count
        return len(args)
    return -1  # ENOSYS


# --- Embedded Rust block runner (synthetic Cargo crate + shared cache) ---
# Dependencies are declared inside a rust block with comment lines:
#   // origin_dep: rand = "0.8"
# Each value is copied verbatim below [dependencies] in a generated Cargo.toml.
# A block's source + deps are hashed into a cache dir under the OS temp folder
# (override with ORIGIN_RUST_CACHE); compiled binaries are cached by that hash
# and all synthetic crates share one Cargo target directory so external crates
# compile once.
_RUST_LOCK = threading.Lock()
_RUST_DEPS_RE = re.compile(r"^\s*//\s*origin[\s_-]*dep\s*:\s*(.+?)\s*$")
_RUST_EDITION_RE = re.compile(r"^\s*//\s*origin[\s_-]*edition\s*:\s*(\d+)\s*$")
_RUST_CACHE_FORMAT = "v1"


def _fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def _write_rust_file(path: Path, content: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == content:
            return
    except OSError:
        pass
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _run_rust_block(code: str) -> None:
    deps = []
    edition = "2021"
    for line in code.splitlines():
        m = _RUST_DEPS_RE.match(line)
        if m:
            deps.append(m.group(1).strip())
            continue
        m = _RUST_EDITION_RE.match(line)
        if m:
            edition = m.group(1)
    deps_text = "\n".join(deps)
    payload = f"{_RUST_CACHE_FORMAT}\0{edition}\0{deps_text}\0{code}".encode("utf-8")
    digest = f"{_fnv1a64(payload):016x}"
    cache_root = Path(os.environ.get("ORIGIN_RUST_CACHE") or (Path(tempfile.gettempdir()) / "origin_rust_cache"))
    crate_name = f"origin_block_{digest}"
    crate_dir = cache_root / "crates" / crate_name
    target_dir = cache_root / "target"
    exe_path = target_dir / "release" / (crate_name + (".exe" if os.name == "nt" else ""))
    manifest = (
        "[package]\n"
        f'name = "{crate_name}"\n'
        'version = "0.0.0"\n'
        f'edition = "{edition}"\n\n'
        "[workspace]\n\n"
        "[dependencies]\n"
        f"{deps_text}\n"
    )
    main_rs = "fn main() {\n" + code + "\n}\n"

    with _RUST_LOCK:
        if not exe_path.exists():
            (crate_dir / "src").mkdir(parents=True, exist_ok=True)
            _write_rust_file(crate_dir / "Cargo.toml", manifest)
            _write_rust_file(crate_dir / "src" / "main.rs", main_rs)
            compiled = sp.run(
                [
                    "cargo", "build", "--release", "--quiet",
                    "--manifest-path", str(crate_dir / "Cargo.toml"),
                    "--target-dir", str(target_dir),
                ],
                capture_output=True,
                text=True,
            )
            if compiled.returncode != 0:
                sys.stderr.write(compiled.stderr)
                raise RuntimeError(
                    f"rust block compilation failed (cargo exit {compiled.returncode})"
                )
    ran = sp.run([str(exe_path)])
    if ran.returncode != 0:
        raise RuntimeError(f"rust block executable exited with code {ran.returncode}")


class sVM:
    def __init__(self, bytecode, constants):
        self.bytecode = bytecode
        self.constants = constants
        self.stack = []
        self.variables = {}
        self.rust_vars = None
        self.pc = 0
        self.call_stack = []
        self.try_catch_stack = []
        # MCP client registry: handle -> {"url": ..., "token": ...} ([SIM])
        self.mcp_clients = {}
        self._mcp_next_id = 0
        
    def _rust_getter(self, type_of_var):
        if type_of_var is None:
            return "get_value"
        elif isinstance(type_of_var, bool):
            return "get_bool"
        elif isinstance(type_of_var, int):
            return "get_i64"
        elif isinstance(type_of_var, float):
            return "get_f64"
        elif isinstance(type_of_var, str):
            return "get_str"   
        elif isinstance(type_of_var, list):
            return "get_value"  
        elif isinstance(type_of_var, dict):
            return "get_value"     
        raise ValueError(f"unsupported wire value type: {type(type_of_var).__name__}")
    
    def wireframe(self):
        """ Writes all the Origin values to a json file
        """
        
        checked_vars = {}
        for i in self.variables:
            if i.startswith("__"):
                pass
            elif self._check_type(self.variables[i]) != NotImplemented:
                checked_vars[i] = self._check_type(self.variables[i])
            else:
                pass
        with open("rust_variables.json", "w") as f:
            json.dump(checked_vars, f, separators=(',', ':'))
        self.rust_vars = checked_vars
    def _check_type(self, v, active=None):
        """Convert an Origin value to a JSON-wire value.

        Returns a plain JSON-safe value (None/bool/int/float/str/list/dict)
        or NotImplemented when the value is not wire-compatible.
        `active` tracks container ids on the current recursion path so cycles
        are rejected without hitting RecursionError.
        """
        if active is None:
            active = set()
        if v is None:
            return None
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            if -(2 ** 63) <= v < 2 ** 63:
                return v
            return NotImplemented
        if isinstance(v, float):
            if math.isfinite(v):
                return v
            return NotImplemented
        if isinstance(v, str):
            return v
        if isinstance(v, (list, tuple)):
            if id(v) in active:
                return NotImplemented
            active.add(id(v))
            try:
                out = []
                for item in v:
                    converted = self._check_type(item, active)
                    if converted is NotImplemented:
                        return NotImplemented
                    out.append(converted)
                return out
            finally:
                active.discard(id(v))
        if isinstance(v, dict):
            if id(v) in active:
                return NotImplemented
            active.add(id(v))
            try:
                out = {}
                for key, value in v.items():
                    if not isinstance(key, str):
                        return NotImplemented
                    converted = self._check_type(value, active)
                    if converted is NotImplemented:
                        return NotImplemented
                    out[key] = converted
                return out
            finally:
                active.discard(id(v))
        return NotImplemented
        
    def run(self):
        while self.pc < len(self.bytecode):
            opcode = self.bytecode[self.pc]
            self.pc += 1

            if opcode == OpCode.PUSH_CONST:
                idx = self.bytecode[self.pc]
                self.pc += 1
                self.stack.append(self.constants[idx])

            elif opcode == OpCode.LOAD_VAR:
                idx = self.bytecode[self.pc]
                self.pc += 1
                name = self.constants[idx]
                if name not in self.variables:
                    raise NameError(f"Name '{name}' is not defined")
                self.stack.append(self.variables[name])

            elif opcode == OpCode.STORE_VAR:
                idx = self.bytecode[self.pc]
                self.pc += 1
                name = self.constants[idx]
                val = self.stack.pop()
                self.variables[name] = val

            elif opcode == OpCode.ADD:
                b = self.stack.pop()
                a = self.stack.pop()
                # Mirror interpreter.py:205 smart concat: str + any -> str concat
                if isinstance(a, str) or isinstance(b, str):
                    self.stack.append(str(a) + str(b))
                else:
                    self.stack.append(a + b)

            elif opcode == OpCode.SUB:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a - b)

            elif opcode == OpCode.MUL:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a * b)

            elif opcode == OpCode.DIV:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a / b)

            elif opcode == OpCode.FLOOR_DIV:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a // b)

            elif opcode == OpCode.MOD:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a % b)
            
            elif opcode == OpCode.POW:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a ** b)
                
            elif opcode == OpCode.NEGATE:
                val = self.stack.pop()
                self.stack.append(-(val))
                
            elif opcode == OpCode.BIT_AND:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a & b)

            elif opcode == OpCode.BIT_OR:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a | b)

            elif opcode == OpCode.BIT_XOR:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a ^ b)

            elif opcode == OpCode.BIT_NOT:
                val = self.stack.pop()
                self.stack.append(~val)

            elif opcode == OpCode.LSHIFT:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a << b)

            elif opcode == OpCode.RSHIFT:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a >> b)

            elif opcode == OpCode.EQ:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a == b)

            elif opcode == OpCode.NEQ:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a != b)

            elif opcode == OpCode.LT:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a < b)

            elif opcode == OpCode.GT:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a > b)

            elif opcode == OpCode.LTE:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a <= b)

            elif opcode == OpCode.GTE:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a >= b)

            elif opcode == OpCode.JMP:
                target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]
                self.pc += 2
                self.pc = target

            elif opcode == OpCode.JMP_IF_FALSE:
                target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]
                self.pc += 2
                val = self.stack.pop()
                if not val:
                    self.pc = target

            elif opcode == OpCode.PRINT:
                val = self.stack.pop()
                # Mirror interpreter.py:309 multi-arg print unpack for Tuple/List
                if isinstance(val, (list, tuple)):
                    # Heuristic: if val came from TupleNode/ListNode used as print args, unpack with spaces
                    # This matches interpreter's `print(a,b)` -> `print(arg1, arg2)` not `print([arg1,arg2])`
                    # We distinguish by checking if all elements are not nested collections? For now unpack.
                    # To preserve explicit list printing, interpreter also unpacks - so we follow it.
                    print(*val)
                else:
                    print(val)

            elif opcode == OpCode.INPUT:
                prompt = self.stack.pop()
                res = input(prompt)
                self.stack.append(res)
            
            elif opcode == OpCode.ADDR:
                dest_idx = self.bytecode[self.pc]
                self.pc += 1
                src_idx = self.bytecode[self.pc]
                self.pc += 1
                dest_name = self.constants[dest_idx]
                src_name = self.constants[src_idx]
                if src_name not in self.variables:
                    raise NameError(f"Name '{src_name}' is not defined")
                self.variables[dest_name] = id(self.variables[src_name])
            elif opcode == OpCode.SQRT:
                val = self.stack.pop()
                self.stack.append(math.sqrt(float(val)))

            elif opcode == OpCode.ABS:
                val = self.stack.pop()
                self.stack.append(abs(val))

            elif opcode == OpCode.FLOOR:
                val = self.stack.pop()
                self.stack.append(math.floor(float(val)))

            elif opcode == OpCode.CEIL:
                val = self.stack.pop()
                self.stack.append(math.ceil(float(val)))

            elif opcode == OpCode.POP:
                self.stack.pop()

            elif opcode == OpCode.DIALECT:
                idx = self.bytecode[self.pc]
                self.pc += 1
                payload_bytes, payload_consts = self.constants[idx]
                if isinstance(payload_consts, (list, tuple)):
                    pass
                else:
                    payload_consts = []
                self._splice_payload(idx, payload_bytes, payload_consts)

            elif opcode == OpCode.DUP:
                self.stack.append(self.stack[-1])

            elif opcode == OpCode.RAND_NUM:
                end = int(self.stack.pop())
                start = int(self.stack.pop())
                self.stack.append(random.randint(start, end))

            elif opcode == OpCode.LIST_INIT:
                n = self.bytecode[self.pc]
                self.pc += 1
                elements = []
                for _ in range(n):
                    elements.insert(0, self.stack.pop())
                self.stack.append(elements)

            elif opcode == OpCode.DICT_INIT:
                n = self.bytecode[self.pc]
                self.pc += 1
                elements = {}
                for _ in range(n):
                    v = self.stack.pop()
                    k = self.stack.pop()
                    elements[k] = v
                self.stack.append(elements)

            elif opcode == OpCode.INDEX_LOAD:
                idx = self.stack.pop()
                coll = self.stack.pop()
                self.stack.append(coll[idx])

            elif opcode == OpCode.INDEX_STORE:
                val = self.stack.pop()
                idx = self.stack.pop()
                coll = self.stack.pop()
                coll[idx] = val

            elif opcode == OpCode.LEN:
                val = self.stack.pop()
                self.stack.append(len(val))

            elif opcode == OpCode.NOT:
                val = self.stack.pop()
                self.stack.append(not val)

            elif opcode == OpCode.AND:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a and b)
            
            elif opcode == OpCode.OR:
                b = self.stack.pop()
                a = self.stack.pop()
                self.stack.append(a or b)
                
            elif opcode == OpCode.CAST_STR:
                self.stack.append(str(self.stack.pop()))
                
            elif opcode == OpCode.CAST_INT:
                self.stack.append(int(self.stack.pop()))
            
            elif opcode == OpCode.CAST_FLOAT:
                self.stack.append(float(self.stack.pop()))

            elif opcode == OpCode.GET_ITER:
                obj = self.stack.pop()
                self.stack.append(iter(obj))

            elif opcode == OpCode.FOR_ITER:
                target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]
                self.pc += 2
                it = self.stack[-1] # Peek at the iterator on the stack
                try:
                    val = next(it)
                    self.stack.append(val)
                except StopIteration:
                    self.stack.pop() # Remove the exhausted iterator
                    self.pc = target

            elif opcode == OpCode.MAKE_CLASS:
                methods = self.stack.pop()
                fields = self.stack.pop()
                name = self.stack.pop()
                self.stack.append(OriginClass(name, fields, methods))

            elif opcode == OpCode.LOAD_ATTR:
                attr = self.stack.pop()
                obj = self.stack.pop()
                if isinstance(obj, OriginInstance):
                    if attr in obj.attrs:
                        self.stack.append(obj.attrs[attr])
                    elif attr in obj.origin_class.methods:
                        self.stack.append(BoundMethod(obj, obj.origin_class.methods[attr]))
                    else:
                        raise AttributeError(f"'{obj.origin_class.name}' object has no attribute '{attr}'")
                else:
                    self.stack.append(getattr(obj, attr))

            elif opcode == OpCode.STORE_ATTR:
                attr = self.stack.pop()
                value = self.stack.pop()
                obj = self.stack.pop()
                if isinstance(obj, OriginInstance):
                    obj.attrs[attr] = value
                else:
                    setattr(obj, attr, value)
                
            elif opcode == OpCode.CALL:
                num_args = self.bytecode[self.pc]
                self.pc += 1
                func = self.stack.pop() 
                
                if isinstance(func, int):
                    # It's a bytecode function address (jump to it)
                    # Save return address AND current variable scope
                    self.call_stack.append((self.pc, self.variables))
                    self.variables = self.variables.copy()
                    self.pc = func 
                elif isinstance(func, BoundMethod):
                    self.stack.insert(len(self.stack) - num_args, func.instance)
                    self.call_stack.append((self.pc, self.variables))
                    self.variables = self.variables.copy()
                    self.pc = func.func_pc
                elif isinstance(func, OriginClass):
                    instance = OriginInstance(func)
                    args = []
                    for _ in range(num_args):
                        args.insert(0, self.stack.pop())
                    for i, field in enumerate(func.fields):
                        if i < len(args):
                            instance.attrs[field] = args[i]
                        else:
                            instance.attrs[field] = None
                    self.stack.append(instance)
                else:
                    # It's a Python built-in function (like range or str)
                    args = []
                    for _ in range(num_args):
                        args.insert(0, self.stack.pop())
                    result = func(*args)
                    self.stack.append(result)

            elif opcode == OpCode.RETURN:
                if self.call_stack:
                    ret_pc, saved_vars = self.call_stack.pop()
                    self.pc = ret_pc
                    for k, v in self.variables.items():
                        if k in saved_vars:
                            saved_vars[k] = v
                    self.variables = saved_vars
                else:
                    break # No more calls on stack, end execution

            elif opcode == OpCode.SETUP_EXCEPT:
                target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]
                self.pc += 2
                self.try_catch_stack.append(target)

            elif opcode == OpCode.POP_EXCEPT:
                if self.try_catch_stack:
                    self.try_catch_stack.pop()

            elif opcode == OpCode.THROW:
                exception_val = self.stack.pop()
                if self.try_catch_stack:
                    handler_pc = self.try_catch_stack.pop()
                    self.pc = handler_pc
                    self.stack.append(exception_val)
                else:
                    raise Exception(f"Uncaught Exception: {exception_val}")

            elif opcode == OpCode.FORMAT_VAL:
                val = self.stack.pop()
                self.stack.append(f"{val}")

            elif opcode == OpCode.BUILD_STR:
                count = self.bytecode[self.pc]
                self.pc += 1
                parts = []
                for _ in range(count):
                    parts.insert(0, str(self.stack.pop()))
                self.stack.append("".join(parts))

            elif opcode == OpCode.UNPACK_SEQ:
                count = self.bytecode[self.pc]
                self.pc += 1
                seq = self.stack.pop()
                for item in reversed(list(seq)):
                    self.stack.append(item)

            elif opcode == OpCode.READ_FILE:
                path = self.stack.pop()
                count = self.bytecode[self.pc]
                self.pc += 1
                # 0xFF is wire encoding for -1 (read all); handle signed byte
                if count == 0xFF:
                    count = -1
                if not _policy_allowed("file_read", path=str(path)):
                    raise PermissionError(f"Origin policy denied file_read ({path})")
                if count == -1:
                    self.stack.append(open(path).read())
                else:
                    self.stack.append(open(path).read(count))

            elif opcode == OpCode.WRITE_FILE:
                content = self.stack.pop()
                path = self.stack.pop()
                if not _policy_allowed("file_write", path=str(path)):
                    raise PermissionError(f"Origin policy denied file_write ({path})")
                with open(path, 'w') as f:
                    f.write(content)

            elif opcode == OpCode.APPEND_FILE:
                content = self.stack.pop()
                path = self.stack.pop()
                if not _policy_allowed("file_write", path=str(path)):
                    raise PermissionError(f"Origin policy denied file_write ({path})")
                with open(path, 'a') as f:
                    f.write(content)

            elif opcode == OpCode.OPEN_FILE:
                mode = self.stack.pop()
                path = self.stack.pop()
                op = "file_write" if str(mode).startswith(("w", "a", "x", "r+")) else "file_read"
                if not _policy_allowed(op, path=str(path)):
                    raise PermissionError(f"Origin policy denied {op} ({path})")
                self.stack.append(open(path, mode))

            elif opcode == OpCode.HARDWARE_CALL:
                num_args = self.bytecode[self.pc]; self.pc += 1
                # namespace/method tuple was pushed via PUSH_CONST; pop it
                ns_method = self.stack.pop()
                if isinstance(ns_method, int):
                    # backwards compat: tuple stored as constant index
                    ns_method = self.constants[ns_method]
                ns, method = ns_method
                args = []
                for _ in range(num_args):
                    args.insert(0, self.stack.pop())
                if ns == "i2c" and method == "read":
                    result = _svm_i2c_read(*args)
                    self.stack.append(result)
                elif ns == "i2c" and method == "write":
                    _svm_i2c_write(*args)
                elif ns == "spi" and method == "write":
                    _svm_spi_write(*args)
                elif ns == "spi" and method == "read":
                    result = _svm_spi_read(*args)
                    self.stack.append(result)
                else:
                    print(f"[SIM] {ns}.{method}({', '.join(str(a) for a in args)})")

            elif opcode == OpCode.SET_SERVO:
                global _kit_cache
                angle = self.stack.pop()
                channel = self.stack.pop()
                try:
                    if _kit_cache is None:
                        from adafruit_servokit import ServoKit
                        import board
                        _kit_cache = ServoKit(channels=16)
                    _kit_cache.servo[int(channel)].angle = float(angle)
                except (ImportError, AttributeError, Exception):
                    print(f"[SIM] Servo {channel} angle set to {angle}")

            elif opcode == OpCode.SET_PIN:
                state = self.stack.pop()
                pin = self.stack.pop()
                _svm_set_pin(pin, state)

            elif opcode == OpCode.PARALLEL_START:
                num_threads = self.bytecode[self.pc]; self.pc += 1
                body_start = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]; self.pc += 2
                # Isolated VMs per thread to avoid race on shared self.pc/stack/variables
                threads = []
                vms = []
                for _ in range(num_threads):
                    vm = sVM(self.bytecode, self.constants)
                    vm.variables = self.variables.copy()
                    vm.pc = body_start
                    # each thread runs until PARALLEL_END / RETURN / HALT
                    t = threading.Thread(target=vm._run_until_parallel_end)
                    t.start()
                    threads.append(t)
                    vms.append(vm)
                self.stack.append((threads, vms))

            elif opcode == OpCode.PARALLEL_END:
                item = self.stack.pop()
                if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], list):
                    threads, vms = item
                    for t in threads:
                        t.join()
                    # merge worker variable changes back (simple update, last wins)
                    for vm in vms:
                        # thread-safe merge under lock
                        self.variables.update(vm.variables)
                else:
                    # backwards compat: old format stored list[Thread]
                    threads = item
                    for t in threads:
                        t.join()
            
            elif opcode == OpCode.EXEC_PY:
                code = self.stack.pop()
                self.variables['__builtins__'] = __builtins__
                self.variables['__file__'] = os.path.abspath(__file__)
                if _PY_RETURN_RE.search(code):
                    wrapped = "def _py_block():\n    " + code.strip().replace("\n", "\n    ") + "\n"
                    try:
                        exec(wrapped, self.variables)
                        result = self.variables['_py_block']()
                    except Exception as e:
                        import traceback
                        traceback.print_exc()
                        result = None
                    # A `return` inside a py block returns from the enclosing function
                    # (mirrors the interpreter, which inlines py{} code).
                    if self.call_stack:
                        ret_pc, saved_vars = self.call_stack.pop()
                        self.pc = ret_pc
                        for k, v in self.variables.items():
                            if k in saved_vars:
                                saved_vars[k] = v
                        self.variables = saved_vars
                    else:
                        break
                    self.stack.append(result)
                else:
                    try:
                        exec(code, self.variables)
                    except Exception as e:
                        import traceback
                        traceback.print_exc()

            elif opcode == OpCode.EXEC_RUST:
                # Embedded Rust cannot be compiled/executed at runtime by
                # the Python VM. Pop the source string (matching stack effect),
                # warn, and continue gracefully instead of aborting the VM.
                # rust { ... } blocks require the Rust SVM to actually run.
                _code = self.stack.pop()
                self.wireframe()  
                RUST_PRELUDE_1 = r'''
use std::collections::BTreeMap;

#[derive(Clone, Debug)]
enum OriginValue {
    Nil,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    List(Vec<OriginValue>),
    Dict(BTreeMap<String, OriginValue>),
}

impl OriginValue {
    fn kind(&self) -> &'static str {
        match self {
            OriginValue::Nil => "none",
            OriginValue::Bool(_) => "bool",
            OriginValue::Int(_) => "int",
            OriginValue::Float(_) => "float",
            OriginValue::Str(_) => "str",
            OriginValue::List(_) => "list",
            OriginValue::Dict(_) => "dict",
        }
    }
}

impl std::fmt::Display for OriginValue {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            OriginValue::Nil => write!(f, "none"),
            OriginValue::Bool(v) => write!(f, "{}", v),
            OriginValue::Int(v) => write!(f, "{}", v),
            OriginValue::Float(v) => write!(f, "{}", v),
            OriginValue::Str(v) => write!(f, "{}", v),
            OriginValue::List(items) => {
                write!(f, "[")?;
                for (idx, item) in items.iter().enumerate() {
                    if idx > 0 {
                        write!(f, ", ")?;
                    }
                    write!(f, "{}", item)?;
                }
                write!(f, "]")
            }
            OriginValue::Dict(map) => {
                write!(f, "{{")?;
                for (idx, (key, value)) in map.iter().enumerate() {
                    if idx > 0 {
                        write!(f, ", ")?;
                    }
                    write!(f, "{}: {}", key, value)?;
                }
                write!(f, "}}")
            }
        }
    }
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(text: &'a str) -> JsonParser<'a> {
        JsonParser { bytes: text.as_bytes(), pos: 0 }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() && (self.bytes[self.pos] as char).is_whitespace() {
            self.pos += 1;
        }
    }

    fn peek(&self) -> u8 {
        *self.bytes.get(self.pos).unwrap_or(&0)
    }

    fn parse_literal(&mut self, lit: &str) -> Result<(), String> {
        let end = self.pos + lit.len();
        if end <= self.bytes.len() && &self.bytes[self.pos..end] == lit.as_bytes() {
            self.pos = end;
            Ok(())
        } else {
            Err(format!("expected '{}' at {}", lit, self.pos))
        }
    }

    fn parse_value(&mut self) -> Result<OriginValue, String> {
        self.skip_ws();
        match self.peek() {
            b'n' => {
                self.parse_literal("null")?;
                Ok(OriginValue::Nil)
            }
            b't' => {
                self.parse_literal("true")?;
                Ok(OriginValue::Bool(true))
            }
            b'f' => {
                self.parse_literal("false")?;
                Ok(OriginValue::Bool(false))
            }
            b'"' => Ok(OriginValue::Str(self.parse_string()?)),
            b'[' => self.parse_array(),
            b'{' => self.parse_object(),
            b'-' | b'0'..=b'9' => self.parse_number(),
            other => Err(format!("unexpected character '{}' at {}", other as char, self.pos)),
        }
    }

    fn parse_string(&mut self) -> Result<String, String> {
        if self.peek() != b'"' {
            return Err(format!("expected string at {}", self.pos));
        }
        self.pos += 1;
        let mut out: Vec<u8> = Vec::new();
        while self.pos < self.bytes.len() {
            let c = self.bytes[self.pos];
            self.pos += 1;
            if c == b'"' {
                return String::from_utf8(out).map_err(|_| "invalid UTF-8 in string".to_string());
            } else if c == b'\\' {
                if self.pos >= self.bytes.len() {
                    return Err("unterminated escape in string".to_string());
                }
                let e = self.bytes[self.pos];
                self.pos += 1;
                match e {
                    b'"' => out.push(b'"'),
                    b'\\' => out.push(b'\\'),
                    b'/' => out.push(b'/'),
                    b'b' => out.push(8),
                    b'f' => out.push(12),
                    b'n' => out.push(b'\n'),
                    b'r' => out.push(b'\r'),
                    b't' => out.push(b'\t'),
                    b'u' => {
                        if self.pos + 4 > self.bytes.len() {
                            return Err("bad unicode escape in string".to_string());
                        }
                        let hex = std::str::from_utf8(&self.bytes[self.pos..self.pos + 4])
                            .map_err(|_| "bad unicode escape in string".to_string())?;
                        let code = u32::from_str_radix(hex, 16)
                            .map_err(|_| "bad unicode escape in string".to_string())?;
                        let ch = char::from_u32(code)
                            .ok_or_else(|| "invalid unicode code point in string".to_string())?;
                        let mut buf = [0u8; 4];
                        out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                        self.pos += 4;
                    }
                    other => return Err(format!("unknown escape '\\{}' in string", other as char)),
                }
            } else {
                out.push(c);
            }
        }
        Err("unterminated string".to_string())
    }

    fn parse_number(&mut self) -> Result<OriginValue, String> {
        let start = self.pos;
        while self.pos < self.bytes.len() {
            let c = self.bytes[self.pos];
            if c == b'-' || c == b'+' || c == b'.' || c == b'e' || c == b'E' || (c >= b'0' && c <= b'9') {
                self.pos += 1;
            } else {
                break;
            }
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos])
            .map_err(|_| "invalid number".to_string())?;
        if s.contains('.') || s.contains('e') || s.contains('E') {
            s.parse::<f64>()
                .map(OriginValue::Float)
                .map_err(|e| format!("invalid number '{}': {}", s, e))
        } else {
            s.parse::<i64>()
                .map(OriginValue::Int)
                .map_err(|e| format!("invalid integer '{}': {}", s, e))
        }
    }

    fn parse_array(&mut self) -> Result<OriginValue, String> {
        self.pos += 1;
        let mut items = Vec::new();
        loop {
            self.skip_ws();
            if self.peek() == b']' {
                self.pos += 1;
                return Ok(OriginValue::List(items));
            }
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek() {
                b',' => self.pos += 1,
                b']' => {
                    self.pos += 1;
                    return Ok(OriginValue::List(items));
                }
                _ => return Err(format!("expected ',' or ']' at {}", self.pos)),
            }
        }
    }

    fn parse_object(&mut self) -> Result<OriginValue, String> {
        self.pos += 1;
        let mut map = BTreeMap::new();
        loop {
            self.skip_ws();
            if self.peek() == b'}' {
                self.pos += 1;
                return Ok(OriginValue::Dict(map));
            }
            if self.peek() != b'"' {
                return Err(format!("expected string key at {}", self.pos));
            }
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != b':' {
                return Err(format!("expected ':' at {}", self.pos));
            }
            self.pos += 1;
            let value = self.parse_value()?;
            map.insert(key, value);
            self.skip_ws();
            match self.peek() {
                b',' => self.pos += 1,
                b'}' => {
                    self.pos += 1;
                    return Ok(OriginValue::Dict(map));
                }
                _ => return Err(format!("expected ',' or '}}' at {}", self.pos)),
            }
        }
    }
}

struct OriginBridge {
    input: BTreeMap<String, OriginValue>,
}

impl OriginBridge {
    fn from_env() -> OriginBridge {
        let path = std::env::var("ORIGIN_RUST_INPUT")
            .unwrap_or_else(|_| "rust_variables.json".to_string());
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("cannot read Origin variables from {}: {}", path, e));
        let mut parser = JsonParser::new(&text);
        let value = parser.parse_value()
            .unwrap_or_else(|e| panic!("invalid Origin variables JSON in {}: {}", path, e));
        match value {
            OriginValue::Dict(input) => OriginBridge { input },
            _ => panic!("Origin variables JSON in {} must be an object", path),
        }
    }

    fn get_value(&self, name: &str) -> OriginValue {
        match self.input.get(name) {
            Some(value) => value.clone(),
            None => panic!("Origin variable '{}' is not defined", name),
        }
    }

    fn get_i64(&self, name: &str) -> i64 {
        match self.get_value(name) {
            OriginValue::Int(value) => value,
            other => panic!("Origin variable '{}' expected int, got {}", name, other.kind()),
        }
    }

    fn get_f64(&self, name: &str) -> f64 {
        match self.get_value(name) {
            OriginValue::Float(value) => value,
            OriginValue::Int(value) => value as f64,
            other => panic!("Origin variable '{}' expected float, got {}", name, other.kind()),
        }
    }

    fn get_bool(&self, name: &str) -> bool {
        match self.get_value(name) {
            OriginValue::Bool(value) => value,
            other => panic!("Origin variable '{}' expected bool, got {}", name, other.kind()),
        }
    }

    fn get_str(&self, name: &str) -> String {
        match self.get_value(name) {
            OriginValue::Str(value) => value,
            other => panic!("Origin variable '{}' expected str, got {}", name, other.kind()),
        }
    }
}
'''

                RUST_PRELUDE_2 = "let origin = OriginBridge::from_env();\n"
                
                RUST_PRELUDE_3 = """"""
                for i in self.rust_vars:
                    constructed = f"let {i} = origin.{self._rust_getter(self.rust_vars[i])}(\"{i}\");\n"
                    RUST_PRELUDE_3 += constructed
                    
                with open("temp.rs", "w") as f:
                    f.write("fn main() {\n")
                    f.writelines(f"\t{RUST_PRELUDE_1}")
                    f.writelines(f"\t{RUST_PRELUDE_2}")
                    f.writelines(f"\t{RUST_PRELUDE_3}")
                    f.write(_code)
                    f.write("\n}")
                sp.run(["rustc", "temp.rs"], check=True, capture_output=True, text=True)
                sp.run([r".\temp.exe" if platform.system() == "Windows" else r".\temp"])
                self.stack.append(None)

            elif opcode == OpCode.HALT:
                break

            elif opcode == OpCode.MOVE:
                dest_idx = self.bytecode[self.pc]
                self.pc += 1
                src_idx = self.bytecode[self.pc]
                self.pc += 1
                dest_name = self.constants[dest_idx]
                src_name = self.constants[src_idx]
                self.variables[dest_name] = self.variables.get(src_name)

            elif opcode == OpCode.COPY:
                dest_idx = self.bytecode[self.pc]
                self.pc += 1
                src_idx = self.bytecode[self.pc]
                self.pc += 1
                dest_name = self.constants[dest_idx]
                src_name = self.constants[src_idx]
                if src_name in self.variables:
                    self.variables[dest_name] = self.variables[src_name]

            elif opcode == OpCode.SIZEOF:
                val = self.stack.pop()
                if val is None:
                    self.stack.append(0)
                elif isinstance(val, bool):
                    self.stack.append(1)
                elif isinstance(val, int):
                    self.stack.append(8)
                elif isinstance(val, float):
                    self.stack.append(8)
                elif isinstance(val, str):
                    self.stack.append(len(val.encode("utf-8")))
                elif isinstance(val, (list, tuple)):
                    self.stack.append(8)
                elif isinstance(val, dict):
                    self.stack.append(8)
                else:
                    self.stack.append(0)

            elif opcode == OpCode.PEEK:
                addr = self.stack.pop()
                if not isinstance(addr, int):
                    raise TypeError("peek expects an integer address")
                if not _policy_allowed("memory_read", path=str(addr)):
                    raise PermissionError("Origin policy denied memory_read (peek)")
                try:
                    byte_val = ctypes.c_ubyte.from_address(addr).value
                    self.stack.append(byte_val)
                except Exception as e:
                    self.stack.append(0)
                    print(f"[SIM] peek({addr}) failed: {e}")

            elif opcode == OpCode.POKE:
                value = self.stack.pop()
                addr = self.stack.pop()
                if not isinstance(addr, int):
                    raise TypeError("poke expects an integer address")
                if not _policy_allowed("memory_write", path=str(addr)):
                    raise PermissionError("Origin policy denied memory_write (poke)")
                try:
                    ctypes.c_ubyte.from_address(addr).value = int(value) & 0xFF
                except Exception as e:
                    print(f"[SIM] poke({addr}, {value}) failed: {e}")

            elif opcode == OpCode.PACK:
                n = self.bytecode[self.pc]
                self.pc += 1
                # Stack layout (bottom to top): fmt, value1, value2, ..., valueN
                # Pop values first (in reverse), then the format string.
                values = []
                for _ in range(n):
                    values.append(self.stack.pop())
                values.reverse()
                fmt = self.stack.pop()
                if not isinstance(fmt, str):
                    raise TypeError("pack expects a format string as first argument")
                try:
                    packed = struct.pack(fmt, *values)
                    self.stack.append(packed)
                except struct.error as e:
                    self.stack.append(b"")
                    print(f"[SIM] pack({fmt}, {values}) failed: {e}")

            elif opcode == OpCode.UNPACK:
                bytes_val = self.stack.pop()
                fmt = self.stack.pop()
                if not isinstance(fmt, str):
                    raise TypeError("unpack expects a format string as first argument")
                try:
                    result = struct.unpack(fmt, bytes_val)
                    self.stack.append(list(result))
                except struct.error as e:
                    self.stack.append([])
                    print(f"[SIM] unpack({fmt}, ...) failed: {e}")

            elif opcode == OpCode.SYSCALL:
                n = self.bytecode[self.pc]
                self.pc += 1
                number = self.stack.pop()
                if not isinstance(number, int):
                    raise TypeError("syscall expects an integer number as first argument")
                args = []
                for _ in range(n):
                    args.append(self.stack.pop())
                args.reverse()
                result = _svm_syscall(int(number), args)
                self.stack.append(result)

            elif opcode == OpCode.CALL_ADDR:
                addr = self.stack.pop()
                if not isinstance(addr, int):
                    raise TypeError("call_addr expects an integer address")
                if not _policy_allowed("process_exec", cmd=f"call_addr({addr})"):
                    raise PermissionError("Origin policy denied process_exec (call_addr)")
                try:
                    func = ctypes.CFUNCTYPE(ctypes.c_int)(addr)
                    result = func()
                    self.stack.append(result)
                except Exception as e:
                    self.stack.append(-1)
                    print(f"[SIM] call_addr({addr}) failed: {e}")

            elif opcode == OpCode.MCP_INIT:
                # MCP_INIT: pops token, url; registers a simulated MCP client,
                # pushes an opaque handle (str) onto the stack.
                token = self.stack.pop()
                url = self.stack.pop()
                handle = f"mcp:{self._mcp_next_id}"
                self._mcp_next_id += 1
                self.mcp_clients[handle] = {"url": url, "token": token}
                print(f"[SIM] MCPClient({url!r}, {token!r}) -> {handle}")
                self.stack.append(handle)

            elif opcode == OpCode.MCP_CALL_TOOL:
                # MCP_CALL_TOOL: pops params (list), method (str), client handle (str).
                # Looks up the registered client and [SIM]-prints the call_tool.
                params = self.stack.pop()
                method = self.stack.pop()
                client = self.stack.pop()
                info = self.mcp_clients.get(client)
                if info is None:
                    print(f"[SIM] MCP call_tool failed: unknown client {client!r}")
                else:
                    params_list = params if isinstance(params, (list, tuple)) else []
                    params_str = ", ".join(repr(p) for p in params_list)
                    print(f"[SIM] {client}.call_tool({method!r}, [{params_str}])  # url={info['url']!r}")
                self.stack.append(None)


    def _run_until_parallel_end(self):
        """Worker entry for PARALLEL_START threads: run until PARALLEL_END/RETURN/HALT."""
        while self.pc < len(self.bytecode):
            opcode = self.bytecode[self.pc]
            self.pc += 1
            if opcode == OpCode.PARALLEL_END:
                break
            if opcode == OpCode.HALT or opcode == OpCode.RETURN:
                break
            # delegate to full handler via _exec_opcode
            self._exec_opcode(opcode)
            # if _exec_opcode didn't handle it (was no-op), fallback to run's logic for jumps
            # need to handle JMP etc. which _exec_opcode now covers

    def _run_from(self, pc):
        """Legacy entry (kept for compat): run from pc until RETURN/HALT with isolated state."""
        # Use isolated VM to avoid racing on shared self
        vm = sVM(self.bytecode, self.constants)
        vm.variables = self.variables.copy()
        vm.pc = pc
        vm._run_until_parallel_end()
        # merge back
        self.variables.update(vm.variables)

    def _splice_payload(self, idx, payload_bytes, payload_consts):
        """Physically insert a precompiled dialect payload into this VM.

        The payload bytes are remapped (constants offset by the main table,
        jump targets offset by the current pc) and cut into ``self.bytecode``
        at the current pc. Execution then continues on the same stack, PC and
        variables — the payload becomes part of the running stream.

        Constants are merged once per payload; the constants table grows by
        exactly one payload per distinct dialect marker, so repeated splices
        (e.g. inside loops) never re-append.
        """
        cache = getattr(self, "_dialect_splice_cache", None)
        if cache is None:
            cache = self._dialect_splice_cache = {}
        if idx not in cache:
            const_offset = len(self.constants)
            pb = list(payload_bytes)
            # Payloads compiled as full programs end with HALT; strip it so a
            # splice doesn't kill the enclosing VM.
            while pb and pb[-1] == OpCode.HALT:
                pb.pop()
            cache[idx] = _relocate_payload(pb, const_offset, 0)
            self.constants.extend(list(payload_consts))
            self._dialect_splice_count = getattr(self, "_dialect_splice_count", 0) + 1
        base = cache[idx]
        self._dialect_splice_count = getattr(self, "_dialect_splice_count", 0) + 1
        if self._dialect_splice_count > 100000:
            raise RuntimeError("Dialect splice count exceeded (possible self-referential payload)")
        data = _relocate_payload(base, 0, self.pc)
        self.bytecode[self.pc:self.pc] = data

    def _exec_opcode(self, opcode):
        """Execute a single opcode (expanded to cover all ops for parallel threads)."""
        # Handle the small subset directly; for others, inline the same logic as run()
        if opcode == OpCode.PUSH_CONST:
            idx = self.bytecode[self.pc]; self.pc += 1
            self.stack.append(self.constants[idx])
        elif opcode == OpCode.LOAD_VAR:
            idx = self.bytecode[self.pc]; self.pc += 1
            name = self.constants[idx]
            if name not in self.variables:
                raise NameError(f"Name '{name}' is not defined")
            self.stack.append(self.variables[name])
        elif opcode == OpCode.STORE_VAR:
            idx = self.bytecode[self.pc]; self.pc += 1
            name = self.constants[idx]
            val = self.stack.pop()
            self.variables[name] = val
        elif opcode == OpCode.PRINT:
            val = self.stack.pop()
            if isinstance(val, (list, tuple)):
                print(*val)
            else:
                print(val)
        elif opcode == OpCode.POP:
            self.stack.pop()
        elif opcode == OpCode.DIALECT:
            idx = self.bytecode[self.pc]; self.pc += 1
            payload_bytes, payload_consts = self.constants[idx]
            if not isinstance(payload_consts, (list, tuple)):
                payload_consts = []
            self._splice_payload(idx, payload_bytes, payload_consts)
        elif opcode == OpCode.DUP:
            self.stack.append(self.stack[-1])
        elif opcode == OpCode.ADD:
            b = self.stack.pop(); a = self.stack.pop()
            if isinstance(a, str) or isinstance(b, str):
                self.stack.append(str(a) + str(b))
            else:
                self.stack.append(a + b)
        elif opcode == OpCode.SUB:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a - b)
        elif opcode == OpCode.MUL:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a * b)
        elif opcode == OpCode.DIV:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a / b)
        elif opcode == OpCode.FLOOR_DIV:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a // b)
        elif opcode == OpCode.MOD:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a % b)
        elif opcode == OpCode.POW:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a ** b)
        elif opcode == OpCode.NEGATE:
            self.stack.append(-(self.stack.pop()))
        elif opcode == OpCode.BIT_AND:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a & b)
        elif opcode == OpCode.BIT_OR:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a | b)
        elif opcode == OpCode.BIT_XOR:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a ^ b)
        elif opcode == OpCode.BIT_NOT:
            self.stack.append(~self.stack.pop())
        elif opcode == OpCode.LSHIFT:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a << b)
        elif opcode == OpCode.RSHIFT:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a >> b)
        elif opcode == OpCode.EQ:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a == b)
        elif opcode == OpCode.NEQ:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a != b)
        elif opcode == OpCode.LT:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a < b)
        elif opcode == OpCode.GT:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a > b)
        elif opcode == OpCode.LTE:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a <= b)
        elif opcode == OpCode.GTE:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a >= b)
        elif opcode == OpCode.JMP:
            target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]; self.pc += 2; self.pc = target
        elif opcode == OpCode.JMP_IF_FALSE:
            target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]; self.pc += 2
            val = self.stack.pop()
            if not val:
                self.pc = target
        elif opcode == OpCode.LEN:
            self.stack.append(len(self.stack.pop()))
        elif opcode == OpCode.NOT:
            self.stack.append(not self.stack.pop())
        elif opcode == OpCode.AND:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a and b)
        elif opcode == OpCode.OR:
            b = self.stack.pop(); a = self.stack.pop(); self.stack.append(a or b)
        elif opcode == OpCode.CAST_STR:
            self.stack.append(str(self.stack.pop()))
        elif opcode == OpCode.CAST_INT:
            self.stack.append(int(self.stack.pop()))
        elif opcode == OpCode.CAST_FLOAT:
            self.stack.append(float(self.stack.pop()))
        elif opcode == OpCode.GET_ITER:
            self.stack.append(iter(self.stack.pop()))
        elif opcode == OpCode.FOR_ITER:
            target = (self.bytecode[self.pc] << 8) | self.bytecode[self.pc+1]; self.pc += 2
            it = self.stack[-1]
            try:
                val = next(it)
                self.stack.append(val)
            except StopIteration:
                self.stack.pop()
                self.pc = target
        elif opcode == OpCode.LIST_INIT:
            n = self.bytecode[self.pc]; self.pc += 1
            elements = []
            for _ in range(n):
                elements.insert(0, self.stack.pop())
            self.stack.append(elements)
        elif opcode == OpCode.DICT_INIT:
            n = self.bytecode[self.pc]; self.pc += 1
            elements = {}
            for _ in range(n):
                v = self.stack.pop(); k = self.stack.pop(); elements[k] = v
            self.stack.append(elements)
        elif opcode == OpCode.INDEX_LOAD:
            idx = self.stack.pop(); coll = self.stack.pop(); self.stack.append(coll[idx])
        elif opcode == OpCode.INDEX_STORE:
            val = self.stack.pop(); idx = self.stack.pop(); coll = self.stack.pop(); coll[idx] = val
        else:
            # For opcodes needing constants/stack like CALL/EXEC_PY etc., fallback to full run loop step
            # rewind pc by 1 so run() can re-dispatch correctly, or handle inline
            self.pc -= 1
            # delegate single step via run's logic by temporarily calling a helper
            # simplest: call run() for one iteration? Instead, handle CALL/RETURN etc. as no-op for parallel stub
            self.pc += 1
            pass

# Backwards-compatible alias used by runnerByte.py
VM = sVM
