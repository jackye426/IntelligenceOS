"""Check the comment routes Claude discovers in the actual MCP registration."""
import asyncio

import main


def test_registered_comment_routes_distinguish_original_text_from_summaries():
    registered = {tool.name: tool for tool in asyncio.run(main.mcp.list_tools())}
    original = registered["get_peer_top_comments_tool"]
    summaries = registered["get_peer_comments_tool"]

    assert original.inputSchema["required"] == ["account", "video_id"]
    assert original.inputSchema["properties"]["limit"]["default"] == 15
    assert summaries.inputSchema["required"] == ["account", "video_ids"]
    assert "Original comment text" in original.description
    assert "get_peer_content_batch_tool does not include comments" in original.description
    assert "get_peer_comments_tool" in original.description
    assert "historical summaries only" in original.description
    assert "Historical summaries only" in summaries.description
    assert "get_peer_top_comments_tool(account, video_id," in summaries.description
    assert "Never substitute" in summaries.description


def test_server_instructions_require_the_registered_original_comment_route_when_requested():
    instructions = " ".join(main.mcp.instructions.split())
    registered = {tool.name: tool for tool in asyncio.run(main.mcp.list_tools())}
    assert "When analysis requests audience comments, call" in instructions
    assert "get_peer_top_comments_tool(account, video_id, limit=15)" in instructions
    assert "separately for each" in instructions
    assert "`get_peer_content_batch_tool` does not include comments" in instructions
    assert "Never substitute `get_peer_comments_tool`" in instructions
    assert "Comments remain optional for analyses that do not require audience evidence" in instructions
    for account in ("endobowelsurgeon", "drleewarren", "robotic.endosurgeon"):
        assert account in registered["get_peer_top_comments_tool"].description
        assert account in instructions
    for guidance in ("identifying details narrowly redacted", "health disclosures omitted",
                     "No usernames, replies or stored archive"):
        assert guidance in instructions
