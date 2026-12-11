"""Operational judgements the deployment workflow asks for by name.

The workflow keeps the shell it needs to move artifacts around; the decisions
about whether a run collected anything, and whether what it collected may be
published, live here so they can be tested against doctored inputs instead of
waiting for a bad day on a real runner.
"""
