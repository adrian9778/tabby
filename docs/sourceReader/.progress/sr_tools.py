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
import lang_anchors  # noqa: E402


# ---------- multi-language anchor / span support ----------
# lang_anchors is authoritative for building the anchor table (Go, TypeScript,
# Rust, Java, Kotlin, shell) and for owner-aware symbol resolution. It also owns
# the brace-pair span computation that body_end historically hand-rolled for Go
# only; the historical Go body_end stays for the Go regression selftest but the
# runtime path uses the shared brace machine so TS/Rust/Java/Kotlin get the same
# correctness.

def build2(path):
    """Multi-language anchor table (symbol, defline, kind) — 3-tuple form."""
    return lang_anchors.build2(path)


def find_symbol(anchors, sym):
    """Owner-aware symbol lookup over a 3-tuple anchor table.

    ``Owner.member`` resolves inside the owning type's span; unlike the old
    ``s.split('.')[-1] == base`` scan this cannot be satisfied by a same-named
    member of a different type earlier in the file.
    """
    if sym.startswith('__kv:'):
        _, kind, name = sym.split(':')
        for s, dl, k in anchors:
            if s == name and k == kind:
                return dl, k
        return None
    exact = [(dl, k) for s, dl, k in anchors if s == sym]
    if exact:
        # a real declaration wins over the `impl Owner` pseudo-symbol registered
        # for the same name (both carry the bare type name)
        for dl, k in exact:
            if k != 'impl':
                return dl, k
        return exact[0]
    if '.' in sym:
        owner, member = sym.split('.', 1)
        # find the owner's defline (top-level type/impl or member of it)
        odl = None
        for s, dl, k in anchors:
            if s == owner:
                odl = dl
                break
        if odl is not None:
            for s, dl, k in anchors:
                if s == f"{owner}.{member}":
                    return dl, k
            for s, dl, k in anchors:
                if s.split('.')[-1] == member and s != owner:
                    return dl, k
        # `impl <trait>` names the trait, not the concrete type the index stores
        # (`impl EventLogger` · `write` vs `DbEventLogger.write`): accept a unique
        # member of that name within this file only.
        hits = [(dl, k) for s, dl, k in anchors if s.split('.')[-1] == member]
        return hits[0] if len(hits) == 1 else None
    base = sym.split('.')[-1]
    hits = [(dl, k) for s, dl, k in anchors if s.split('.')[-1] == base]
    if len(hits) == 1:
        return hits[0]
    return None


REPO = subprocess.run(['git', 'rev-parse', '--show-toplevel'],
                      capture_output=True, text=True).stdout.strip()

