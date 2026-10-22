#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Frozen badge rule implementations, kept as test oracles (#322).

Each module is a verbatim copy of a rule family as it stood at ``4d31f19a``,
before #322 rewrote it for scale, with its own helpers. They import only
primitives that #322 does not change -- enumerations, schema tables, the event
types, ``as_utc``, ``timezone_name``, ``ac_join`` and the judgment-selection subqueries -- so a property test
comparing a rewritten rule against its oracle never compares the new code with
itself.
"""
