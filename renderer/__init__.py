#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""NOCA renderer worker: the headless surface of the Markdown pipeline.

Producers (Web today) normalize what they want printed into a
content-addressed job directory under ``NOCA_SPOOL_DIR`` and push its hash onto
Valkey (``render:queue:pending``). This worker loads each job into headless
Chromium, runs the real ``shared/static/js/noca-markdown.js`` pipeline, prints
the page to A4, and publishes the PDF to the spool cache under the same hash.

The worker holds no database credentials and knows nothing about NOCA's
schema, and Chromium never reaches the network: every request is either an
allowlisted local asset or aborted (see ``renderer.browser``). There is no HTTP
surface; health is the heartbeat file and the Valkey presence record.
"""