# tsx must precede ts in the alternation (hard constraint)
EXTS = r'(?:go|tsx|ts|js|mjs|cjs|rs|java|kt|sh|py)'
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
# form 1b: `path.ext` · `impl Owner` · `SYM` `+N`  (owner shown explicitly)
SYM_IMPL_RE = re.compile(
    r'`([^`]+?\.' + EXTS + r')`\s*·\s*`(?:impl|struct|enum|trait|type|class)\s+'
    r'(?:[\w:<>, ]+?\s+for\s+)?([A-Za-z_][A-Za-z0-9_]*)`\s*·\s*'
    r'`([A-Za-z_][A-Za-z0-9_.]*)`\s*`([+-]\d+)`'
)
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
    """All indexed-language files tracked by git (Go, TS/TSX, Rust, Java, Kotlin, shell).

    ``name_index`` / ``locate`` / ``verify`` / ``convert`` all build on this, so a
    bare ``SYM+N`` now resolves across every indexed language, not Go only.
    """
    globs = ['*.go', '*.ts', '*.tsx', '*.mts', '*.cts', '*.js', '*.mjs',
             '*.cjs', '*.rs', '*.java', '*.kt', '*.kts', '*.sh', '*.py']
    seen = set()
    out = []
    for g in globs:
        res = subprocess.run(['git', 'ls-files', g], capture_output=True,
                             text=True, cwd=REPO).stdout.split('\n')
        for p in res:
            if p.endswith('.go') or p.endswith('.ts') or p.endswith('.tsx') \
                    or p.endswith('.mts') or p.endswith('.cts') or p.endswith('.js') \
                    or p.endswith('.mjs') or p.endswith('.cjs') or p.endswith('.rs') \
                    or p.endswith('.java') or p.endswith('.kt') or p.endswith('.kts') \
                    or p.endswith('.sh') or p.endswith('.py'):
                if p not in seen:
                    seen.add(p)
                    out.append(p)
    return out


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
    # prose notation often prefixes the keyword (`func NewX`, `type Foo`,
    # `struct Cli`, `enum Commands`, `trait ChatCompletionStream`, `fn main`)
    s = re.sub(r'^(?:func|type|var|const|fn|struct|enum|trait|union|static|mod|pub|macro)\s+', '', s)
    # Rust associated-function notation `Type::method` == `Type.method`
    s = s.replace('::', '.')
    # generic type parameters carry no meaning for anchor lookup:
    # `(*delayingType[T]).AddAfter` and `TypedDelayingInterface[T]+0` must
    # normalize to the same anchors go_anchor.py records (`delayingType.AddAfter`,
    # `TypedDelayingInterface`).
    s = re.sub(r'\[[^\]]*\]', '', s)
    s = re.sub(r'<[^<>]*>', '', s)
    # `impl Trait for Type` and `impl Type` both index under the *type* name
    m = re.match(r'^impl\s+(?:[\w:<>, ]+\s+for\s+)?([A-Za-z_]\w*)', s)
    if m:
        s = re.sub(r'^impl\s+(?:[\w:<>, ]+\s+for\s+)?', '', s)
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


# ---------- Go brace balancing ----------

def body_end(path, defline, max_lines=6000):
    """Closing line of the block opened by the declaration at ``defline``.

    Delegates to the shared brace machine in lang_anchors so Go, TypeScript,
    Rust, Java and Kotlin all compute spans the same way. The historical
    string/comment state machine is superseded; the regression selftest below
    still exercises this entry point, which now resolves through the same
    scanner the anchor builder uses.
    """
    lang = lang_anchors.lang_of(path) or 'go'
    pairs = _pairs_for(path)
    return lang_anchors.body_end(pairs, defline)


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


_PAIRS_CACHE = {}


def _pairs_for(full):
    """Brace-pair table for a file, computed once and reused across checks."""
    p = _PAIRS_CACHE.get(full)
    if p is None:
        p = lang_anchors.brace_pairs(
            lang_anchors._lines(full), lang_anchors.lang_of(full) or 'go')
        _PAIRS_CACHE[full] = p
    return p


def in_body(full, defline, target):
    """Whether ``target`` falls in the block owned by the declaration at ``defline``.

    Uses lang_anchors so the span is computed the same way for every indexed
    language: brace pairing for Go / TypeScript / JavaScript / Rust / Java /
    Kotlin / shell, indentation for Python. An unknown span (0) relaxes the
    check rather than inventing a boundary.
    """
    be = lang_anchors.span_end_for(full, defline) or lang_anchors.body_end(
        _pairs_for(full), defline)
    return lang_anchors.in_span(defline, be, target)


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
        if nsym.startswith('__kv:'):
            # `Const:NAME` / `Var:NAME` is the kv-literal notation; brace-language
            # items are indexed under their bare name, so retry that form.
            plain = nsym.split(':')[-1]
            if rel:
                _a = anchors_for(rel)
                if _a is not None and find_symbol(_a, nsym) is None:
                    nsym = plain
            elif not name_index().get(nsym):
                nsym = plain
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

        for m in SYM_IMPL_RE.finditer(line):
            consumed.append(m.span())
            rpath, owner, symraw, off = m.group(1), m.group(2), m.group(3), int(m.group(4))
            rel, err = rel_of(rpath)
            if rel is None:
                st = 'ambig' if err.startswith('AMBIGUOUS') else 'dead'
                add(ln_no, 'sym', m.group(0), 'explanatory' if has_negation_ctx else st, err)
                continue
            check_symbol(ln_no, m.group(0), f"{owner}.{symraw}", off, rel)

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
    """Indexed-language file paths named in a document (for basename disambiguation)."""
    text = open(doc, encoding='utf-8').read()
    exts = r'(?:go|tsx|ts|mts|cts|js|mjs|cjs|rs|java|kt|kts|sh|py)'
    return set(re.findall(r'(?<![A-Za-z0-9_./-])((?:[A-Za-z0-9_.-]+/)*[A-Za-z_][A-Za-z0-9_]*\.'
                          + exts + r')', text))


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

