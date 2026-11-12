"""Pre-validator for Cypher queries sent to query_aas_graph.

Mode is controlled by the STRICT_READ_VALIDATION environment variable:
  off    (default) — validator is a no-op; all queries pass through
  warn   — query executes; forbidden patterns surfaced in _warnings
  strict — query is blocked; structured error returned, no Neo4j call

The query is parsed (vendored ANTLR grammar, see ``cypher_grammar/``) and the
rules are checked on the expression tree. A value read from ``idShort``,
``id`` or ``assetType`` is tracked through functions, aliases (``WITH`` /
``UNWIND`` / list comprehensions), bracket access (``x['idShort']``) and
arithmetic, so a wrapper does not hide it:

  idShort_contains_or_regex — CONTAINS / STARTS WITH / ENDS WITH / =~ on an
                               idShort value (raw or derived)
  id_contains_or_regex      — the same on an id value
  idShort_transformed_compare / id_transformed_compare
                             — =, <>, IN on a transformed value
                               (toLower, substring, split, ...) or a range
                               comparison (<, >, <=, >=) on the value
  assetType_match           — any comparison or string predicate on assetType

Allowed: the raw property (or ``toString``/``coalesce``/``collect`` of it)
with =, <>, IN against any value, IS [NOT] NULL, and every use outside a
predicate (RETURN, ORDER BY, ...).

Queries the grammar cannot parse fall back to the regex rules below, which
only see the direct forms.
"""

import os
import re
from dataclasses import dataclass, field

from aas_hybrid_mcp.cypher_grammar import CypherParser, parse

# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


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
    "Comparing a transformed {prop} (toLower, substring, split, ...) or a range "
    "comparison (<, >) on it is a partial match as well. Compare the raw property "
    "with = or IN, e.g. WHERE x.{prop} = 'ExactValue'."
)
_HINT_ASSETTYPE = (
    "assetType is often null and not a reliable lookup. Classify submodels by "
    "their semantic id via HAS_SEMANTIC_ID; tell type from instance via "
    "DERIVED_FROM."
)

# ---------------------------------------------------------------------------
# Regex fallback (direct forms only)
# ---------------------------------------------------------------------------


@dataclass
class _Rule:
    name: str
    pattern: re.Pattern
    hint: str


_STR_OP = r"(CONTAINS\b|STARTS\s+WITH\b|ENDS\s+WITH\b|=~)"

_RULES: list[_Rule] = [
    _Rule(
        name="toLower_id_contains",
        pattern=re.compile(r"\btoLower\([^)]*\.id(?:Short)?\)\s+" + _STR_OP, re.IGNORECASE),
        hint=_HINT_IDSHORT,
    ),
    _Rule(
        name="idShort_contains_or_regex",
        pattern=re.compile(r"\b\w+\.idShort\s+" + _STR_OP, re.IGNORECASE),
        hint=_HINT_IDSHORT,
    ),
    _Rule(
        name="id_contains_or_regex",
        pattern=re.compile(r"\b\w+\.id\s+" + _STR_OP, re.IGNORECASE),
        hint=_HINT_ID,
    ),
    _Rule(
        name="assetType_match",
        pattern=re.compile(r"\b\w+\.assetType\s+(CONTAINS\b|STARTS\s+WITH\b|ENDS\s+WITH\b|=~|=|<>)",
                           re.IGNORECASE),
        hint=_HINT_ASSETTYPE,
    ),
]


def _regex_violations(cypher: str) -> list[Violation]:
    return [
        Violation(rule=rule.name, hint=rule.hint, match=m.group(0))
        for rule in _RULES
        for m in rule.pattern.finditer(cypher)
    ]


# ---------------------------------------------------------------------------
# Tree check
# ---------------------------------------------------------------------------

_TRACKED = {"idshort": "idShort", "id": "id", "assettype": "assetType"}
# Functions whose result equals the argument for an exact comparison.
_VALUE_PRESERVING = {"tostring", "coalesce", "collect"}

P = CypherParser


@dataclass(frozen=True)
class _Taint:
    prop: str  # idShort | id | assetType
    raw: bool  # True: the value itself; False: derived from it


def _merge(taints: list["_Taint | None"]) -> "_Taint | None":
    """Derived taint of a compound expression (first tracked property wins)."""
    for t in taints:
        if t is not None:
            return _Taint(t.prop, raw=False)
    return None


def _string_literal(ctx) -> str | None:
    """'idShort' if *ctx* is (a chain down to) a string literal, else None."""
    text = ctx.getText()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return None


