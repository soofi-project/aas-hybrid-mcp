/*
 [The "BSD licence"]
 Copyright (c) 2022 Boris Zhguchev
 All rights reserved.

 Redistribution and use in source and binary forms with or without
 modification are permitted provided that the following conditions
 are met:
 1. Redistributions of source code must retain the above copyright
    notice this list of conditions and the following disclaimer.
 2. Redistributions in binary form must reproduce the above copyright
    notice this list of conditions and the following disclaimer in the
    documentation and/or other materials provided with the distribution.
 3. The name of the author may not be used to endorse or promote products
    derived from this software without specific prior written permission.

 THIS SOFTWARE IS PROVIDED BY THE AUTHOR ``AS IS'' AND ANY EXPRESS OR
 IMPLIED WARRANTIES INCLUDING BUT NOT LIMITED TO THE IMPLIED WARRANTIES
 OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
 IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY DIRECT INDIRECT
 INCIDENTAL SPECIAL EXEMPLARY OR CONSEQUENTIAL DAMAGES (INCLUDING BUT
 NOT LIMITED TO PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE
 DATA OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
 THEORY OF LIABILITY WHETHER IN CONTRACT STRICT LIABILITY OR TORT
 (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF
 THIS SOFTWARE EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
*/

// $antlr-format alignTrailingComments true, columnLimit 150, minEmptyLines 1, maxEmptyLinesToKeep 1, reflowComments false, useTab false
// $antlr-format allowShortRulesOnASingleLine false, allowShortBlocksOnASingleLine true, alignSemicolons hanging, alignColons hanging

parser grammar CypherParser;

options {
    tokenVocab = CypherLexer;
}

script
    : queryPrefix* query SEMI? EOF // PATCH(aas-hybrid-mcp #22): queryPrefix
    ;

// PATCH(aas-hybrid-mcp #22): EXPLAIN / PROFILE / CYPHER 5 [option=value ...]
queryPrefix
    : {self._input.LT(1).text.lower() in ("explain", "profile")}? ID
    | {self._input.LT(1).text.lower() == "cypher"}? ID DIGIT? (ID ASSIGN (ID | DIGIT))*
    ;

// statements
query
    : regularQuery
    | standaloneCall
    ;

regularQuery
    : singleQuery unionSt*
    ;

singleQuery
    : singlePartQ
    | multiPartQ
    ;

standaloneCall
    : CALL invocationName parenExpressionChain? (YIELD (MULT | yieldItems))?
    ;

returnSt
    : RETURN projectionBody
    ;

withSt
    : WITH projectionBody where?
    ;

skipSt
    : SKIP_W expression
    ;

limitSt
    : LIMIT expression
    ;

projectionBody
    : DISTINCT? projectionItems orderSt? skipSt? limitSt?
    ;

projectionItems
    : (MULT | projectionItem) (COMMA projectionItem)*
    ;

projectionItem
    : expression (AS symbol)?
    ;

orderItem
    : expression (ASCENDING | ASC | DESCENDING | DESC)? nullsOrder? // PATCH(aas-hybrid-mcp #22): nullsOrder
    ;

// PATCH(aas-hybrid-mcp #22): NULLS FIRST / NULLS LAST
nullsOrder
    : {self._input.LT(1).text.lower() == "nulls" and self._input.LT(2).text.lower() in ("first", "last")}? ID ID
    ;

orderSt
    : ORDER BY orderItem (COMMA orderItem)*
    ;

singlePartQ
    : readingStatement* (returnSt | updatingStatement+ returnSt?)
    ;

multiPartQ
    : readingStatement* ((readingStatement | updatingStatement)* withSt)+ singlePartQ
    ;

matchSt
    : OPTIONAL? MATCH patternWhere
    ;

unwindSt
    : UNWIND expression AS symbol
    ;

readingStatement
    : matchSt
    | unwindSt
    | queryCallSt
    | subqueryCallSt // PATCH(aas-hybrid-mcp #22)
    ;

// PATCH(aas-hybrid-mcp #22): CALL { ... } and CALL (x, y) { ... } subqueries
subqueryCallSt
    : OPTIONAL? CALL (LPAREN (MULT | symbol (COMMA symbol)*)? RPAREN)? LBRACE subqueryBody RBRACE
    ;

// PATCH(aas-hybrid-mcp #22): body of EXISTS/COUNT/COLLECT/CALL braces
subqueryBody
    : regularQuery
    | readingStatement+ withSt? // MATCH ... [WHERE ...] without RETURN (EXISTS/COUNT)
    | patternWhere
    ;

updatingStatement
    : createSt
    | mergeSt
    | deleteSt
    | setSt
    | removeSt
    ;

deleteSt
    : DETACH? DELETE expressionChain
    ;

removeSt
    : REMOVE removeItem (COMMA removeItem)*
    ;

removeItem
    : symbol nodeLabels
    | propertyExpression
    ;

queryCallSt
    : CALL invocationName parenExpressionChain (YIELD yieldItems)?
    ;

parenExpressionChain
    : LPAREN expressionChain? RPAREN
    ;