# (extension, source, [(defline, target, want_in_span), ...]) — the runtime
# brace machine must agree on every indexed language, and in particular must
# NOT be fooled by braces inside strings/raw strings/template literals.
LANG_BODY_CASES = [
    (".ts", """\
export class JobRegistry {
  register(id: string): void {
    this.jobs.set(id)
  }
}

export function drain(s: string = "a {b} c") {
  const tpl = `body { color: red }`
  return s + tpl
}
""", [
        (2, 3, True),    # register body
        (2, 5, False),   # past register's closing brace
        (7, 8, True),    # drain body (string has braces)
        (7, 12, False),  # past drain's closing brace
    ]),
    ('.rs', """\
impl Point {
    pub fn get(&self) -> i32 {
        self.x
    }
}

pub fn free_fn() -> i32 { 1 }
""", [
        (2, 3, True),
        (2, 5, False),
        (7, 7, True),    # single-line body owns its own line
    ]),
    ('.java', """\
public class User {
    public String name() {
        return this.name;
    }
}
""", [
        (2, 3, True),
        (2, 5, False),
    ]),
    ('.py', """\
import re

_MAX_RETRY = 5

def build(payload):
    # comment with { brace }
    s = "brace { not structural } don't"
    if payload:
        return s
    return None

async def drain(items):
    out = []
    for x in items:
        out.append(x)
    return out

class Point:
    name = "origin"

    def get(self):
        t = '''triple { brace }'''
        return t

    def move(self, d):
        return d

def helper():
    return 1
""", [
        (5, 9, True),     # build body
        (5, 11, False),   # past build's body (blank before drain)
        (12, 15, True),   # drain body
        (21, 23, True),   # Point.get body
        (21, 25, False),  # past Point.get body (def move)
        (18, 25, True),   # Point body includes nested methods
    ]),
    ('.js', """\
export class Registry {
  register(id) {
    return id
  }
}

export function drain(s = "a {b} c") {
  const tpl = `body { color: red }`
  return s + tpl
}

const helper = () => {
  return 1
}
""", [
        (2, 3, True),     # register body
        (2, 5, False),    # past register's closing brace
        (7, 9, True),     # drain body (string + template have braces)
        (7, 11, False),   # past drain's closing brace
        (12, 13, True),   # helper arrow-fn body
    ]),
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

    # Runtime-path spans across every indexed language. Each case pins a
    # declaration line and asserts both an in-body line and an out-of-body line,
    # so a span that is too short (swallowed by a string brace) or too long
    # (missing the real closing brace) both fail.
    for ext, source, cases in LANG_BODY_CASES:
        with tempfile.NamedTemporaryFile('w', suffix=ext, delete=False) as f:
            f.write(source)
            tmp = f.name
        for defline, target, want in cases:
            got = in_body(tmp, defline, target)
            ok = (got[0] == want)
            if not ok:
                fails += 1
            print(f"{'PASS' if ok else 'FAIL'}  {ext} line{defline}->line{target}: "
                  f"in-span={got[0]} expected={want} (span_end={got[1]})")
        os.unlink(tmp)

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
