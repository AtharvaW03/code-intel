"""
go_extractor.py -- parse Go source with tree-sitter and extract HTTP route
registrations from multiple routers (gin, chi, gorilla/mux) behind a clean
recognizer abstraction: ONE traversal asks each router's Recognizer "is this
node one of yours?". Adding a router (echo/fiber) = add one Recognizer class.

BINDING NOTE (footgun): tree_sitter_language_pack 1.9.1 on Python 3.14 exposes a
METHOD-based Node API, not the standard py-tree-sitter property API:
    parser.parse(str) -> Tree            ; tree.root_node() -> Node   (root_node is a method)
    node.kind()                          ; node.child(i) / node.child_count()
    node.named_child(i) / node.named_child_count()
    node.child_by_field_name(name)       ; node.start_position().row  (0-based)
    node.start_byte() / node.end_byte()  ; text via source-bytes slicing (no node.text)
String literals (interpreted_string_literal) include their surrounding double quotes.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from tree_sitter_language_pack import get_parser

# The set of frameworks this extractor produces -- used by the loader to scope
# its delete-then-insert so a router removed from a repo gets its stale rows cleared.
OWNED_FRAMEWORKS = {"gin", "chi", "gorilla"}

GIN_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
# chi exposes capitalized method funcs: r.Get, r.Post, ...
CHI_METHODS = {
    "Get": "GET", "Post": "POST", "Put": "PUT", "Delete": "DELETE",
    "Patch": "PATCH", "Head": "HEAD", "Options": "OPTIONS",
    "Connect": "CONNECT", "Trace": "TRACE",
}


@dataclass
class RouteRecord:
    http_method: str
    route_path: Optional[str]
    handler: Optional[str]
    file_path: str
    line: int
    framework: str = "gin"
    extractor_version: str = "go-extractor/0.2"
    group_prefix: Optional[str] = None
    resolved: bool = True
    notes: Optional[str] = None


# ----- node helpers (method-based API) -----------------------------------------

def _txt(node, sb: bytes) -> str:
    return sb[node.start_byte():node.end_byte()].decode("utf-8", "replace")

def _children(node):
    return [node.child(i) for i in range(node.child_count())]

def _named(node):
    return [node.named_child(i) for i in range(node.named_child_count())]

def _strip_quotes(s: str) -> str:
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s

def _norm_path(*parts: Optional[str]) -> str:
    segs = [p.strip("/") for p in parts if p]
    joined = "/".join(s for s in segs if s)
    return "/" + joined

def _selector(call):
    """Return (field_node, operand_node) if `call` is `<operand>.<field>(...)`, else (None, None)."""
    if call.kind() != "call_expression":
        return None, None
    fn = call.child_by_field_name("function")
    if fn is None or fn.kind() != "selector_expression":
        return None, None
    return fn.child_by_field_name("field"), fn.child_by_field_name("operand")

def _args(call):
    a = call.child_by_field_name("arguments")
    return _named(a) if a is not None else []

def _is_string_literal(node) -> bool:
    return node is not None and node.kind() == "interpreted_string_literal"

def _route_path_literal(node, sb):
    """Return the path string if `node` is a "/"-leading string literal, else None.
    Used by chi/gorilla to confidently distinguish a route registration from a
    common same-named method call (c.Get("key"), http.ServeMux.Handle, etc.)."""
    if not _is_string_literal(node):
        return None
    s = _strip_quotes(_txt(node, sb))
    return s if s.startswith("/") else None

def _handler_of(named, idx, sb):
    if len(named) <= idx:
        return None, None
    h = named[idx]
    k = h.kind()
    if k == "func_literal":
        return "<anonymous>", "anonymous handler"
    if k == "variadic_argument":
        return _txt(h, sb), "variadic handler"
    return _txt(h, sb), None


# ----- walk context ------------------------------------------------------------

@dataclass
class WalkContext:
    sb: bytes
    rel: str
    var_prefixes: dict        # {framework: {var: resolved_prefix_or_None}}
    lexical_prefix: str       # current chi .Route nesting prefix ("" at top level)
    consumed: set             # {(start_byte, end_byte)} of inner core calls already emitted


# ----- generic variable-binding prefix resolution ------------------------------
# Shared by gin (.Group) and gorilla (.Subrouter): a var is bound to a prefix
# derived from a receiver var; chains resolve transitively.

def _collect_bindings(node, sb, recognizer, raw):
    """Populate raw[var] = (receiver_text, literal_or_None) for this recognizer."""
    if node.kind() == "short_var_declaration":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is not None and right is not None:
            lnamed, rnamed = _named(left), _named(right)
            if len(lnamed) == 1 and len(rnamed) == 1 and lnamed[0].kind() == "identifier":
                binding = recognizer.prefix_binding(rnamed[0], sb)
                if binding is not None:
                    raw[_txt(lnamed[0], sb)] = binding
    for c in _children(node):
        _collect_bindings(c, sb, recognizer, raw)

def _resolve_binding(var, raw, cache, stack):
    """Resolve a var to its full literal prefix, or None if any link is dynamic.
    A receiver not in `raw` is the router base (empty prefix)."""
    if var in cache:
        return cache[var]
    if var not in raw:
        return ""
    if var in stack:
        cache[var] = None
        return None
    receiver, literal = raw[var]
    if literal is None:
        cache[var] = None
        return None
    parent = _resolve_binding(receiver, raw, cache, stack | {var})
    if parent is None:
        cache[var] = None
        return None
    cache[var] = _norm_path(parent, literal)
    return cache[var]

def _resolve_var_prefixes(root, sb, recognizer):
    raw: dict = {}
    _collect_bindings(root, sb, recognizer, raw)
    cache: dict = {}
    return {var: _resolve_binding(var, raw, cache, set()) for var in raw}


# ----- prefix application helper (shared by recognizers) -----------------------

def _apply_var_prefix(receiver, local_path, var_map):
    """Returns (group_prefix, route_path, resolved_ok, note).
    Mirrors the original gin prefix logic exactly."""
    group_prefix = None
    note = None
    prefix_unresolved = receiver in var_map and var_map[receiver] is None
    if receiver in var_map:
        resolved_prefix = var_map[receiver]
        if resolved_prefix is None:
            note = "unresolved group prefix"
        elif resolved_prefix != "":
            group_prefix = resolved_prefix

    if local_path is None:
        route_path = None
    elif group_prefix is not None:
        route_path = _norm_path(group_prefix, local_path)
    else:
        route_path = _norm_path(local_path)

    return group_prefix, route_path, (not prefix_unresolved), note


# ----- recognizers -------------------------------------------------------------

class Recognizer:
    framework: str = ""
    version: str = ""

    def prefix_binding(self, rhs_call, sb):
        """Variable-binding prefix model. Return (receiver_text, literal_or_None) or None."""
        return None

    def scope_prefix(self, call, sb):
        """Lexical-scope prefix model. Return a prefix to push for this call's subtree, or None."""
        return None

    def match(self, call, ctx) -> list:
        """Return a list of RouteRecord (0/1/n) if `call` is a registration for this router."""
        return []


