#!/usr/bin/env python3
"""Doc anchor verify/generate toolkit for the sourceReader doc library.

Subcommands:
  offset  FILE SYM          print defline + body-end line for a Go symbol
  verify  DOC... [--json]   classify every source ref in a doc (4 buckets)
  locate  SYM...            locate symbol definitions repo-wide (2-pass)
  convert DOC [--apply]     migrate `.go:line` refs to symbol+offset notation

Reuses go_anchor.py's Go symbol parsing. Resolves paths against multiple bases
(repo root, then the doc's own directory). Never guesses: unresolved refs are
reported NO SUCH FILE / MISS / AMBIGUOUS.
"""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from go_anchor import build, resolve, fmt_off, _lines  # noqa: E402


# ---------- const/var block member augmentation ----------

_BLOCK_RE = re.compile(r'^(?:const|var)\s*\(')
# Block member: first identifier on the line (may be followed by a type,
# `= value`, or nothing) — `Foo featuregate.Feature = "x"` and `Foo = 1` both.
_MEMBER_RE = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\b')


_SH_FUNC_RE = re.compile(r'^(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\)\s*\{|^\s*function\s+([A-Za-z_][A-Za-z0-9_-]*)\b')


def build2(path):
    """go_anchor.build plus const/var block members & shell script functions."""
    if path.endswith('.sh'):
        anchors = []
        for idx, line in enumerate(_lines(path), 1):
            m = _SH_FUNC_RE.match(line)
            if m:
                name = m.group(1) or m.group(2)
                anchors.append((name, idx, 'func'))
        return anchors

    anchors = list(build(path))
    have = {(s, k) for s, _, k in anchors}
    lines = _lines(path)
    n = len(lines)
    i = 0
    while i < n:
        if _BLOCK_RE.match(lines[i]):
            kind = 'const' if lines[i].lstrip().startswith('const') else 'var'
            i += 1
            while i < n and not lines[i].lstrip().startswith(')'):
                ln = lines[i]
                code = ln.split('//')[0]
                m = _MEMBER_RE.match(code)
                if m:
                    name = m.group(1)
                    if name not in ('if', 'for', 'return', 'switch') and (name, kind) not in have:
                        anchors.append((name, i + 1, kind))
                        have.add((name, kind))
                i += 1
        i += 1
    return anchors



REPO = subprocess.run(['git', 'rev-parse', '--show-toplevel'],
                      capture_output=True, text=True).stdout.strip()

# tsx must precede ts in the alternation (hard constraint)
EXTS = r'(?:go|tsx|ts|rs|java|kt|sh)'
# `.go:NNN`. The path prefix is part of the match so full-path refs resolve;
# go_convert's `(?<![\w/.])` lookbehind blocked the `/` inside full paths.
GO_LINE_RE = re.compile(
    r'(?<![A-Za-z0-9_./-])((?:[A-Za-z0-9_.-]+/)*([A-Za-z_][A-Za-z0-9_]*\.'
    + EXTS + r')):(\d+)((?:[-~,]\d+)*)'
)
# form 1: `path.ext` · `SYM` `+N`
SYM_FULL_RE = re.compile(
    r'`([^`]+?\.' + EXTS + r')`\s*·\s*`([^`]+)`\s*`([+-]\d+)`'
)
# form 2a: `SYM+N`  (offset inside the same backticks)
SYM_BARE_IN_RE = re.compile(
    r'`((?:\(\*?[A-Za-z_]\w*\)\.)?[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?(?:\.[A-Za-z_]\w*)*)\+([0-9]+)`'
)
# form 2b: `SYM` `+N`  (offset in an adjacent backtick, no `·path`)
SYM_BARE_ADJ_RE = re.compile(r'`([A-Za-z_][A-Za-z0-9_.]*)`\s*`([+-]\d+)`')
ANY_PATH_IN_BT = re.compile(r'`([^`]+?\.' + EXTS + r')`')
# form 3: `path.go 函数：SYM 偏移：+N`  (prose-keyword notation)
PROSE_RE = re.compile(
    r'`([^`]+?\.' + EXTS + r')\s+函数[:：]\s*([^`]+?)\s+偏移[:：]\s*([+-]\d+)\s*`'
)
# form 4: `path.go SYM[+N]`  (path + symbol sharing one backtick block)
PATHEXPR_RE = re.compile(
    r'`([^`\s]+?\.' + EXTS + r')\s+([A-Za-z_][A-Za-z0-9_.]*?)(?:\+([0-9]+))?\s*`'
)
# form 5: `SYM`（N） / `SYM+off`（N） — full-width paren carrying the ABSOLUTE
# source line of the anchor. 00-篇 §2.1 line 81 + §2.3 e require this to equal
# decl(+offset); the kubernetes-repo copy of this tool never implemented it, so
# 550 such assertions were unchecked. Mixed-value parens like （64 = `time.Minute*5`)
# deliberately do NOT match (strict digit-then-）).
SIG_FULL_RE = re.compile(
    r'`((?:\(\*?[A-Za-z_]\w*\)\.)?[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_]\w*)*)'
    r'(?:\+([0-9]+))?`（(\d+)）'
)
NEG_WORDS = ['不存在', '已删除', '已移除', '已迁移', '已废弃', '废弃', '弃用', '不再',
             '已下线', 'removed', 'deleted', 'deprecated', 'no longer', '移除']
