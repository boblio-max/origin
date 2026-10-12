# Origin Dialects — Authoring Spec

How to write `origin.toml` mappings, why they exist, and how they execute.
Source of truth is code, not this doc: `origin/dialect.py`,
`origin/parser/stmt.py`, `origin/bc/to_byte.py`, `origin/runner.py`.
(This file is ported from the dev repo's `origin_dialect.md`; dev paths there
use the dev code folder where this repo uses `origin/`.)

## 1. Why dialects exist

Dialects let users write a short/foreign line that compiles to real Origin
source. Motivation: shorthand (`p x` for `print x`), typed-declaration sugar
(`x:5` for `let x:int = 5`), or domain DSLs — without forking the lexer,
parser, or VM. Mappings are data (one text file), unlimited in number, and
expand inline so they share the program's constant table and control flow.

Mental model: **you write the RIGHT side, Origin runs the LEFT side.**

```
origin.toml:   "<origin source it maps to>" _ "<dialect line you write>"
code.or:        <dialect lines (right side) + plain Origin lines>
```

`code.or` must contain the **dialect** (right) side. Writing the origin
(left) side in `code.or` does nothing dialect-related — it just parses as
plain Origin (and fails if that Origin is not valid, e.g. an undefined
`print_std_dev`).

## 2. Files

| File | Role |
|---|---|
| `origin/origin.toml` | Source of truth. One mapping per line. Edit this. This repo's copy is the shipped copy. |
| `origin/origin_bytecode.toml` | Generated legacy/precompiled table (runner preloads it, precompiling exact mappings). Only exact mappings ever appear here — templated mappings are unbounded and cannot be precompiled. Empty file is normal when all mappings are templated. |
| `origin/runner.py` | Dialect-aware runner: preloads `origin.toml`, precompiles exact mappings, resolves templates at parse time. Interpreter mode (`origin i`) skips dialect lines; use default VM mode. |

Dev-only references (in the dev repo, not shipped here):
its `misc/test_dialect.py` (self-contained pipeline tests) and
its `_exe_bundle/origin.toml` (standalone-build copy). The known-good
example below matches both.

## 3. Mapping syntax

One mapping per line:

```
"<origin source>" _ "<dialect line>"
```

* Separator is exactly ` _ ` (space-underscore-space). Lines without it are ignored.
* Either single or double quotes around each side; outer quotes are stripped.
* Blank lines are ignored.
* Example (shipped in `origin/origin.toml`):
  ```
  "let $n:int = $v" _ "$n:$v"
  "print $n" _ "p $n"
  ```
  Writing `x:5` becomes `let x:int = 5`. Writing `p x` becomes `print x`.

### 3.1 Normalization

Keys match on the normalized line (`origin/dialect.py:normalize_line`): strip
surrounding whitespace/quotes, collapse all whitespace runs to one space.
So `p   x` matches `p x`. Write mappings in already-normalized form.

### 3.2 Exact vs templated

* **Exact:** no `$` on the dialect side. Matches only that literal line.
  `"let x:int = 5" _ "x = 5"` fires only for `x = 5`.
* **Templated:** `$name` on the dialect side is a capture (`.+?`, non-greedy).
  `"let $n:int = $v" _ "$n:$v"` fires for `x:5`, `y:10`, `count:42`, …
  Captures are substituted back into the left side, and the concrete Origin
  source compiles exactly like an exact mapping.

Rules:

* `$$` is a literal dollar sign.
* Placeholder names match `[A-Za-z_]\w*`.
* A **repeated** placeholder must match identical text (`(?P=name)`
  backreference). `[$v for $v in …]` requires both `$v` to be equal — avoid
  reusing a name unless you mean equality.
* **Validity gate** (`origin/dialect.py:_parse_origin_patterns`): every `$name` on
  the LEFT must also appear on the RIGHT, otherwise the mapping is silently
  ignored. Left `{x, v}` vs right `{v}` → dropped, no error.
* Exact mappings win over templates; among templates, file order wins.

### 3.3 Keyword guard

Lines whose first word is a core statement keyword are real Origin, not
dialect sugar (`origin/dialect.py:_STMT_KEYWORDS`: `let const print write append
read open input if elif else for while def func class return break continue
skip pass import from try except parallel exec py set global`, …).
Templated mappings never fire on them; **exact mappings still win**
(explicit opt-in). This stops broad templates from hijacking paths like
`open f"C:/…"` or re-matching their own expansion.

## 4. How it executes

