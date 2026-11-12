#!/usr/bin/env bash
# Regenerate the Python parser from the vendored grammar.
# Needs Java 11+. The ANTLR tool version must match antlr4-python3-runtime in pyproject.toml.
set -euo pipefail

ANTLR_VERSION=4.13.2
here="$(cd "$(dirname "$0")" && pwd)"
jar="${ANTLR_JAR:-$here/.antlr-$ANTLR_VERSION-complete.jar}"

if [[ ! -f "$jar" ]]; then
    curl -sSfL -o "$jar" \
        "https://repo1.maven.org/maven2/org/antlr/antlr4/$ANTLR_VERSION/antlr4-$ANTLR_VERSION-complete.jar"
fi

cd "$here"
rm -f generated/Cypher*.py
java -jar "$jar" -Dlanguage=Python3 -visitor -o generated CypherLexer.g4 CypherParser.g4
rm -f generated/*.interp generated/*.tokens
echo "generated parser in $here/generated"
