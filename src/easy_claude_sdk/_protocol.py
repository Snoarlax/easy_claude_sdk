"""Constants shared by the host-side client and the in-container runner."""
PAYLOAD_PATH = "/easy_claude/payload.json"
RESULT_PREFIX = "EASY_CLAUDE_RESULT "

# runner exit codes
EXIT_OK, EXIT_CLAUDE_ERROR, EXIT_STARTUP_FAILED, EXIT_RUNNER_ERROR = 0, 1, 2, 3