1. Parser fast-path (`origin/parser/stmt.py:statement`): for each
   statement it `peek()`s the raw source line (see
   `origin/parser/base.py:peek`), tries `lookup_origin()` then legacy
   `lookup_dialect()`. On hit it `consume_line()`s and emits
   `DialectNode(source, origin_source, bytecode, constants)` instead of
   parsing. On miss it parses normally.
2. Compiler (`origin/bc/to_byte.py`, `DialectNode` branch):
   * `origin_source is not None` → **inline path.** Re-lex/parse the mapped
     source with matching disabled (`set_enabled(False)`) so the expansion
     can't re-match itself forever, then compile each statement inline.
   * `bytecode is not None` → **legacy path.** The precompiled payload rides
     as a tuple constant run via the `DIALECT` opcode (with jump-target
     relocation in the SVM).
3. AST interpreter (`origin/interpreter/gen_sys.py`, `DialectNode`
   branch) returns `pass` — dialects are VM-only. Use default VM mode
   (`python -m origin main.or`), not interpreter mode (`origin i`).

`origin/runner.py` itself does not substitute text: it just
lexes/parses/compiles/runs, relying on the parser fast-path above, plus
preloading/precompiling the exact table.

`origin_bytecode.toml` accepts real TOML (via stdlib `tomllib`) or the
historical `str(dict)` repr. Values are either `{bytecode=[…],
constants=[…]}` or a bare bytecode list (constants default to `[]`).

## 5. Writing `code.or` correctly

* Mix freely: plain Origin lines + dialect lines. Each line is tried as a
  dialect first, then as Origin.
* Dialect lines are single physical lines (`peek()` stops at NEWLINE).
* If a line starts with a statement keyword and you want it to be dialect,
  you must add an **exact** mapping for it — templates won't fire.

Good (matches shipped `origin/origin.toml`):

```
x:5
p x
```

Bad (failure investigated in `origin-dev` on 2026-10-12):

```
let values:list = [12, 15, 18, 21, 24]   # origin side — parses as plain Origin, never a mapping
print_std_dev values                       # origin side, and print_std_dev is not defined → UNKNOWN VARIABLE
```

`lookup_origin("print_std_dev values")` returns `None`: the head
`print_std_dev` is not guarded but no template matches (templates expect
`p …`-style shapes), and the exact table is empty.

## 6. Case study: standard deviation

Goal: print stdev of `[12, 15, 18, 21, 24]` (≈ `4.743416490252569`).

Plain Origin already does this with no dialect (verified in `origin-dev`):

```
let values:list = [12, 15, 18, 21, 24]
py{print(__import__('statistics').stdev(values))}
```

A broken dev draft tried (kept here as a warning example):

```
"let $values:list = $v" _ "l $v:l a $x"                                   # INVALID: left {values,v} ⊄ right {v,x} → ignored
"print_std_dev $values" _ "py{print(std := __import__('statistics').stdev([$v for $v in $values]))}"  # INVERTED
"let $x:int = $v" _ "x:$v"                                                # INVALID: left {x,v} ⊄ right {v} → ignored
```

Fix direction (you type it, see §8): either swap the std-dev mapping so the
short form is the dialect side and the compilable `py{…}` is the origin
side, or keep `py{…}` inline and drop the mapping. Never map a dialect to an
origin that doesn't compile — the expansion compiles as Origin.

## 7. Debugging recipe

From this repo root:

```python
from origin.dialect import lookup_origin, origin_mappings, origin_patterns, reset_table
reset_table()  # tables cache per path; call after editing tomls
print(origin_mappings())
print([(r.pattern, o) for r, o, _ in origin_patterns()])
print(repr(lookup_origin("p x")))  # expect 'print x', not None
```

Then run the program with `python -m origin main.or` (default VM mode).
`lookup_origin(line) is None` for every line of the `.or` file means no
mapping fires — check §8 before touching the runner. (In the dev repo the
equivalents are its dialect self-test script and its TOML runner applied to
its sample `.or` file.)

## 8. Authoring checklist (most failures are here)

1. Left side compiles on its own (after substitution)? If not, fix the left.
2. Every `$name` on the left appears on the right? If not, mapping is
   silently dropped — add the missing `$name` (e.g. `x:$v` → `$x:$v`).
3. Short form on the right, long/compilable form on the left? If inverted,
   swap sides.
4. Reused `$name` intentional? If not, rename (`$v`/`$values` collision,
   `for $v in` reuse).
5. Dialect line starts with a statement keyword? Then only an exact mapping
   works.
6. `.or` file contains right-side lines? If it contains left-side lines,
   rewrite it.
7. Re-ran the program in default VM mode (not `origin i`) after editing?
