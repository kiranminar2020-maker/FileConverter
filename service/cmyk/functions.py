"""Evaluation of PDF functions (types 0, 2, 3 and 4).

Gradients and spot-colour tint transforms are defined by PDF functions. To
colour-manage them we evaluate the original function densely, convert the
results through ICC, and write back a sampled (type 0) function. The shape and
position of the gradient are untouched.
"""
from __future__ import annotations

import math
import re

import numpy as np
import pikepdf
from pikepdf import Array, Name

NUM = re.compile(rb"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


class UnsupportedFunction(Exception):
    pass


def floats(obj) -> list[float]:
    return [float(x) for x in obj]


def make_evaluator(fn):
    """Return f(inputs: ndarray [N, m]) -> ndarray [N, n]."""
    if isinstance(fn, Array):
        parts = [make_evaluator(f) for f in fn]
        return lambda x: np.concatenate([p(x) for p in parts], axis=1)
    if fn == Name.Identity:
        return lambda x: x
    kind = int(fn.FunctionType)
    domain = np.array(floats(fn.Domain)).reshape(-1, 2)
    rng = np.array(floats(fn.Range)).reshape(-1, 2) if "/Range" in fn else None
    body = {0: _sampled, 2: _exponential, 3: _stitching, 4: _calculator}.get(kind)
    if body is None:
        raise UnsupportedFunction(f"function type {kind}")
    inner = body(fn, domain, rng)

    def run(x):
        x = np.clip(np.asarray(x, dtype=float), domain[:, 0], domain[:, 1])
        y = inner(x)
        return np.clip(y, rng[:, 0], rng[:, 1]) if rng is not None else y

    return run


def _lerp(x, a0, a1, b0, b1):
    return b0 + (x - a0) * (b1 - b0) / np.where(a1 == a0, 1, a1 - a0)


def _exponential(fn, domain, rng):
    c0 = np.array(floats(fn.get("/C0", [0])))
    c1 = np.array(floats(fn.get("/C1", [1])))
    n = float(fn.N)
    return lambda x: c0 + np.power(x[:, :1], n) * (c1 - c0)


def _stitching(fn, domain, rng):
    subs = [make_evaluator(f) for f in fn.Functions]
    bounds = floats(fn.Bounds)
    enc = np.array(floats(fn.Encode)).reshape(-1, 2)
    edges = [domain[0, 0], *bounds, domain[0, 1]]

    def run(x):
        idx = np.searchsorted(np.array(bounds), x[:, 0], side="right")
        out = None
        for i, sub in enumerate(subs):
            sel = idx == i
            if not sel.any():
                continue
            t = _lerp(x[sel, 0], edges[i], edges[i + 1], enc[i, 0], enc[i, 1])
            y = sub(t[:, None])
            if out is None:
                out = np.zeros((len(x), y.shape[1]))
            out[sel] = y
        return out

    return run


def _sampled(fn, domain, rng):
    size = [int(s) for s in fn.Size]
    bps = int(fn.BitsPerSample)
    m, n = len(size), len(rng)
    total = math.prod(size) * n
    raw = np.frombuffer(fn.read_bytes(), dtype=np.uint8)
    if bps == 8:
        samples = raw[:total].astype(float)
    elif bps in (16, 32):
        samples = np.frombuffer(raw.tobytes()[: total * bps // 8], dtype=f">u{bps // 8}").astype(float)
    else:
        bits = np.unpackbits(raw)[: total * bps].reshape(-1, bps).astype(float)
        samples = bits @ (2.0 ** np.arange(bps - 1, -1, -1))
    if len(samples) < total:
        raise UnsupportedFunction("truncated sampled function")
    # First input dimension varies fastest.
    grid = samples.reshape([*reversed(size), n])
    enc = np.array(floats(fn.Encode)).reshape(-1, 2) if "/Encode" in fn else np.array([[0, s - 1] for s in size], float)
    dec = np.array(floats(fn.Decode)).reshape(-1, 2) if "/Decode" in fn else rng
    top = 2.0**bps - 1

    def run(x):
        e = _lerp(x, domain[:, 0], domain[:, 1], enc[:, 0], enc[:, 1])
        e = np.clip(e, 0, np.array(size) - 1)
        lo = np.floor(e).astype(int)
        hi = np.minimum(lo + 1, np.array(size) - 1)
        fr = e - lo
        out = np.zeros((len(x), n))
        for corner in range(2**m):
            w = np.ones(len(x))
            index = []
            for d in range(m):
                up = corner >> d & 1
                w = w * (fr[:, d] if up else 1 - fr[:, d])
                index.append(hi[:, d] if up else lo[:, d])
            out += w[:, None] * grid[tuple(reversed(index))]
        return dec[:, 0] + out / top * (dec[:, 1] - dec[:, 0])

    return run


# ---- Type 4: PostScript calculator ---------------------------------------

def _parse_ps(tokens):
    prog = []
    for tok in tokens:
        if tok == b"{":
            prog.append(_parse_ps(tokens))
        elif tok == b"}":
            return prog
        elif NUM.match(tok):
            prog.append(float(tok) if any(c in tok for c in b".eE") else int(tok))
        else:
            prog.append(tok.decode("ascii"))
    return prog


def _tdiv(a, b):
    return int(a / b) if b else 0


_BIN = {
    "add": lambda a, b: a + b, "sub": lambda a, b: a - b, "mul": lambda a, b: a * b,
    "div": lambda a, b: a / b if b else 0.0, "idiv": _tdiv, "mod": lambda a, b: a - b * _tdiv(a, b),
    "exp": lambda a, b: float(a) ** b, "atan": lambda a, b: math.degrees(math.atan2(a, b)) % 360,
    "eq": lambda a, b: a == b, "ne": lambda a, b: a != b, "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b, "lt": lambda a, b: a < b, "le": lambda a, b: a <= b,
    "and": lambda a, b: a & b, "or": lambda a, b: a | b, "xor": lambda a, b: a ^ b,
    "bitshift": lambda a, b: a << b if b >= 0 else a >> -b,
}
_UN = {
    "abs": abs, "neg": lambda a: -a, "ceiling": math.ceil, "floor": math.floor,
    "round": lambda a: math.floor(a + 0.5), "truncate": math.trunc, "sqrt": lambda a: math.sqrt(max(a, 0)),
    "sin": lambda a: math.sin(math.radians(a)), "cos": lambda a: math.cos(math.radians(a)),
    "ln": lambda a: math.log(a) if a > 0 else 0.0, "log": lambda a: math.log10(a) if a > 0 else 0.0,
    "cvi": int, "cvr": float, "not": lambda a: (not a) if isinstance(a, bool) else ~a,
}


def _exec(prog, st):
    i = 0
    while i < len(prog):
        op = prog[i]
        i += 1
        if isinstance(op, (int, float)):
            st.append(op)
        elif isinstance(op, list):
            nxt = prog[i] if i < len(prog) else None
            if nxt == "if":
                i += 1
                if st.pop():
                    _exec(op, st)
            elif isinstance(nxt, list) and i + 1 < len(prog) and prog[i + 1] == "ifelse":
                i += 2
                _exec(op if st.pop() else nxt, st)
            else:
                raise UnsupportedFunction("malformed calculator function")
        elif op in _BIN:
            b, a = st.pop(), st.pop()
            st.append(_BIN[op](a, b))
        elif op in _UN:
            st.append(_UN[op](st.pop()))
        elif op == "true":
            st.append(True)
        elif op == "false":
            st.append(False)
        elif op == "pop":
            st.pop()
        elif op == "exch":
            st[-1], st[-2] = st[-2], st[-1]
        elif op == "dup":
            st.append(st[-1])
        elif op == "copy":
            n = int(st.pop())
            if n:
                st.extend(st[-n:])
        elif op == "index":
            st.append(st[-1 - int(st.pop())])
        elif op == "roll":
            j, n = int(st.pop()), int(st.pop())
            if n > 0:
                j %= n
                if j:
                    st[-n:] = st[-j:] + st[-n:-j]
        else:
            raise UnsupportedFunction(f"calculator operator {op}")


def _calculator(fn, domain, rng):
    src = re.sub(rb"%[^\r\n]*", b"", fn.read_bytes())
    tokens = iter(re.findall(rb"[{}]|[^\s{}]+", src))
    if next(tokens, None) != b"{":
        raise UnsupportedFunction("malformed calculator function")
    prog = _parse_ps(tokens)
    n = len(rng)

    def run(x):
        out = np.zeros((len(x), n))
        for r, row in enumerate(x):
            st = [float(v) for v in row]
            try:
                _exec(prog, st)
            except (IndexError, TypeError, ValueError, OverflowError) as exc:
                raise UnsupportedFunction("calculator function failed") from exc
            out[r] = [float(v) for v in st[-n:]]
        return out

    return run


def sampled_function(pdf: pikepdf.Pdf, domain, size, values: np.ndarray):
    """Build a type 0 function. `values` is [prod(size), n] in 0..1, first input fastest."""
    data = np.round(np.clip(values, 0, 1) * 65535).astype(">u2").tobytes()
    return pdf.make_stream(
        data,
        FunctionType=0,
        Domain=[float(d) for d in np.asarray(domain).ravel()],
        Range=[0, 1] * values.shape[1],
        Size=[int(s) for s in size],
        BitsPerSample=16,
    )
