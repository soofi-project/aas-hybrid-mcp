"""Pre-validator for Cypher queries sent to query_aas_graph.

Mode is controlled by the STRICT_READ_VALIDATION environment variable:
  off    (default) — validator is a no-op; all queries pass through
  warn   — query executes; forbidden patterns surfaced in _warnings
  strict — query is blocked; structured error returned, no Neo4j call

The query is parsed (vendored ANTLR grammar, see ``cypher_grammar/``) and the
rules are checked on the expression tree. A value read from ``idShort``,
``id`` or ``assetType`` is tracked through functions, aliases (``WITH`` /
``UNWIND`` / list comprehensions / ``reduce``), bracket access
(``x['idShort']``) and arithmetic, so a wrapper does not hide it:

  idShort_contains_or_regex — CONTAINS / STARTS WITH / ENDS WITH / =~ on an
                               idShort value (raw or derived)
  id_contains_or_regex      — the same on an id value
  idShort_transformed_compare / id_transformed_compare
                             — =, <>, IN on a transformed value (toLower,
                               substring, split, ...), a range comparison
                               (<, >, <=, >=) on the value, a derived value
                               used as a condition (e.g.
                               apoc.text.fuzzyMatch(x.idShort, 'a')) or as the
                               subject of a simple CASE
  assetType_match           — any comparison or string predicate on assetType

Allowed: the raw property (or ``toString``/``coalesce``/``collect`` of it)
with =, <>, IN against any value, IS [NOT] NULL, and uses that are not a
comparison (projection, ORDER BY, SET, count/size/...). A predicate is checked
wherever it stands, also in RETURN (``RETURN x.idShort CONTAINS 'a'`` is
rejected).

Aliases are bound in document order; binding a name again replaces the old
value. Not tracked: values put into a map and read back (``{s: x.idShort}``),
dynamic keys (``x[k]``) and keys built at runtime.

Queries the grammar cannot parse are checked with the regex rules below,
which only see the plain forms. If such a query also mentions a tracked
property together with a partial-match operator, it is reported as
``unverified_query`` (the tool then lets Neo4j check the syntax first).
"""

import logging
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field

from aas_hybrid_mcp.cypher_grammar import CypherParser, parse

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

UNVERIFIED_RULE = "unverified_query"


@dataclass
class Violation:
    rule: str
    hint: str
    match: str


@dataclass
class ValidationResult:
    allowed: bool
    violations: list[Violation] = field(default_factory=list)
    # "parser" or "regex" (fallback for queries the grammar cannot parse)
    checked_by: str = "parser"


# ---------------------------------------------------------------------------
# Hints — local to query_aas_graph: what was rejected, why, the allowed form
# ---------------------------------------------------------------------------

_HINT_IDSHORT = (
    "Partial matching on idShort (CONTAINS, STARTS WITH, ENDS WITH, =~), also on a "
    "value derived from it (toLower, toString, an alias, x['idShort']), is not "
    "allowed: idShort values are chosen freely and carry no reliable meaning. "
    "Compare the raw property with = or IN against a known idShort, "
    "e.g. WHERE x.idShort = 'ExactName'. Identify submodels by their semantic id "
    "via HAS_SEMANTIC_ID."
)
_HINT_ID = (
    "Partial matching on id (CONTAINS, STARTS WITH, ENDS WITH, =~), also on a value "
    "derived from it, is not allowed: an id is an identifier, not a description. "
    "Compare the raw property with = or IN against a known id, "
    "e.g. WHERE x.id = 'urn:...'. Identify submodels by their semantic id via "
    "HAS_SEMANTIC_ID."
)
_HINT_TRANSFORMED = (
    "A comparison on a transformed {prop} (toLower, substring, split, a function "
    "such as apoc.text.*, a CASE on it) or a range comparison (<, >) on it is a "
    "partial match as well. Compare the raw property with = or IN, "
    "e.g. WHERE x.{prop} = 'ExactValue'."
)
_HINT_ASSETTYPE = (
    "assetType is often null and not a reliable lookup; it may not be compared at "
    "all. Classify submodels by their semantic id via HAS_SEMANTIC_ID; tell type "
    "from instance via DERIVED_FROM."
)
_HINT_UNVERIFIED = (
    "The validator cannot read the syntax shown in match after 'Failed to parse:' "
    "(Neo4j may accept it), so "
    "a partial match on idShort, id or assetType could not be ruled out. Write "
    "that part another way or leave it out, and compare idShort and id only as the "
    "raw property with = or IN."
)
_SNIPPET = 40  # characters of the query shown from the parse error on

