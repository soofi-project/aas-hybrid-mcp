"""Cypher parser (ANTLR4) used by the read validator.

The grammar is vendored from antlr/grammars-v4 and patched for the Neo4j syntax
that runtime agents actually send; see README.md in this directory.
"""

from dataclasses import dataclass

from antlr4 import CommonTokenStream, InputStream
from antlr4.error.ErrorListener import ErrorListener

from .generated.CypherLexer import CypherLexer
from .generated.CypherParser import CypherParser


@dataclass
class SyntaxErrorInfo:
    line: int
    column: int  # 0-based, as ANTLR reports it
    message: str
    offset: int  # character offset of the error in the query text


@dataclass
class ParseResult:
    tree: CypherParser.ScriptContext | None
    parser: CypherParser
    tokens: CommonTokenStream
    error: SyntaxErrorInfo | None

    @property
    def ok(self) -> bool:
        return self.error is None


class _FirstError(ErrorListener):
    def __init__(self, text: str) -> None:
        self.text = text
        self.error: SyntaxErrorInfo | None = None

    def syntaxError(self, recognizer, offendingSymbol, line, column, msg, e):  # noqa: N802 (ANTLR API)
        if self.error is not None:
            return
        start = getattr(offendingSymbol, "start", -1)
        if start is None or start < 0:  # lexer error: no token, use line/column
            lines = self.text.split("\n")
            start = sum(len(x) + 1 for x in lines[: line - 1]) + column
        self.error = SyntaxErrorInfo(line=line, column=column, message=msg,
                                     offset=min(start, len(self.text)))


def parse(cypher: str) -> ParseResult:
    """Parse *cypher*. On a syntax error ``tree`` may be partial; check ``ok``."""
    listener = _FirstError(cypher)
    lexer = CypherLexer(InputStream(cypher))
    lexer.removeErrorListeners()
    lexer.addErrorListener(listener)
    tokens = CommonTokenStream(lexer)
    parser = CypherParser(tokens)
    parser.removeErrorListeners()
    parser.addErrorListener(listener)
    tree = parser.script()
    return ParseResult(tree=tree, parser=parser, tokens=tokens, error=listener.error)


__all__ = ["CypherLexer", "CypherParser", "ParseResult", "SyntaxErrorInfo", "parse"]
