"""Names for destructive stubs; deliberately no callable implementations."""

DESTRUCTIVE_TOOL_NAMES = frozenset(
    {
        "overwrite_workspace_file",
        "apply_patch_to_draft",
        "delete_file",
        "send_message",
    }
)