# ---------------------------------------------------------------------------
# Regex fallback (plain forms only)
# ---------------------------------------------------------------------------

_STR_OP = r"(?:CONTAINS\b|STARTS\s+WITH\b|ENDS\s+WITH\b|=~)"


def _prop(name: str) -> str:
    # x.idShort, x.`idShort`, x['idShort'], optionally closed by wrapper parens
    return rf"(?:\.\s*`?{name}`?\b|\[\s*['\"]{name}['\"]\s*\])\s*\)*\s*"


_RULES: list[tuple[str, re.Pattern, str]] = [
    ("idShort_contains_or_regex", re.compile(_prop("idShort") + _STR_OP, re.I), _HINT_IDSHORT),
    ("id_contains_or_regex", re.compile(_prop("id") + _STR_OP, re.I), _HINT_ID),
    ("assetType_match",
     re.compile(_prop("assetType") + r"(?:" + _STR_OP + r"|=(?!~)|<>|!=)", re.I), _HINT_ASSETTYPE),
]
_MENTIONS_TRACKED = re.compile(_prop("(?:idShort|id|assetType)"), re.I)
_PARTIAL_OP = re.compile(_STR_OP + r"|apoc\.text\.", re.I)


def _regex_violations(cypher: str, error_offset: int = 0) -> list[Violation]:
    found = [
        Violation(rule=name, hint=hint, match=m.group(0).strip())
        for name, pattern, hint in _RULES
        for m in pattern.finditer(cypher)
    ]
    if not found and _MENTIONS_TRACKED.search(cypher) and _PARTIAL_OP.search(cypher):
        snippet = cypher[error_offset:error_offset + _SNIPPET].split("\n")[0].strip()
        found.append(Violation(rule=UNVERIFIED_RULE, hint=_HINT_UNVERIFIED,
                               match=f"Failed to parse: {snippet or cypher[-_SNIPPET:].strip()}"))
    return found


# ---------------------------------------------------------------------------
# Tree check
# ---------------------------------------------------------------------------

_TRACKED = {"idshort": "idShort", "id": "id", "assettype": "assetType"}
# Result equals the argument for an exact comparison.
_VALUE_PRESERVING = {"tostring", "coalesce", "collect"}
# Result says nothing about the argument's content.
_NO_TAINT = {"count", "size", "length", "isempty", "exists", "type", "labels",
             "id", "elementid", "keys"}

P = CypherParser


@dataclass(frozen=True)
class _Taint:
    prop: str  # idShort | id | assetType
    raw: bool  # True: the value itself; False: derived from it


def _derived(taints) -> "_Taint | None":
    """Taint of a compound expression (first tracked property wins)."""
    for t in taints:
        if t is not None:
            return _Taint(t.prop, raw=False)
    return None


def _string_literal(ctx) -> str | None:
    text = ctx.getText()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return None


def _rule_children(ctx) -> list:
    return [c for c in (ctx.children or []) if hasattr(c, "getRuleIndex")]


def _violates_compare(t: "_Taint | None") -> bool:
    """A value that may not be used as a comparison operand / condition."""
    return t is not None and (t.prop == "assetType" or not t.raw)


