"""Toolsets for pydantic-ai agents."""

from pydantic_ai_backends.toolsets.console import (
    CONSOLE_SYSTEM_PROMPT,
    EDIT_FILE_DESCRIPTION,
    EXECUTE_DESCRIPTION,
    GLOB_DESCRIPTION,
    GREP_DESCRIPTION,
    HASHLINE_EDIT_DESCRIPTION,
    HASHLINE_READ_FILE_DESCRIPTION,
    LS_DESCRIPTION,
    READ_FILE_DESCRIPTION,
    WRITE_FILE_DESCRIPTION,
    ConsoleToolset,
    create_console_toolset,
    get_available_commands_prompt,
    get_console_system_prompt,
    render_command_declaration,
)
from pydantic_ai_backends.toolsets.descriptions import TOOL_TEXT, Profile, ToolText

__all__ = [
    "CONSOLE_SYSTEM_PROMPT",
    "TOOL_TEXT",
    "EDIT_FILE_DESCRIPTION",
    "EXECUTE_DESCRIPTION",
    "GLOB_DESCRIPTION",
    "GREP_DESCRIPTION",
    "HASHLINE_EDIT_DESCRIPTION",
    "HASHLINE_READ_FILE_DESCRIPTION",
    "LS_DESCRIPTION",
    "READ_FILE_DESCRIPTION",
    "WRITE_FILE_DESCRIPTION",
    "ConsoleToolset",
    "Profile",
    "ToolText",
    "create_console_toolset",
    "get_available_commands_prompt",
    "get_console_system_prompt",
    "render_command_declaration",
]
