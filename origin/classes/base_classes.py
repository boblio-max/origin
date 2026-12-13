class ASTNode:
    """Abstract base type for AST nodes."""
    def __init__(self, line=None):
        self.line = line

class ProgramNode(ASTNode):
    """Root program tree consisting of global execution statements."""
    def __init__(self, statements):
        super().__init__()
        self.statements = statements
    def __repr__(self):
        return f"ProgramNode({self.statements})"

class BlockNode(ASTNode):
    """Structured block containing multiple statements."""
    def __init__(self, statements):
        super().__init__()
        self.statements = statements
    def __repr__(self):
        return f"BlockNode({self.statements})"

class FlagNode(ASTNode):
    """Flag node for control flow (break, continue)."""
    def __init__(self, flag_type):
        super().__init__()
        self.flag_type = flag_type
    def __repr__(self):
        return f"FlagNode({self.flag_type})"