PROD_EXCL_DIR = ('/test/', '/tests/', '/scripts/', '/hack/')


# ---------- path / index helpers ----------

def go_paths():
    out = subprocess.run(['git', 'ls-files', '*.go'], capture_output=True,
                         text=True, cwd=REPO).stdout.split('\n')
    return [p for p in out if p.endswith('.go')]


def basename_index(paths, drop_vendor=True):
    idx = {}
    for p in paths:
        if drop_vendor and p.startswith('vendor/'):
            continue
        idx.setdefault(os.path.basename(p), []).append(p)
    return idx


def load_prefixes():
    """Dot-prefix -> path narrowing map (repo-specific, from prefixes.txt).

    `embed.Scheduler` may only resolve under `pkg/executor/embed/`. Without this,
    every dotted symbol explodes into AMBIGUOUS against interfaces / mocks /
    look-alike files, and AMBIGUOUS skips the offset check entirely.
    """
    pv = {}
    path = os.path.join(HERE, 'prefixes.txt')
    if not os.path.exists(path):
        return pv
    for ln in open(path, encoding='utf-8'):
        ln = ln.strip()
        if not ln or ln.startswith('#') or '=' not in ln:
            continue
        k, v = ln.split('=', 1)
        pv[k.strip()] = v.strip().rstrip('/')
    return pv


PREFIX_DIR = load_prefixes()


def narrow_by_prefix(cands, symraw):
    """Narrow name-index candidates using the documented dotted prefix."""
    if '.' not in symraw or not PREFIX_DIR:
        return cands
    d = PREFIX_DIR.get(symraw.split('.')[0])
    if not d:
        return cands
    hit = [c for c in cands if c[0] == d or c[0].startswith(d + '/')]
    return hit or cands


def load_overrides():
    ov = {}
    path = os.path.join(HERE, 'overrides.txt')
    if not os.path.exists(path):
        return ov
    for ln in open(path, encoding='utf-8'):
        ln = ln.strip()
        if not ln or ln.startswith('#') or '=' not in ln:
            continue
        b, p = ln.split('=', 1)
        ov[b.strip()] = p.strip()
    return ov


def resolve_fullpath(ref_path, doc_dir):
    """Multi-base resolution: repo root, then the doc's directory.

    Honors the documented `[staging]` marker (00-文档说明与约定.md:50):
    `[staging] X` and bare `k8s.io/X` live under `staging/src/`.
    """
    rp = ref_path.replace('[staging]', '').strip()
    cands = [rp]
    if rp.startswith('k8s.io/'):
        cands.append('staging/src/' + rp)
    for base in (REPO, doc_dir):
        for c in cands:
            full = os.path.normpath(os.path.join(base, c))
            if os.path.isfile(full):
                return os.path.relpath(full, REPO)
    return None