class GinRecognizer(Recognizer):
    framework = "gin"
    version = "gin-extractor/0.1"

    def prefix_binding(self, rhs_call, sb):
        field, operand = _selector(rhs_call)
        if field is None or operand is None or _txt(field, sb) != "Group":
            return None
        named = _args(rhs_call)
        literal = _strip_quotes(_txt(named[0], sb)) if (named and _is_string_literal(named[0])) else None
        return (_txt(operand, sb), literal)

    def match(self, call, ctx):
        sb = ctx.sb
        field, operand = _selector(call)
        if field is None or operand is None:
            return []
        method_name = _txt(field, sb)
        receiver = _txt(operand, sb)
        named = _args(call)
        line = call.start_position().row + 1
        notes: list[str] = []

        if method_name in GIN_METHODS:
            http_method = method_name
            path_arg = named[0] if named else None
            handler, hnote = _handler_of(named, 1, sb)
        elif method_name == "Any":
            http_method = "ANY"
            path_arg = named[0] if named else None
            handler, hnote = _handler_of(named, 1, sb)
        elif method_name == "Handle":
            # gin Handle = method-first. Decline only when arg0 is a path literal
            # ("/..."), which is the chi/gorilla path-first shape. Otherwise keep gin's
            # original permissive behavior: arg0 literal -> that's the method (as-is,
            # uppercased); non-literal arg0 -> UNKNOWN/dynamic method.
            if named and _is_string_literal(named[0]):
                if _strip_quotes(_txt(named[0], sb)).startswith("/"):
                    return []  # path-first -> let gorilla/chi claim it
                http_method = _strip_quotes(_txt(named[0], sb)).upper()
            else:
                http_method = "UNKNOWN"
                notes.append("dynamic method")
            path_arg = named[1] if len(named) > 1 else None
            handler, hnote = _handler_of(named, 2, sb)
        else:
            return []

        if hnote:
            notes.append(hnote)

        if _is_string_literal(path_arg):
            local_path = _strip_quotes(_txt(path_arg, sb))
        else:
            local_path = None
            notes.append("dynamic path")

        group_prefix, route_path, prefix_ok, pnote = _apply_var_prefix(
            receiver, local_path, ctx.var_prefixes[self.framework]
        )
        if pnote:
            notes.append(pnote)

        resolved = local_path is not None and http_method != "UNKNOWN" and prefix_ok

        return [RouteRecord(
            http_method=http_method, route_path=route_path, handler=handler,
            file_path=ctx.rel, line=line, framework=self.framework,
            extractor_version=self.version, group_prefix=group_prefix,
            resolved=resolved, notes="; ".join(notes) if notes else None,
        )]


