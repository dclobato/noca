#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared refusal type for problem judgment-data actions.

Routes and the staged test-case planner report an operation that cannot be
applied as stated -- typically one naming a case another action deleted first --
with the same error type, so every caller can turn it into a flash rather than
a 500.

Every stored strategy is editable: ``standard``, ``interactive`` and
``checker`` each have their own test-case rules
(:mod:`shared.services.problem_package.testcase_output_policy`), and none is
refused here any more.
"""

from __future__ import annotations


class PendingOpsError(ValueError):
    """One submitted set of editor operations cannot be applied as stated."""