def norm_sym(s):
    s = s.strip()
    # prose notation often prefixes the keyword (`func NewX`, `type Foo`)
    s = re.sub(r'^(?:func|type|var|const)\s+', '', s)
    # generic type parameters carry no meaning for anchor lookup:
    # `(*delayingType[T]).AddAfter` and `TypedDelayingInterface[T]+0` must
    # normalize to the same anchors go_anchor.py records (`delayingType.AddAfter`,
    # `TypedDelayingInterface`).
    s = re.sub(r'\[[^\]]*\]', '', s)
    m = re.match(r'^\(\*?([A-Za-z_]\w*)\)\.([A-Za-z_]\w*)$', s)
    if m:
        return m.group(1) + '.' + m.group(2)
    # prose receiver form `func (sp *sharedProcessor) shouldResync` after the
    # keyword strip: `(sp *sharedProcessor) shouldResync` -> `sharedProcessor.shouldResync`
    m = re.match(r'^\(\*?[A-Za-z_]\w*\s+\*?([A-Za-z_]\w*)\)\s*\.?\s*([A-Za-z_]\w*)$', s)
    if m:
        return m.group(1) + '.' + m.group(2)
    m = re.match(r'^(Const|Var):([A-Za-z_]\w*)$', s)
    if m:
        return '__kv:' + m.group(1).lower() + ':' + m.group(2)
    return s


def find_symbol(anchors, sym):
    """Return (defline, kind) for a normalized symbol name, or None."""
    if sym.startswith('__kv:'):
        _, kind, name = sym.split(':')
        for s, dl, k in anchors:
            if s == name and k == kind:
                return dl, k
        return None
    for s, dl, k in anchors:
        if s == sym:
            return dl, k
    base = sym.split('.')[-1]
    hits = [(dl, k) for s, dl, k in anchors if s.split('.')[-1] == base]
    if len(hits) == 1:
        return hits[0]
    return None


# ---------- Go brace balancing ----------

def body_end(path, defline, max_lines=6000):
    """Best-effort brace balance from the signature line to its closing `}`.

    Braces inside strings / runes / raw strings / comments are skipped, else
    `}` inside a string literal would close the body early.
    """
    lines = _lines(path)
    text = '\n'.join(lines[defline - 1:defline - 1 + max_lines])
    depth = 0
    started = False
    line = 1
    i = 0
    n = len(text)
    st = 0  # 0 normal, 1 str, 2 raw, 3 rune, 4 block comment
    while i < n:
        c = text[i]
        if c == '\n':
            line += 1
            i += 1
            continue
        nx = text[i + 1] if i + 1 < n else ''
        if st == 0:
            if c == '/' and nx == '/':
                while i < n and text[i] != '\n':
                    i += 1
                continue
            if c == '/' and nx == '*':
                st = 4
                i += 2
                continue
            if c == '"':
                st = 1
            elif c == '`':
                st = 2
            elif c == "'":
                st = 3
            elif c == '{':
                # Empty composite literal in signatures (`struct{}`, `interface{}`)
                # is a type, not the body opener — skip the pair so depth stays 0.
                rest = text[i + 1:i + 3]
                if rest[:1] == '}':
                    i += 2
                    continue
                depth += 1
                started = True
            elif c == '}':
                if started:
                    depth -= 1
                    if depth == 0:
                        return defline - 1 + line
            i += 1
        elif st == 1:
            # Inside a double-quoted string only an unescaped `"` exits; `'` and
            # `` ` `` are literal (e.g. "don't", '%v') and must not switch state.
            if c == '\\':
                i += 2
                continue
            if c == '"':
                st = 0
            i += 1
        elif st == 2:
            if c == '`':
                st = 0
            i += 1
        elif st == 3:
            if c == '\\':
                i += 2
                continue
            if c == "'":
                st = 0
            i += 1
        elif st == 4:
            if c == '*' and nx == '/':
                st = 0
                i += 2
                continue
            i += 1
    return defline if not started else None


# ---------- global symbol-name index (bare `SYM+N` and locate) ----------

_IDX = None


def name_index():
    global _IDX
    if _IDX is not None:
        return _IDX
    idx = {}
    for p in go_paths():
        if p.startswith('vendor/'):
            continue
        try:
            anchors = build2(os.path.join(REPO, p))
        except Exception:
            continue
        for s, dl, k in anchors:
            idx.setdefault(s.split('.')[-1], []).append((p, dl, k, s))
            idx.setdefault(s, []).append((p, dl, k, s))
    _IDX = idx
    return idx


def in_body(full, defline, target):
    be = body_end(full, defline)
    return be is not None and defline <= target <= be, be


# ---------- offset ----------