class ChiRecognizer(Recognizer):
    framework = "chi"
    version = "chi-extractor/0.1"

    def scope_prefix(self, call, sb):
        # r.Route("/api", func(r){...}) -> push "/api" for the call subtree.
        field, _ = _selector(call)
        if field is None or _txt(field, sb) != "Route":
            return None
        named = _args(call)
        if len(named) >= 2 and named[1].kind() == "func_literal":
            return _route_path_literal(named[0], sb)
        return None

    def match(self, call, ctx):
        # chi method names (Get/Post/Handle/...) collide with very common Go method
        # calls, so chi only claims a call when its path argument is a "/"-leading
        # string literal followed by a handler -- the unambiguous route shape.
        sb = ctx.sb
        field, operand = _selector(call)
        if field is None or operand is None:
            return []
        fname = _txt(field, sb)
        named = _args(call)
        line = call.start_position().row + 1
        notes: list[str] = []

        if fname in CHI_METHODS:
            local_path = _route_path_literal(named[0], sb) if named else None
            if local_path is None or len(named) < 2:
                return []
            http_method = CHI_METHODS[fname]
            handler, hnote = _handler_of(named, 1, sb)
        elif fname in ("Method", "MethodFunc"):
            if len(named) < 3:
                return []
            local_path = _route_path_literal(named[1], sb)
            if local_path is None:
                return []
            if _is_string_literal(named[0]):
                http_method = _strip_quotes(_txt(named[0], sb)).upper()
            else:
                http_method = "UNKNOWN"
                notes.append("dynamic method")
            handler, hnote = _handler_of(named, 2, sb)
        elif fname == "Handle":
            # chi Handle = path-first; claim only a "/"-leading literal path + handler.
            local_path = _route_path_literal(named[0], sb) if named else None
            if local_path is None or len(named) < 2:
                return []
            http_method = "ANY"
            notes.append("no method filter")
            handler, hnote = _handler_of(named, 1, sb)
        else:
            return []  # Route/Group/Mount/Use handled elsewhere or skipped

        if hnote:
            notes.append(hnote)

        # chi uses lexical-scope prefix (the .Route stack), not a var map.
        group_prefix = ctx.lexical_prefix or None
        if local_path is None:
            route_path = None
        elif group_prefix is not None:
            route_path = _norm_path(group_prefix, local_path)
        else:
            route_path = _norm_path(local_path)

        resolved = local_path is not None and http_method != "UNKNOWN"

        return [RouteRecord(
            http_method=http_method, route_path=route_path, handler=handler,
            file_path=ctx.rel, line=line, framework=self.framework,
            extractor_version=self.version, group_prefix=group_prefix,
            resolved=resolved, notes="; ".join(notes) if notes else None,
        )]


