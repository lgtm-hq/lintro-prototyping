"""Prototype self-hosted Lintro service (issue #4).

Polls GitHub for open pull requests on a configured list of repositories,
runs the existing ``lintro review`` once per new head SHA, and keeps a
durable record of every run in one SQLite file per repository.

This package is a throwaway-quality prototype. It is deliberately outside
``lintro`` so the CLI behaves exactly as before with no service present,
and it never ships in the ``lintro`` wheel.
"""

__all__: list[str] = []
