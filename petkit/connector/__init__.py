"""PetKit's connector: the only code that talks to PetKit.

The hub calls ``execute`` in ``write.py`` (``PluginSpec.connector``) for each
command attempt; the worker proposes and reports feeders. It runs without
Django; ``bdh_sdk.lint`` checks that nothing here imports Django or the rest
of the app, and that the rest of the app reaches it only through
``connector/reads.py``.

This file imports nothing, anywhere: ``plugin.py`` imports
``connector.contract``, so the hub runs it too.
"""
