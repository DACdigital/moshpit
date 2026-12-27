"""The limits of the run that writes a review of the crew.

It reads findings, check results and stuck reasons: text that agents wrote, partly from pages anybody can write.
So the role has one tool, its report. No files, shell, web, questions, proposals or other MCP server, whatever
the project's role or agent files say: the limits go by the role id, in code.
"""

ROLE = "appraiser"
REPORT_TOOL = "moshpit_review_write"
ONLY_TOOLS = (f"mcp__moshpit__{REPORT_TOOL}",)  # the name the CLI calls it by
TASK_MESSAGE = "the review writer has no task work; it is never started on a task."
