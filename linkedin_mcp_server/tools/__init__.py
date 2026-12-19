# src/linkedin_mcp_server/tools/__init__.py
"""
LinkedIn reading tools package.

This package contains the MCP tool implementations for LinkedIn data extraction.
Each tool module provides specific functionality for different LinkedIn entities
while sharing common error handling and driver management patterns.

Available Tools:
- Person tools: LinkedIn profile reading and analysis
- Company tools: Company profile and information extraction
- Job tools: Job posting details and search functionality
- Messaging tools: Inbox, conversations, search, and sending messages
- Feed tools: Home feed reading
- Post tools: Global post/content search

Architecture:
- FastMCP integration for MCP-compliant tool registration
- Each tool acquires its extractor through get_ready_extractor() at call time
- ToolError-based error handling through centralized raise_tool_error()
- Singleton driver pattern for session persistence
- Structured data return format for consistent MCP responses
"""

#: A tool's ``meta`` key naming the arguments that make a call write to
#: LinkedIn, for a tool that reads unless one of them is given. Its annotations
#: stay those of a tool that can write, since clients see one set per tool;
#: this is what tells a replay after a sign-in that a call which passed none of
#: them only read. Read by ``daemon.auth_repair.a_repeat_could_change_something``.
WRITES_WHEN_META_KEY = "linkedin.dev/writes-when"