class _Checker:
    def __init__(self, parser: CypherParser) -> None:
        self.parser = parser
        self.env: dict[str, _Taint] = {}
        self.violations: list[Violation] = []

    # -- taint of an expression ------------------------------------------------

    def taint(self, ctx) -> "_Taint | None":
        if ctx is None or not hasattr(ctx, "getChildCount"):
            return None
        if isinstance(ctx, P.PropertyExpressionContext):
            names = ctx.name()
            if names:
                tracked = _TRACKED.get(names[-1].getText().strip("`").lower())
                if tracked:
                    return _Taint(tracked, raw=True)
                return None
            return self.taint(ctx.atom())
        if isinstance(ctx, P.AtomicExpressionContext):
            base = self.taint(ctx.propertyOrLabelExpression())
            for sub in ctx.listExpression():
                key = _string_literal(sub.expression(0)) if len(sub.expression()) == 1 and sub.RANGE() is None else None
                tracked = _TRACKED.get(key.lower()) if key else None
                base = _Taint(tracked, raw=True) if tracked else _merge([base])
            return base
        if isinstance(ctx, P.FunctionInvocationContext):
            args = ctx.expressionChain()
            arg_taints = [self.taint(e) for e in args.expression()] if args else []
            fname = ctx.invocationName().getText().lower()
            if fname in _VALUE_PRESERVING and arg_taints and arg_taints[0] is not None:
                return arg_taints[0]
            return _merge(arg_taints)
        if isinstance(ctx, P.SymbolContext):
            return self.env.get(ctx.getText())
        if isinstance(ctx, P.AtomContext) and ctx.symbol() is not None:
            return self.env.get(ctx.symbol().getText())
        if isinstance(ctx, P.ParenthesizedExpressionContext):
            return self.taint(ctx.expression())
        if isinstance(ctx, P.ComparisonExpressionContext) and ctx.comparisonSigns():
            return None  # boolean
        if isinstance(ctx, P.StringListNullExpressionContext) and ctx.getChildCount() > 1:
            return None  # boolean
        if isinstance(ctx, P.NotExpressionContext) and ctx.NOT():
            return None
        if isinstance(ctx, (P.ExpressionContext, P.XorExpressionContext, P.AndExpressionContext)) \
                and ctx.getChildCount() > 1:
            return None  # boolean
        # Generic: pass-through for a single child, derived for compounds.
        rule_children = [c for c in (ctx.children or []) if hasattr(c, "getRuleIndex")]
        if len(rule_children) == 1 and len(ctx.children) == 1:
            return self.taint(rule_children[0])
        return _merge([self.taint(c) for c in rule_children])

    # -- bindings (aliases) ----------------------------------------------------

    def bind(self, name: str, t: "_Taint | None") -> None:
        # Sticky: once a name carried a tracked value it stays tracked.
        if t is not None and name not in self.env:
            self.env[name] = t

    def collect_bindings(self, ctx) -> None:
        """Document-order pass: record aliases that carry a tracked value."""
        if isinstance(ctx, P.ProjectionItemContext) and ctx.symbol() is not None:
            self.bind(ctx.symbol().getText(), self.taint(ctx.expression()))
        elif isinstance(ctx, (P.UnwindStContext, P.FilterExpressionContext)):
            # UNWIND list AS x / [x IN list ...]: x carries the list's taint
            # (an element of collect(n.idShort) is the raw value).
            self.bind(ctx.symbol().getText(), self.taint(ctx.expression()))
        for c in ctx.children or []:
            if hasattr(c, "getRuleIndex"):
                self.collect_bindings(c)

    # -- predicate check -------------------------------------------------------

    def text(self, ctx) -> str:
        start, stop = ctx.start.start, ctx.stop.stop
        return ctx.start.getInputStream().getText(start, stop)

    def add(self, t: _Taint, kind: str, ctx) -> None:
        if t.prop == "assetType":
            rule, hint = "assetType_match", _HINT_ASSETTYPE
        elif kind == "string":
            rule = f"{t.prop}_contains_or_regex"
            hint = _HINT_IDSHORT if t.prop == "idShort" else _HINT_ID
        else:
            rule = f"{t.prop}_transformed_compare"
            hint = _HINT_TRANSFORMED.format(prop=t.prop)
        self.violations.append(Violation(rule=rule, hint=hint, match=self.text(ctx)))

    def check(self, ctx) -> None:
        if isinstance(ctx, P.StringListNullExpressionContext):
            lhs = self.taint(ctx.addSubExpression())
            if ctx.stringExpression() is not None:
                rhs = self.taint(ctx.stringExpression().addSubExpression())
                t = lhs or rhs
                if t is not None:
                    self.add(t, "string", ctx)
            elif ctx.inExpression() is not None:
                rhs = self.taint(ctx.inExpression().addSubExpression())
                if lhs is not None and (not lhs.raw or lhs.prop == "assetType"):
                    self.add(lhs, "compare", ctx)
                elif rhs is not None and not rhs.raw:
                    self.add(rhs, "compare", ctx)
        elif isinstance(ctx, P.ComparisonExpressionContext) and ctx.comparisonSigns():
            operands = ctx.stringListNullExpression()
            for i, sign in enumerate(ctx.comparisonSigns()):
                pair = [self.taint(operands[i]), self.taint(operands[i + 1])]
                equality = sign.getText() in ("=", "<>", "!=")
                for t in pair:
                    if t is None:
                        continue
                    if t.prop == "assetType" or not equality or not t.raw:
                        self.add(t, "compare", ctx)
                        break
        for c in ctx.children or []:
            if hasattr(c, "getRuleIndex"):
                self.check(c)


def _tree_violations(cypher: str) -> list[Violation] | None:
    """Violations from the tree check, or None if the query does not parse."""
    result = parse(cypher)
    if not result.ok:
        return None
    checker = _Checker(result.parser)
    checker.collect_bindings(result.tree)
    checker.check(result.tree)
    return checker.violations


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

    violations = _tree_violations(cypher)
    checked_by = "parser"
    if violations is None:
        violations = _regex_violations(cypher)
        checked_by = "regex"

    if effective_mode == "strict":
        return ValidationResult(allowed=not violations, violations=violations, checked_by=checked_by)

    # warn: query runs, but violations are reported
    return ValidationResult(allowed=True, violations=violations, checked_by=checked_by)