def cmd_offset(args):
    full = args.file if os.path.isabs(args.file) else os.path.join(REPO, args.file)
    if not os.path.isfile(full):
        print(f"NO SUCH FILE: {args.file}")
        return 1
    anchors = build2(full)
    hit = find_symbol(anchors, norm_sym(args.sym))
    if not hit:
        print(f"MISS: {args.sym} in {args.file}")
        return 1
    defline, kind = hit
    print(args.file)
    print(f"  symbol   : {args.sym}  (kind={kind})")
    print(f"  defline  : {defline}")
    print(f"  body-end : {body_end(full, defline)}")
    return 0


# ---------- verify ----------

def has_negation(line):
    low = line.lower()
    return any(w.lower() in low for w in NEG_WORDS)


def verify_doc(doc, bidx, cache):
    doc_dir = os.path.dirname(os.path.abspath(doc))
    lines = open(doc, encoding='utf-8').read().split('\n')
    out = []

    def anchors_for(rel):
        if rel not in cache:
            try:
                cache[rel] = build2(os.path.join(REPO, rel))
            except Exception:
                cache[rel] = None
        return cache[rel]

    def ctx_paths(line):
        """Unique source files referenced on this line (path context for bare syms)."""
        sp = path_spans(line)
        uniq = sorted({r for _, r in sp})
        return uniq[0] if len(uniq) == 1 else None

    def path_spans(line):
        """(start_offset, rel_path) for every source path named on this line."""
        sp = []
        for pat in (SYM_FULL_RE, PROSE_RE, PATHEXPR_RE, ANY_PATH_IN_BT, GO_LINE_RE):
            for m in pat.finditer(line):
                rp = m.group(1)
                rel = resolve_fullpath(rp, doc_dir) if '/' in rp else None
                if rel is None and '/' not in rp:
                    cands = bidx.get(os.path.basename(rp), [])
                    rel = cands[0] if len(cands) == 1 else None
                if rel:
                    sp.append((m.start(), rel))
        sp.sort()
        return sp

    def nearest_path(line, pos):
        """File context for a bare symbol: the last path named BEFORE it.

        `pkg/daemons/control/server.go` · `Server+1`、`+14` → both map to control.
        `pkg/executor/embed/embed.go` · `APIServer+1`、`Scheduler+1` → embed.
        Requiring a single unique path on the line instead made every multi-path
        table row AMBIGUOUS even though the reading order is unambiguous.
        """
        sp = path_spans(line)
        before = [r for s, r in sp if s < pos]
        if before:
            return before[-1]
        return sp[0][1] if sp else None

    def add(ln_no, kind, label, status, detail):
        out.append(dict(doc=doc, line=ln_no, kind=kind, ref=label,
                        status=status, detail=detail))

    def rel_of(rpath):
        """Return (rel, errdetail). Full-path resolve first, then basename index.

        Partial paths like `framework/preemption/preemption.go` fail full-path
        resolve but their basename may be unique in the index; verify reports
        that ambiguity honestly rather than guessing via overrides.
        """
        rel = resolve_fullpath(rpath, doc_dir)
        if rel:
            return rel, None
        base = os.path.basename(rpath)
        cands = bidx.get(base, [])
        if not cands:
            return None, f"NO SUCH FILE: {base}"
        if len(cands) == 1:
            return cands[0], None
        return None, f"AMBIGUOUS `{base}` ({len(cands)}): " + ' | '.join(cands[:4])

    def span_hit(m, consumed):
        return any(s0 <= m.start() < s1 for s0, s1 in consumed)

    def check_symbol(ln_no, label, symraw, off, rel):
        nsym = norm_sym(symraw)
        if rel:
            a = anchors_for(rel)
            if a is None:
                add(ln_no, 'sym', label, 'dead', f"READ ERR: {rel}")
                return
            hit = find_symbol(a, nsym)
            if not hit:
                add(ln_no, 'sym', label, 'explanatory' if has_negation_ctx else 'dead',
                    f"MISS symbol `{symraw}` in {rel}")
                return
            dl, _ = hit
            full = os.path.join(REPO, rel)
            ok, be = in_body(full, dl, dl + off)
            if ok:
                src = _lines(full)
                snip = src[dl + off - 1].strip()[:55] if 1 <= dl + off <= len(src) else '<eof>'
                add(ln_no, 'sym', label, 'ok', f"{rel} · {symraw} (def {dl}, body→{be}) | {snip}")
            else:
                add(ln_no, 'sym', label, 'explanatory' if has_negation_ctx else 'dead',
                    f"offset {off:+d} out of body [{dl},{be}] in {rel}")
            return
        idx = name_index()
        cands = idx.get(nsym) or idx.get(nsym.split('.')[-1]) or []
        if not cands:
            add(ln_no, 'sym', label, 'explanatory' if has_negation_ctx else 'dead',
                f"MISS symbol `{symraw}` repo-wide")
            return
        cands = narrow_by_prefix(cands, symraw)
        if len({c[0] for c in cands}) > 1:
            # a dotted name (`control.Server`, `embed.Scheduler`) that survives
            # PREFIX_DIR may still be ambiguous when the prefix is a package
            # alias rather than a directory; prefer the file the line names.
            if rel and any(c[0] == rel for c in cands):
                cands = [c for c in cands if c[0] == rel]
        files = sorted({c[0] for c in cands})
        if len(files) > 1:
            add(ln_no, 'sym', label, 'explanatory' if has_negation_ctx else 'ambig',
                f"AMBIGUOUS `{symraw}` in {len(files)} files: " + ' | '.join(files[:4]))
            return
        p, dl, k, s = cands[0]
        ok, be = in_body(os.path.join(REPO, p), dl, dl + off)
        if ok:
            add(ln_no, 'sym', label, 'ok', f"{p} · {s} (def {dl}, body→{be})")
        else:
            add(ln_no, 'sym', label, 'explanatory' if has_negation_ctx else 'dead',
                f"offset {off:+d} out of body [{dl},{be}] in {p}")

    def check_sigline(ln_no, label, symraw, off, asserted, ctx, neg):
        """Full-width-paren assertion `SYM`（N） / `SYM+off`（N）:
        N must equal decl(sym)+off (00-篇 §2.1 表「声明行本身」行 / §2.3 e).
        Mixed-value parens like （64 = `time.Minute * 5`） never match SIG_FULL_RE."""
        nsym = norm_sym(symraw)
        if ctx:
            a = anchors_for(ctx)
            hit = find_symbol(a, nsym) if a is not None else None
            if not hit:
                add(ln_no, 'sym', label, 'explanatory' if neg else 'dead',
                    f"SIGLINE MISS `{symraw}` in {ctx} (doc {asserted})")
                return
            cands = [(ctx, hit[0])]
        else:
            idx = name_index()
            raw = idx.get(nsym) or idx.get(nsym.split('.')[-1]) or []
            cands = [(p, dl) for p, dl, k, s in narrow_by_prefix(raw, symraw)]
        if not cands:
            add(ln_no, 'sym', label, 'explanatory' if neg else 'dead',
                f"SIGLINE MISS `{symraw}` repo-wide (doc {asserted})")
            return
        hits = sorted({(p, dl) for p, dl in cands if dl + off == asserted})
        if hits:
            p, dl = hits[0]
            note = ''
            if off:
                okb, be = in_body(os.path.join(REPO, p), dl, asserted)
                if not okb:
                    add(ln_no, 'sym', label, 'explanatory' if neg else 'dead',
                        f"SIGLINE offset {off:+d} out of body [{dl},{be}] in {p}")
                    return
                note = ' in-body'
            add(ln_no, 'sym', label, 'ok',
                f"{p} · {symraw} sigline {asserted} == decl {dl}{note}")
            return
        real = ', '.join(f"{p}:{dl}" for p, dl in sorted(set(cands))[:4])
        st = 'ambig' if len(set(cands)) > 1 else 'dead'
        add(ln_no, 'sym', label, 'explanatory' if neg else st,
            f"SIGLINE MISMATCH `{symraw}` doc={asserted} real={real}")

    for ln_no, line in enumerate(lines, 1):
        has_negation_ctx = has_negation(line)
        consumed = []

        for m in SIG_FULL_RE.finditer(line):
            consumed.append(m.span())
            check_sigline(ln_no, m.group(0), m.group(1), int(m.group(2) or 0),
                          int(m.group(3)), nearest_path(line, m.start()),
                          has_negation_ctx)

        for m in SYM_FULL_RE.finditer(line):
            consumed.append(m.span())
            rpath, symraw, off = m.group(1), m.group(2), int(m.group(3))
            rel, err = rel_of(rpath)
            if rel is None:
                st = 'ambig' if err.startswith('AMBIGUOUS') else 'dead'
                add(ln_no, 'sym', m.group(0), 'explanatory' if has_negation_ctx else st, err)
                continue
            check_symbol(ln_no, m.group(0), symraw, off, rel)

        for m in PROSE_RE.finditer(line):
            consumed.append(m.span())
            rel, err = rel_of(m.group(1))
            if rel is None:
                st = 'ambig' if err.startswith('AMBIGUOUS') else 'dead'
                add(ln_no, 'sym', m.group(0), 'explanatory' if has_negation_ctx else st, err)
                continue
            check_symbol(ln_no, m.group(0), m.group(2), int(m.group(3)), rel)

        for m in PATHEXPR_RE.finditer(line):
            if span_hit(m, consumed):
                continue
            consumed.append(m.span())
            rel, err = rel_of(m.group(1))
            if rel is None:
                st = 'ambig' if err.startswith('AMBIGUOUS') else 'dead'
                add(ln_no, 'sym', m.group(0), 'explanatory' if has_negation_ctx else st, err)
                continue
            check_symbol(ln_no, m.group(0), m.group(2), int(m.group(3) or 0), rel)

        for m in SYM_BARE_IN_RE.finditer(line):
            if any(s0 <= m.start() < s1 for s0, s1 in consumed):
                continue
            consumed.append(m.span())
            ctx = nearest_path(line, m.start())
            check_symbol(ln_no, m.group(0), m.group(1), int(m.group(2)), ctx)

        for m in SYM_BARE_ADJ_RE.finditer(line):
            if any(s0 <= m.start() < s1 for s0, s1 in consumed):
                continue
            symraw = m.group(1)
            if '.' in symraw and symraw.endswith('.go'):
                continue
            if not re.match(r'^[A-Za-z_]', symraw):
                continue
            consumed.append(m.span())
            ctx = nearest_path(line, m.start())
            check_symbol(ln_no, m.group(0), symraw, int(m.group(2)), ctx)

        for m in GO_LINE_RE.finditer(line):
            if any(s0 <= m.start() < s1 for s0, s1 in consumed):
                continue
            refpath, base, start, rest = m.group(1), m.group(2), int(m.group(3)), m.group(4)
            endln = int(rest[1:]) if rest and rest[1:].isdigit() else None
            label = f"{refpath}:{start}{rest}"
            if '/' in refpath:
                rel = resolve_fullpath(refpath, doc_dir)
                if not rel:
                    add(ln_no, 'line', label, 'explanatory' if has_negation_ctx else 'dead',
                        f"NO SUCH FILE: {refpath}")
                    continue
            else:
                cands = bidx.get(base, [])
                if not cands:
                    add(ln_no, 'line', label, 'explanatory' if has_negation_ctx else 'dead',
                        f"NO SUCH FILE: {base}")
                    continue
                if len(cands) > 1:
                    add(ln_no, 'line', label, 'explanatory' if has_negation_ctx else 'ambig',
                        f"AMBIGUOUS `{base}` ({len(cands)}): " + ' | '.join(cands[:4]))
                    continue
                rel = cands[0]
            full = os.path.join(REPO, rel)
            src = _lines(full)
            nlines = len(src)
            if start > nlines:
                add(ln_no, 'line', label, 'explanatory' if has_negation_ctx else 'dead',
                    f"line {start} > file lines {nlines}: {rel}")
                continue
            if endln and endln > nlines:
                add(ln_no, 'line', label, 'explanatory' if has_negation_ctx else 'dead',
                    f"range end {endln} > file lines {nlines}: {rel}")
                continue
            a = anchors_for(rel)
            snippet = src[start - 1].strip()[:55]
            sym, off = resolve(a, start) if a is not None else (None, None)
            if sym:
                add(ln_no, 'line', label, 'ok',
                    f"{rel} · {sym}{fmt_off(off)} | {snippet}")
            else:
                add(ln_no, 'line', label, 'ok',
                    f"{rel} (file-level, no enclosing symbol) | {snippet}")
    return out


