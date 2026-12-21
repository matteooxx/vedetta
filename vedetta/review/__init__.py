"""The optional AI review of workable postings (ADR-0018).

This file imports nothing, not even its own submodules, and that is deliberate.
Importing `run`, `facets`, `insights`, `digest` or `web.app` must leave
`vedetta.review` unloaded, and `/postings` and `/health` must answer with this package
broken or absent. A package `__init__` that pulled in `settings` - or, later,
`providers` and `httpx` - would make `import vedetta.review.settings` a chain nobody
could predict. Import the submodule you need, where you need it.
"""
