#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""NOCA similarity: domain-neutral source-code similarity scores.

``similarity.engine`` receives sources identified by grouper, participant,
problem, language and submission, runs a pinned Dolos CLI locally, and returns
the highest score per participant pair and problem together with the two
submissions that produced it. It knows nothing about students, classes, teams
or contests, imports no application module, and touches neither PostgreSQL nor
Valkey. ``similarity.sources`` is the contract a data source implements to feed
the engine and publish its results.

``similarity.arena_source`` is the Arena implementation of that contract: it
finds closed problem sets in PostgreSQL, loads their submissions and publishes
results atomically. It is the only part of the package that depends on
``shared``, and the engine never imports it.

The worker loop and its configuration are separate deliveries. See
``docs/ARCHITECTURE_SIMILARITY.md``.
"""