class GorillaRecognizer(Recognizer):
    framework = "gorilla"
    version = "gorilla-extractor/0.1"

    _CORES = {"HandleFunc", "Handle"}

    def prefix_binding(self, rhs_call, sb):
        # s := X.PathPrefix("/api").Subrouter()
        field, operand = _selector(rhs_call)
        if field is None or _txt(field, sb) != "Subrouter":
            return None
        # operand should be X.PathPrefix("/lit")
        pfield, poperand = _selector(operand) if operand is not None else (None, None)
        if pfield is None or poperand is None or _txt(pfield, sb) != "PathPrefix":
            return None
        pnamed = _args(operand)
        literal = _strip_quotes(_txt(pnamed[0], sb)) if (pnamed and _is_string_literal(pnamed[0])) else None
        return (_txt(poperand, sb), literal)

    def _core_info(self, core_call, ctx):
        """If `core_call` is an unambiguous gorilla route core (HandleFunc/Handle with a
        "/"-leading literal path + handler, not stdlib net/http), return
        (receiver, local_path, handler, hnote); else None. The path-literal guard keeps
        common same-named calls (http.HandleFunc, mux.Handle on a ServeMux) from being
        mislabeled as routes."""
        sb = ctx.sb
        field, operand = _selector(core_call)
        if field is None or operand is None:
            return None
        receiver = _txt(operand, sb)
        if receiver == "http":          # net/http stdlib, not gorilla/mux
            return None
        named = _args(core_call)
        if len(named) < 2:
            return None
        local_path = _route_path_literal(named[0], sb)
        if local_path is None:
            return None
        handler, hnote = _handler_of(named, 1, sb)
        return receiver, local_path, handler, hnote

    def _build(self, receiver, local_path, handler, hnote, http_method,
               method_dynamic, line, ctx):
        notes: list[str] = []
        if method_dynamic:
            notes.append("dynamic method")
        if hnote:
            notes.append(hnote)
        group_prefix, route_path, prefix_ok, pnote = _apply_var_prefix(
            receiver, local_path, ctx.var_prefixes[self.framework]
        )
        if pnote:
            notes.append(pnote)
        resolved = local_path is not None and http_method != "UNKNOWN" and prefix_ok
        return RouteRecord(
            http_method=http_method, route_path=route_path, handler=handler,
            file_path=ctx.rel, line=line, framework=self.framework,
            extractor_version=self.version, group_prefix=group_prefix,
            resolved=resolved, notes="; ".join(notes) if notes else None,
        )

    def match(self, call, ctx):
        sb = ctx.sb
        field, operand = _selector(call)
        if field is None or operand is None:
            return []
        fname = _txt(field, sb)
        line = call.start_position().row + 1

        if fname == "Methods":
            # core.Methods("GET", "POST") -- core is the operand call.
            if operand.kind() != "call_expression":
                return []
            cfield, _ = _selector(operand)
            if cfield is None or _txt(cfield, sb) not in self._CORES:
                return []
            info = self._core_info(operand, ctx)
            if info is None:
                return []
            receiver, local_path, handler, hnote = info
            # mark the inner core consumed so the bare-core visit doesn't double-emit
            ctx.consumed.add((operand.start_byte(), operand.end_byte()))
            method_args = _args(call)
            methods = [_strip_quotes(_txt(a, sb)).upper() for a in method_args if _is_string_literal(a)]
            out = []
            if not methods:
                out.append(self._build(receiver, local_path, handler, hnote,
                                        "UNKNOWN", True, line, ctx))
            else:
                for m in methods:  # one row per method
                    out.append(self._build(receiver, local_path, handler, hnote,
                                            m, False, line, ctx))
            return out

        if fname in self._CORES:
            # bare HandleFunc/Handle (not under a .Methods chain) -> matches all methods
            info = self._core_info(call, ctx)
            if info is None:
                return []
            receiver, local_path, handler, hnote = info
            rec = self._build(receiver, local_path, handler, hnote, "ANY", False, line, ctx)
            extra = "no method filter (all methods)"
            rec.notes = f"{rec.notes}; {extra}" if rec.notes else extra
            return [rec]

        return []


RECOGNIZERS = [GinRecognizer(), GorillaRecognizer(), ChiRecognizer()]


# ----- shared walker -----------------------------------------------------------

def _walk(node, ctx, out):
    if node.kind() == "call_expression":
        key = (node.start_byte(), node.end_byte())
        if key not in ctx.consumed:
            for rec in RECOGNIZERS:
                produced = rec.match(node, ctx)
                if produced:
                    out.extend(produced)
                    break

    # lexical-scope prefix: if a recognizer opens a prefixed closure, descend with it pushed
    child_prefix = ctx.lexical_prefix
    if node.kind() == "call_expression":
        for rec in RECOGNIZERS:
            sp = rec.scope_prefix(node, ctx.sb)
            if sp is not None:
                child_prefix = _norm_path(ctx.lexical_prefix, sp)
                break

    if child_prefix != ctx.lexical_prefix:
        saved = ctx.lexical_prefix
        ctx.lexical_prefix = child_prefix
        for c in _children(node):
            _walk(c, ctx, out)
        ctx.lexical_prefix = saved
    else:
        for c in _children(node):
            _walk(c, ctx, out)


# ----- public entry -------------------------------------------------------------

def extract_routes(repo_root: Path) -> list[RouteRecord]:
    parser = get_parser("go")
    records: list[RouteRecord] = []
    for go_file in sorted(repo_root.rglob("*.go")):
        if "/vendor/" in go_file.as_posix():
            continue
        text = go_file.read_bytes().decode("utf-8", "replace")
        sb = text.encode("utf-8")
        root = parser.parse(text).root_node()
        rel = go_file.relative_to(repo_root).as_posix()

        var_prefixes = {r.framework: _resolve_var_prefixes(root, sb, r) for r in RECOGNIZERS}
        ctx = WalkContext(sb=sb, rel=rel, var_prefixes=var_prefixes,
                          lexical_prefix="", consumed=set())
        _walk(root, ctx, records)
    return records