def cmd_verify(args):
    bidx = basename_index(go_paths())
    cache = {}
    results = []
    for doc in args.docs:
        results.extend(verify_doc(doc, bidx, cache))
    buckets = {'dead': [], 'ambig': [], 'explanatory': [], 'ok': []}
    for r in results:
        buckets[r['status']].append(r)

    if args.json:
        print(json.dumps({
            'total': len(results),
            'dead': len(buckets['dead']),
            'ambiguous': len(buckets['ambig']),
            'explanatory': len(buckets['explanatory']),
            'ok': len(buckets['ok']),
            'issues': buckets['dead'] + buckets['ambig'],
        }, ensure_ascii=False, indent=2))
        return 0

    ICON = {'dead': '✗ 疑似失效', 'ambig': '? AMBIGUOUS',
            'explanatory': '· 说明性引用', 'ok': '✓ 有效'}
    for r in results:
        print(f"{ICON[r['status']]}\t{os.path.basename(r['doc'])}:{r['line']}\t"
              f"{r['ref']}\t{r['detail']}")
    print('\n=== 汇总 ===')
    print(f"总数 {len(results)} | ✗ {len(buckets['dead'])} | "
          f"? {len(buckets['ambig'])} | · {len(buckets['explanatory'])} | "
          f"✓ {len(buckets['ok'])}")
    bydoc = {}
    for r in buckets['dead']:
        bydoc.setdefault(r['doc'], []).append(r)
    for d, items in sorted(bydoc.items()):
        print(f"\n✗ {d} ({len(items)}):")
        for r in items:
            print(f"  L{r['line']}\t{r['ref']}\t{r['detail']}")
    return 0


