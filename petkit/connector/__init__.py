"""PetKit's connector: the only code that talks to PetKit.

The hub calls :func:`execute` for each command attempt (``write.py`` makes the
one vendor write); the worker proposes and reports feeders. It runs without
Django; ``bdh_sdk.lint`` checks that nothing here imports Django or the rest
of the app, and that the rest of the app reaches it only through
``connector/reads.py``.

Nothing is imported here at module level, so ``plugin.py`` can read
``connector.contract`` without loading the PetKit client.
"""

__all__ = ["execute"]


def execute(appliance, cmd):
    """The runtime's entry point for one command attempt (seam S4)."""
    from .write import execute as run

    return run(appliance, cmd)
