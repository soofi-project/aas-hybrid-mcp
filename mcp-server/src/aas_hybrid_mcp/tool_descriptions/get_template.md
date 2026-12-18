**Before calling: obtain the exact template name from `get_templates_index()` or `search_idta_templates()`** — names must match verbatim (spaces, mixed case). Example: `"Template Name"`, not `"TemplateName"`.

Return the element structure of a specific IDTA submodel template:
modelType, idShort, semanticId, and nesting of child elements. Every published
version is available: pass `version` (e.g. `"3.0.1"`, or `"3.0"` for the newest
3.0.x); without it the newest version.

Call this before writing a submodel that should conform to a published
template, or to learn which child idShorts to traverse in a graph query.
