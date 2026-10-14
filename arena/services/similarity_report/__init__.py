#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena side of the similarity report: authorized reads of stored results.

The third layer of the similarity report. It authorizes the viewer, projects the
results the worker stored onto the class's current roster, calls the shared
reading, and resolves the evidence of a pair. It never runs the engine, never
writes, and never keeps a filter, a group or a copy of a source.
"""
