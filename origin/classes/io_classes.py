from .base_classes import *

class ExecNode(ASTNode):
    """Embedded string evaluation/command."""
    def __init__(self, code):
        super().__init__()
        self.code = code
    def __repr__(self):
        return f"ExecNode({self.code!r})"

class LangNode(ASTNode):
    """Embedded code block in a foreign language (py, rust, ...).

    ``lang`` is the source language tag ("py", "rust", …) and ``code`` is
    the raw source text. New languages can be added by handling a new
    ``lang`` value in the compiler (to_byte.py) and the AST interpreter
    (interpreter/gen_expr.py) without touching the parser or the node class.
    """
    def __init__(self, code, lang="py"):
        super().__init__()
        self.code = code
        self.lang = lang
    def __repr__(self):
        return f"LangNode({self.code!r}, lang={self.lang!r})"
    
class CommandNode(ASTNode):
    def __init__(self, command, flags=None):
        super().__init__()
        self.command = command
        self.flags = flags if flags is not None else []
        # backward-compat alias (interpreter historically used .params)
        self.params = self.flags
    def __repr__(self):
        return f"CommandNode({self.command!r}, {self.flags!r})"

class OpenNode(ASTNode):
    """File open statement: open <path-expr>, <mode-expr> as <name>.

    ``name`` is the alias the handle is bound to; ``path`` and ``type``
    (mode, e.g. "r"/"w"/"a") are expression nodes so plain strings,
    f-strings, variables, and concatenation all work.
    """
    def __init__(self, name, path, _type):
        super().__init__()
        self.name = name
        self.path = path
        self.type = _type
    def __repr__(self):
        return f"OpenNode({self.name}, {self.path}, {self.type})"

class PrintNode(ASTNode):
    """Print statement."""
    def __init__(self, expr):
        super().__init__()
        self.expr = expr
    def __repr__(self):
        return f"PrintNode({self.expr})"

class InputNode(ASTNode):
    """User input request."""
    def __init__(self, prompt=None):
        super().__init__()
        self.prompt = prompt
    def __repr__(self):
        return f"InputNode({self.prompt})"

class ImportNode(ASTNode):
    """Library import."""
    def __init__(self, name):
        super().__init__()
        self.name = name  
    def __repr__(self):
        return f"ImportNode({self.name})"

class ImportFromNode(ASTNode):
    """'from ... import' statement."""
    def __init__(self, name, lib):
        super().__init__()
        self.name = name
        self.lib = lib
    def __repr__(self):
        return f"ImportFromNode({self.name}, {self.lib})"

class ImportAsNode(ASTNode):
    """'import ... as' statement."""
    def __init__(self, name, alias):
        super().__init__()
        self.name = name
        self.alias = alias
    def __repr__(self):
        return f"ImportAsNode({self.name}, {self.alias})"

class ReadNode(ASTNode):
    """Converts file to string"""
    def __init__(self, file, count):
        super().__init__()
        self.file = file
        self.count = count
    def __repr__(self):
        return f"ReadNode({self.file}, {self.count})"

class WriteNode(ASTNode):
    """Writes to a file"""
    def __init__(self, file, contents):
        super().__init__()
        self.file = file
        self.contents = contents
    def __repr__(self):
        return f"WriteNode({self.file}, {self.contents})"

class AppendNode(ASTNode):
    """Writes to a file"""
    def __init__(self, file, contents):
        super().__init__()
        self.file = file
        self.contents = contents
    def __repr__(self):
        return f"WriteNode({self.file}, {self.contents})"

class CopyNode(ASTNode):
    """Copy operation (copy variable value)."""
    def __init__(self, src, dst):
        super().__init__()
        self.src = src
        self.dst = dst
    def __repr__(self):
        return f"CopyNode({self.src}, {self.dst})"

class MoveNode(ASTNode):
    """Move operation (move variable value, clear source)."""
    def __init__(self, src, dst):
        super().__init__()
        self.src = src
        self.dst = dst
    def __repr__(self):
        return f"MoveNode({self.src}, {self.dst})"

class AddrExprNode(ASTNode):
    """'addr <expr>' — returns the memory address (id) of the value of <expr>."""
    def __init__(self, expr):
        super().__init__()
        self.expr = expr
    def __repr__(self):
        return f"AddrExprNode({self.expr})"

class SizeofNode(ASTNode):
    """'sizeof <expr>' — returns the size in bytes of the value of <expr>."""
    def __init__(self, expr):
        super().__init__()
        self.expr = expr
    def __repr__(self):
        return f"SizeofNode({self.expr})"

class PeekNode(ASTNode):
    """'peek <addr>' — reads one byte from a memory address."""
    def __init__(self, address):
        super().__init__()
        self.address = address
    def __repr__(self):
        return f"PeekNode({self.address})"

class PokeNode(ASTNode):
    """'poke <addr>, <value>' — writes one byte to a memory address."""
    def __init__(self, address, value):
        super().__init__()
        self.address = address
        self.value = value
    def __repr__(self):
        return f"PokeNode({self.address}, {self.value})"

class PackNode(ASTNode):
    """'pack <format>, <value> [...]' — packs values into bytes per format string."""
    def __init__(self, fmt, values):
        super().__init__()
        self.fmt = fmt
        self.values = values
    def __repr__(self):
        return f"PackNode({self.fmt}, {self.values})"

class UnpackNode(ASTNode):
    """'unpack <format>, <bytes>' — unpacks bytes into values per format string."""
    def __init__(self, fmt, bytes_val):
        super().__init__()
        self.fmt = fmt
        self.bytes_val = bytes_val
    def __repr__(self):
        return f"UnpackNode({self.fmt}, {self.bytes_val})"

class SyscallNode(ASTNode):
    """'syscall <number>, <arg> [...]' — makes a system call."""
    def __init__(self, number, args):
        super().__init__()
        self.number = number
        self.args = args
    def __repr__(self):
        return f"SyscallNode({self.number}, {self.args})"

class CallAddrNode(ASTNode):
    """'call_addr <address>' — calls a function at a memory address."""
    def __init__(self, address):
        super().__init__()
        self.address = address
    def __repr__(self):
        return f"CallAddrNode({self.address})"