# ---------- locate ----------

def cmd_locate(args):
    idx = name_index()
    prod = {p for p in go_paths()
            if not p.endswith('_test.go') and not p.startswith('vendor/')
            and not any(d in '/' + p for d in PROD_EXCL_DIR)}
    for raw in args.syms:
        sym = norm_sym(raw)
        key = sym.split(':')[-1] if not sym.startswith('__kv:') else sym.split(':')[2]
        hits = idx.get(key, [])
        prod_hits = [h for h in hits if h[0] in prod]
        shown = prod_hits if prod_hits else hits
        if not shown:
            print(f"NOT FOUND: {raw}")
            continue
        for p, dl, k, s in shown:
            tag = '' if p in prod else '\t[non-prod]'
            print(f"{p}:{dl}\t{s}\t{k}{tag}")
    return 0


# ---------- convert ----------

def doc_domain_paths(doc):
    text = open(doc, encoding='utf-8').read()
    return set(re.findall(r'(?<![A-Za-z0-9_./-])((?:[A-Za-z0-9_.-]+/)*[A-Za-z_][A-Za-z0-9_]*\.go)', text))


def cmd_convert(args):
    doc = args.doc
    doc_dir = os.path.dirname(os.path.abspath(doc))
    ov = load_overrides()
    bidx = basename_index(go_paths())
    cache = {}
    domain = doc_domain_paths(doc)
    lines = open(doc, encoding='utf-8').read().split('\n')
    edits = []

    def resolve_ref(refpath, base):
        rel = resolve_fullpath(refpath, doc_dir)
        if rel:
            return rel
        if base in ov and os.path.isfile(os.path.join(REPO, ov[base])):
            return ov[base]
        cands = bidx.get(base, [])
        if len(cands) == 1:
            return cands[0]
        indom = [c for c in cands if c in domain]
        return indom[0] if len(indom) == 1 else None

    for ln_no, line in enumerate(lines, 1):
        for m in GO_LINE_RE.finditer(line):
            refpath, base, start = m.group(1), m.group(2), int(m.group(3))
            old = m.group(0)
            rel = resolve_ref(refpath, base)
            if not rel:
                edits.append((ln_no, old, None, 'AMBIGUOUS',
                              f"basename `{base}` 无法消歧，保留原样"))
                continue
            full = os.path.join(REPO, rel)
            if rel not in cache:
                try:
                    cache[rel] = build2(full)
                except Exception:
                    cache[rel] = None
            a = cache[rel]
            src = _lines(full)
            snippet = src[start - 1].strip()[:55] if 1 <= start <= len(src) else '<eof>'
            if a is None:
                edits.append((ln_no, old, None, 'KEEP', f"读取失败，保留原样 | {snippet}"))
                continue
            sym, off = resolve(a, start)
            if not sym:
                edits.append((ln_no, old, None, 'KEEP',
                              f"无符号定义(调用点/生成符号)，保留 `.go:行号` | {snippet}"))
                continue
            new = f"`{rel}` · `{sym}` `{fmt_off(off)}`"
            edits.append((ln_no, old, new, 'CONVERT', snippet))

    print("doc_line\t旧引用\t新记法\t状态\t源码片段")
    for ln_no, old, new, st, snip in edits:
        print(f"L{ln_no}\t{old}\t{new or '(保留)'}\t{st}\t| {snip}")
    nconv = sum(1 for e in edits if e[3] == 'CONVERT')
    print(f"\n可迁移 {nconv} / 共 {len(edits)} 处")
    if args.apply:
        byline = {}
        for ln_no, old, new, st, _ in edits:
            if st == 'CONVERT':
                byline.setdefault(ln_no, []).append((old, new))
        for ln_no, reps in byline.items():
            line = lines[ln_no - 1]
            for old, new in reps:
                line = line.replace(old, new, 1)
            lines[ln_no - 1] = line
        open(doc, 'w', encoding='utf-8').write('\n'.join(lines))
        print(f"APPLIED -> {doc}")
    return 0


