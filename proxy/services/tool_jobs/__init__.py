"""Tool jobs: a long tool call whose work outlasts its caller's wait.

``jobs`` holds a tool's own job: its open, the judge every job route runs,
its beat, its hand-on and the index of running jobs by session. The store is
``storage/mcp/tool_job_store.py``; the tool's half is the shared helper
``mcps/_shared/tool_job.py``."""