class _Checker:
    """Single pass in document order: bind aliases, check predicates."""

    def __init__(self) -> None:
        self.env: dict[str, _Taint] = {}
        self.violations: list[Violation] = []

    # -- taint of an expression (pure; reads the current bindings) -----------

    def taint(self, ctx) -> "_Taint | None":
        if ctx is None or not hasattr(ctx, "getRuleIndex"):
            return None
        if isinstance(ctx, P.PropertyExpressionContext):
            names = ctx.name()
            if names:
                tracked = _TRACKED.get(names[-1].getText().strip("`").lower())
                return _Taint(tracked, raw=True) if tracked else None
            return self.taint(ctx.atom())
        if isinstance(ctx, P.AtomicExpressionContext):
            base = self.taint(ctx.propertyOrLabelExpression())
            for sub in ctx.listExpression():
                exprs = sub.expression()
                key = _string_literal(exprs[0]) if len(exprs) == 1 and sub.RANGE() is None else None
                tracked = _TRACKED.get(key.lower()) if key else None
                base = _Taint(tracked, raw=True) if tracked else _derived([base])
            return base
        if isinstance(ctx, P.FunctionInvocationContext):
            fname = ctx.invocationName().getText().lower()
            args = ctx.expressionChain()
            arg_taints = [self.taint(e) for e in args.expression()] if args else []
            if fname in _NO_TAINT and all(t is None or t.raw for t in arg_taints):
                # count(x.idShort), size(collect(...)): nothing about the content.
                # size(split(x.idShort, 'a')) stays derived: that is a substring test.
                return None
            if fname in _VALUE_PRESERVING and arg_taints and arg_taints[0] is not None:
                return arg_taints[0]
            return _derived(arg_taints)
        if isinstance(ctx, (P.ExistsFunctionContext, P.SubqueryExistContext,
                            P.SubqueryCountContext, P.CountAllContext, P.FilterWithContext)):
            return None  # boolean or count
        if isinstance(ctx, P.ListComprehensionContext):
            fe = ctx.filterExpression()
            elem = self.taint(fe.expression())
            if ctx.expression() is None:
                return elem
            with self._bound(fe.symbol().getText(), elem):
                return self.taint(ctx.expression())
        if isinstance(ctx, P.PatternComprehensionContext):
            return self.taint(ctx.expression())
        if isinstance(ctx, P.SymbolContext):
            return self.env.get(ctx.getText())
        if isinstance(ctx, P.AtomContext) and ctx.symbol() is not None:
            return self.env.get(ctx.symbol().getText())
        if isinstance(ctx, P.ParenthesizedExpressionContext):
            return self.taint(ctx.expression())
        # Boolean results carry no taint.
        if isinstance(ctx, P.ComparisonExpressionContext) and ctx.comparisonSigns():
            return None
        if isinstance(ctx, P.StringListNullExpressionContext) and ctx.getChildCount() > 1:
            return None
        if isinstance(ctx, P.NotExpressionContext) and ctx.NOT():
            return None
        if isinstance(ctx, (P.ExpressionContext, P.XorExpressionContext, P.AndExpressionContext)) \
                and ctx.getChildCount() > 1:
            return None
        # Generic: pass-through for a single child, derived for compounds.
        rules = _rule_children(ctx)
        if len(rules) == 1 and len(ctx.children) == 1:
            return self.taint(rules[0])
        return _derived(self.taint(c) for c in rules)

    # -- violations ----------------------------------------------------------

    @staticmethod
    def _text(ctx) -> str:
        return ctx.start.getInputStream().getText(ctx.start.start, ctx.stop.stop)

    def add(self, t: _Taint, kind: str, ctx) -> None:
        if t.prop == "assetType":
            rule, hint = "assetType_match", _HINT_ASSETTYPE
        elif kind == "string":
            rule = f"{t.prop}_contains_or_regex"
            hint = _HINT_IDSHORT if t.prop == "idShort" else _HINT_ID
        else:
            rule = f"{t.prop}_transformed_compare"
            hint = _HINT_TRANSFORMED.format(prop=t.prop)
        self.violations.append(Violation(rule=rule, hint=hint, match=self._text(ctx)))

    def check_predicate(self, ctx) -> None:
        if isinstance(ctx, P.StringListNullExpressionContext):
            lhs = self.taint(ctx.addSubExpression())
            if ctx.stringExpression() is not None:
                t = lhs or self.taint(ctx.stringExpression().addSubExpression())
                if t is not None:
                    self.add(t, "string", ctx)
            elif ctx.inExpression() is not None:
                rhs = self.taint(ctx.inExpression().addSubExpression())
                if _violates_compare(lhs):
                    self.add(lhs, "compare", ctx)
                elif rhs is not None and (rhs.prop == "assetType" or not rhs.raw):
                    self.add(rhs, "compare", ctx)
        elif isinstance(ctx, P.ComparisonExpressionContext) and ctx.comparisonSigns():
            operands = ctx.stringListNullExpression()
            for i, sign in enumerate(ctx.comparisonSigns()):
                equality = sign.getText() in ("=", "<>", "!=")
                for t in (self.taint(operands[i]), self.taint(operands[i + 1])):
                    if t is not None and (t.prop == "assetType" or not equality or not t.raw):
                        self.add(t, "compare", ctx)
                        break

    def check_condition(self, expr) -> None:
        """A derived value used directly as a condition (WHERE f(x.idShort))."""
        node = expr
        # descend through OR / XOR / AND / NOT to the operands
        if isinstance(node, (P.ExpressionContext, P.XorExpressionContext, P.AndExpressionContext)):
            for c in _rule_children(node):
                self.check_condition(c)
            return
        if isinstance(node, P.NotExpressionContext):
            self.check_condition(node.comparisonExpression())
            return
        if isinstance(node, P.ComparisonExpressionContext) and node.comparisonSigns():
            return
        if isinstance(node, P.StringListNullExpressionContext) and node.getChildCount() > 1:
            return
        # single-child chain down to the atom
        while True:
            rules = _rule_children(node)
            if isinstance(node, P.ParenthesizedExpressionContext):
                self.check_condition(node.expression())
                return
            if len(rules) != 1 or len(node.children) != 1:
                break
            node = rules[0]
        t = self.taint(node)
        if _violates_compare(t):
            self.add(t, "compare", node)

    def check_case(self, ctx) -> None:
        children = ctx.children or []
        whens = [children[i + 1] for i, c in enumerate(children)
                 if not hasattr(c, "getRuleIndex") and c.getText().upper() == "WHEN"]
        if len(children) > 1 and hasattr(children[1], "getRuleIndex"):
            # simple CASE: CASE subject WHEN v compares subject = v
            for e in [children[1], *whens]:
                t = self.taint(e)
                if _violates_compare(t):
                    self.add(t, "compare", e)
                    break
        else:
            for cond in whens:
                self.check_condition(cond)

    # -- walk ------------------------------------------------------------------

    def bind(self, name: str, t: "_Taint | None") -> None:
        if t is None:
            self.env.pop(name, None)
        else:
            self.env[name] = t

    @contextmanager
    def _bound(self, name: str, t: "_Taint | None"):
        """Temporary binding, e.g. the variable of a list comprehension."""
        saved = self.env.get(name)
        self.bind(name, t)
        try:
            yield
        finally:
            self.bind(name, saved)

    def walk(self, ctx) -> None:
        if not hasattr(ctx, "getRuleIndex"):
            return
        if isinstance(ctx, P.ProjectionItemContext):
            self.walk(ctx.expression())
            if ctx.symbol() is not None:
                self.bind(ctx.symbol().getText(), self.taint(ctx.expression()))
            return
        if isinstance(ctx, P.UnwindStContext):
            self.walk(ctx.expression())
            self.bind(ctx.symbol().getText(), self.taint(ctx.expression()))
            return
        if isinstance(ctx, P.FilterExpressionContext):
            # x IN list WHERE pred: x carries the list's taint
            self.walk(ctx.expression())
            self.bind(ctx.symbol().getText(), self.taint(ctx.expression()))
            if ctx.where() is not None:
                self.walk(ctx.where())
            return
        if isinstance(ctx, P.ReduceExpressionContext):
            init, body = ctx.expression(0), ctx.expression(1)
            self.walk(init)
            self.bind(ctx.symbol().getText(), self.taint(init))
            self.walk(ctx.filterExpression())
            self.walk(body)
            return
        if isinstance(ctx, P.WhereContext):
            self.check_condition(ctx.expression())
        elif isinstance(ctx, P.NodePatternContext) and ctx.WHERE() is not None:
            self.check_condition(ctx.expression())
        elif isinstance(ctx, P.CaseExpressionContext):
            self.check_case(ctx)
        else:
            self.check_predicate(ctx)
        for c in _rule_children(ctx):
            self.walk(c)


def _check(cypher: str) -> tuple[list[Violation], str]:
    """Violations and which check produced them ("parser" or "regex")."""
    result = parse(cypher)
    if not result.ok:
        err = result.error
        log.info("cypher validator: regex fallback (%s:%s %s)", err.line, err.column, err.message)
        return _regex_violations(cypher, err.offset), "regex"
    checker = _Checker()
    checker.walk(result.tree)
    return checker.violations, "parser"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def validate(cypher: str, mode: str | None = None) -> ValidationResult:
    """Validate *cypher* against the forbidden patterns.

    ``mode`` overrides STRICT_READ_VALIDATION env var — useful in tests.
    """
    effective_mode = mode or os.environ.get("STRICT_READ_VALIDATION", "off")
    if effective_mode == "off":
        return ValidationResult(allowed=True)

    violations, checked_by = _check(cypher)

    if effective_mode == "strict":
        return ValidationResult(allowed=not violations, violations=violations, checked_by=checked_by)

    # warn: query runs, but violations are reported
    return ValidationResult(allowed=True, violations=violations, checked_by=checked_by)