# ---------- selftest (regression: body_end vs strings/runes/comments) ----------
SELFTEST_CASES = [
    # (name, full_snippet_lines, expected_func_closing_line); signature is line 1.
    ("apostrophe in str", [
        'func _f() {',
        '    return fmt.Errorf("pod UIDs don\'t match X \'%v\'", key)',
        '    if x {',
        '        return nil',
        '    }',
        '}',
    ], 6),
    ("rune escape", [
        'func _f() {',
        '    b := append(pem, \'\\n\')',
        '    if b != nil {',
        '        return b',
        '    }',
        '}',
    ], 6),
    ("raw string braces", [
        'func _f() {',
        '    s := `a { b } don\'t }`',
        '    if s != "" {',
        '        return s',
        '    }',
        '}',
    ], 6),
    ("line comment braces+apostrophe", [
        'func _f() {',
        '    x := 1 // don\'t { count } these',
        '    if x == 1 {',
        '        return x',
        '    }',
        '}',
    ], 6),
    ("block comment braces", [
        'func _f() {',
        '    /* don\'t { count } */',
        '    y := 2',
        '    return y',
        '}',
    ], 5),
    ("string with escaped quote", [
        'func _f() {',
        '    z := "a \\"{ not a brace }\\" don\'t"',
        '    if z != "" {',
        '        return z',
        '    }',
        '}',
    ], 6),
    ("no body (single-line decl)", [
        'func _f() {',
        '    var x = 1',
        '}',
    ], 3),
    # Regression: `<-chan struct{}` in the signature — the empty composite
    # literal must not close the body at the signature line.
    ("empty composite literal in signature", [
        'func _f(stop <-chan struct{}) {',
        '    for range stop {',
        '        work()',
        '    }',
        '}',
    ], 5),
    ("interface{} param in signature", [
        'func _f(v interface{}) {',
        '    if v == nil {',
        '        return',
        '    }',
        '}',
    ], 5),
]