yieldItems
    : yieldItem (COMMA yieldItem)* where?
    ;

yieldItem
    : (symbol AS)? symbol
    ;

mergeSt
    : MERGE patternPart mergeAction*
    ;

mergeAction
    : ON (MATCH | CREATE) setSt
    ;

setSt
    : SET setItem (COMMA setItem)*
    ;

setItem
    : propertyExpression ASSIGN expression
    | symbol (ASSIGN | ADD_ASSIGN) expression
    | symbol nodeLabels
    ;

nodeLabels
    : (COLON name)+
    | COLON labelExpression // PATCH(aas-hybrid-mcp #22)
    | PERCENT_LABEL         // PATCH(aas-hybrid-mcp #22)
    ;

// PATCH(aas-hybrid-mcp #22): GQL label expressions :A|B, :A&B, :!A, :(A|B)
labelExpression
    : labelTerm ((STICK | AMP) COLON? labelTerm)*
    ;

labelTerm
    : BANG* (name | LPAREN labelExpression RPAREN | MOD)
    ;

createSt
    : CREATE pattern
    ;

patternWhere
    : pattern where?
    ;

where
    : WHERE expression
    ;

pattern
    : patternPart (COMMA patternPart)*
    ;

expression
    : xorExpression (OR xorExpression)*
    ;

xorExpression
    : andExpression (XOR andExpression)*
    ;

andExpression
    : notExpression (AND notExpression)*
    ;

notExpression
    : NOT* comparisonExpression
    ;

comparisonExpression
    : stringListNullExpression (comparisonSigns stringListNullExpression)*
    ;

comparisonSigns
    : ASSIGN
    | LE
    | GE
    | GT
    | LT
    | NOT_EQUAL
    | BANG_EQUAL // PATCH(aas-hybrid-mcp #22)
    ;

stringListNullExpression
    : addSubExpression (stringExpression | inExpression | nullExpression)?
    ;

inExpression
    : IN addSubExpression
    ;

addSubExpression
    : multDivExpression ((PLUS | SUB) multDivExpression)*
    ;

multDivExpression
    : powerExpression ((MULT | DIV | MOD) powerExpression)*
    ;

powerExpression
    : unaryAddSubExpression (CARET unaryAddSubExpression)*
    ;

unaryAddSubExpression
    : (PLUS | SUB)? atomicExpression
    ;

atomicExpression
    : propertyOrLabelExpression (listExpression)*
    ;

listExpression
    : LBRACK (expression? RANGE expression? | expression) RBRACK
    ;

stringExpression
    : stringExpPrefix addSubExpression
    ;

stringExpPrefix
    : STARTS WITH
    | ENDS WITH
    | CONTAINS
    | REGEX_MATCH // PATCH(aas-hybrid-mcp #22): =~ is a string predicate like CONTAINS
    ;

nullExpression
    : IS NOT? NULL_W
    ;

propertyOrLabelExpression
    : propertyExpression nodeLabels?
    ;

propertyExpression
    : atom (DOT name)*
    ;

patternPart
    : (symbol ASSIGN)? patternElem
    | (symbol ASSIGN)? shortestPathPattern // PATCH(aas-hybrid-mcp #22)
    ;

// PATCH(aas-hybrid-mcp #22): p = shortestPath((a)-[*]->(b)) in MATCH
shortestPathPattern
    : {self._input.LT(1).text.lower() in ("shortestpath", "allshortestpaths")}? ID LPAREN patternElem RPAREN
    ;

patternElem
    : nodePattern (patternElemChain | qppElemChain)*
    | LPAREN patternElem RPAREN qppQuantifier?
    ;

patternElemChain
    : relationshipPattern nodePattern
    ;

qppElemChain
    : LPAREN patternElem RPAREN qppQuantifier nodePattern
    ;

qppQuantifier
    : LBRACE qppInt COMMA qppInt RBRACE
    | LBRACE qppInt RBRACE
    | LBRACE qppInt COMMA RBRACE
    | LBRACE COMMA qppInt RBRACE
    | LBRACE COMMA RBRACE
    | PLUS
    | MULT
    ;

qppInt
    : DIGIT
    | ID
    ;

properties
    : mapLit
    | parameter
    ;

nodePattern
    : LPAREN symbol? nodeLabels? properties? (WHERE expression)? RPAREN // PATCH(aas-hybrid-mcp #22): inline WHERE
    ;

atom
    : listComprehension
    | literal
    | parameter
    | reduceExpression // PATCH(aas-hybrid-mcp #22)
    | caseExpression
    | countAll
    | patternComprehension
    | filterWith
    | relationshipsChainPattern
    | parenthesizedExpression
    | functionInvocation
    | mapProjection // PATCH(aas-hybrid-mcp #22)
    | symbol
    | subqueryExist
    | subqueryCount   // PATCH(aas-hybrid-mcp #22)
    | subqueryCollect // PATCH(aas-hybrid-mcp #22)
    | existsFunction  // PATCH(aas-hybrid-mcp #22)
    ;

// PATCH(aas-hybrid-mcp #22): reduce(acc = init, x IN list | expr)
reduceExpression
    : {self._input.LT(1).text.lower() == "reduce"}? ID LPAREN symbol ASSIGN expression COMMA filterExpression STICK expression RPAREN
    ;

// PATCH(aas-hybrid-mcp #22): n {.a, b: expr, .*}
mapProjection
    : symbol LBRACE (mapProjectionItem (COMMA mapProjectionItem)*)? RBRACE
    ;

mapProjectionItem
    : DOT (name | MULT)
    | name COLON expression
    | symbol
    ;

// PATCH(aas-hybrid-mcp #22): COUNT { ... }
subqueryCount
    : COUNT LBRACE subqueryBody RBRACE
    ;

// PATCH(aas-hybrid-mcp #22): COLLECT { ... } (COLLECT is not a keyword token)
subqueryCollect
    : {self._input.LT(1).text.lower() == "collect"}? ID LBRACE subqueryBody RBRACE
    ;

// PATCH(aas-hybrid-mcp #22): legacy exists(<pattern or property>)
existsFunction
    : EXISTS LPAREN expression RPAREN
    ;

lhs
    : symbol ASSIGN
    ;

relationshipPattern
    : LT SUB relationDetail? SUB GT?
    | SUB relationDetail? SUB GT?
    ;

relationDetail
    : LBRACK symbol? relationshipTypes? rangeLit? properties? RBRACK
    ;

relationshipTypes
    : COLON name (STICK COLON? name)*
    ;

unionSt
    : UNION ALL? singleQuery
    ;

subqueryExist
    : EXISTS LBRACE subqueryBody RBRACE // PATCH(aas-hybrid-mcp #22): also MATCH ... WHERE without RETURN
    ;

invocationName
    : symbol (DOT symbol)*
    ;

functionInvocation
    : invocationName LPAREN DISTINCT? expressionChain? RPAREN
    ;

parenthesizedExpression
    : LPAREN expression RPAREN
    ;

filterWith
    : (ALL | ANY | NONE | SINGLE) LPAREN filterExpression RPAREN
    ;

patternComprehension
    : LBRACK lhs? relationshipsChainPattern where? STICK expression RBRACK
    ;

relationshipsChainPattern
    : nodePattern patternElemChain+
    ;

listComprehension
    : LBRACK filterExpression (STICK expression)? RBRACK
    ;

filterExpression
    : symbol IN expression where?
    ;

countAll
    : COUNT LPAREN MULT RPAREN
    ;

expressionChain
    : expression (COMMA expression)*
    ;

caseExpression
    : CASE expression? (WHEN expression THEN expression)+ (ELSE expression)? END
    ;

parameter
    : DOLLAR (name | numLit) // PATCH(aas-hybrid-mcp #22): name, so $limit / $skip parse
    ;

// literals
literal
    : boolLit
    | numLit
    | NULL_W
    | stringLit
    | charLit
    | listLit
    | mapLit
    ;

rangeLit
    : MULT numLit? (RANGE numLit?)?
    ;

boolLit
    : TRUE
    | FALSE
    ;

numLit
    : DIGIT
    ;

stringLit
    : STRING_LITERAL
    ;

charLit
    : CHAR_LITERAL
    ;

listLit
    : LBRACK expressionChain? RBRACK
    ;

mapLit
    : LBRACE (mapPair (COMMA mapPair)*)? RBRACE
    ;

mapPair
    : name COLON expression
    ;

// primitive ids
name
    : symbol
    | reservedWord
    ;

symbol
    : ESC_LITERAL
    | ID
    | COUNT
    | FILTER
    | EXTRACT
    | ANY
    | NONE
    | SINGLE
    | END
    // PATCH(aas-hybrid-mcp #22): Neo4j accepts these keywords as variable / alias names
    | AS
    | ASC
    | ASCENDING
    | DESC
    | DESCENDING
    | BY
    | ON
    | DO
    | FOR
    | OF
    | ADD
    | DROP
    | IS
    | ALL
    | YIELD
    | CONSTRAINT
    | REQUIRE
    | UNIQUE
    | MANDATORY
    | SCALAR
    | DETACH
    ;

reservedWord
    : ALL
    | ASC
    | ASCENDING
    | BY
    | CREATE
    | DELETE
    | DESC
    | DESCENDING
    | DETACH
    | EXISTS
    | LIMIT
    | MATCH
    | MERGE
    | ON
    | OPTIONAL
    | ORDER
    | REMOVE
    | RETURN
    | SET
    | SKIP_W
    | WHERE
    | WITH
    | UNION
    | UNWIND
    | AND
    | AS
    | CONTAINS
    | DISTINCT
    | ENDS
    | IN
    | IS
    | NOT
    | OR
    | STARTS
    | XOR
    | FALSE
    | TRUE
    | NULL_W
    | CONSTRAINT
    | DO
    | FOR
    | REQUIRE
    | UNIQUE
    | CASE
    | WHEN
    | THEN
    | ELSE
    | MANDATORY
    | SCALAR
    | OF
    | ADD
    | DROP
    ;