def cmd_selftest(args):
    import tempfile
    fails = 0
    for name, snippet, expected in SELFTEST_CASES:
        with tempfile.NamedTemporaryFile('w', suffix='.go', delete=False) as f:
            f.write('\n'.join(snippet) + '\n')
            tmp = f.name
        be = body_end(tmp, 1)
        os.unlink(tmp)
        ok = (be == expected)
        if not ok:
            fails += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name}: body-end={be} expected={expected}")

    real = 'pkg/controller/certificates/podcertssigner/podcertssigner.go'
    full = os.path.join(REPO, real)
    if os.path.isfile(full):
        be = body_end(full, 303)
        ok = (be == 394)
        if not ok:
            fails += 1
        print(f"{'PASS' if ok else 'FAIL'}  real syncPodCertificateRequest: body-end={be} expected=394")
    print(f"\n{fails} failure(s)")
    return 1 if fails else 0


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(prog='sr_tools.py')
    sub = ap.add_subparsers(dest='cmd', required=True)

    o = sub.add_parser('offset')
    o.add_argument('file')
    o.add_argument('sym')
    o.set_defaults(fn=cmd_offset)

    v = sub.add_parser('verify')
    v.add_argument('docs', nargs='+')
    v.add_argument('--json', action='store_true')
    v.set_defaults(fn=cmd_verify)

    l = sub.add_parser('locate')
    l.add_argument('syms', nargs='+')
    l.set_defaults(fn=cmd_locate)

    c = sub.add_parser('convert')
    c.add_argument('doc')
    c.add_argument('--apply', action='store_true')
    c.set_defaults(fn=cmd_convert)

    s = sub.add_parser('selftest')
    s.set_defaults(fn=cmd_selftest)

    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == '__main__':
    main()
