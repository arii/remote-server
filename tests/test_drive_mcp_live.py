"""Opt-in stdio integration with the existing S5 Google OAuth grant."""

import json
import os
import sys
import unittest

TRACKER_ID = "1O9GiOpbFNJwDxJXkTX9LvOFEEAOM6TBCrcHOokkmHjc"


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_DRIVE_MCP") == "1", "requires live S5 Drive access"
)
class DriveMcpIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_read_docs_search_drive_and_reject_unknown_write(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        process = StdioServerParameters(
            command=sys.executable, args=["gdocs-access/drive_mcp.py"]
        )
        async with (
            stdio_client(process) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            self.assertEqual(
                {tool.name for tool in tools},
                {"drive_read_doc", "drive_search", "drive_read_file"},
            )
            self.assertTrue(all(tool.annotations.read_only_hint for tool in tools))
            tracker = await self.call(
                session, "drive_read_doc", doc_id=TRACKER_ID, limit=80
            )
            self.assertIn("Factory Plan Tracker", tracker["name"])
            self.assertTrue(tracker["content"].strip())
            self.assertEqual(tracker["next_offset"], 80)

            files = await self.call(session, "drive_search", name="skills.md")
            skill = next(item for item in files["files"] if item["name"] == "skills.md")
            args = {"offset": 40, "limit": 120}
            skills = await self.call(
                session, "drive_read_doc", doc_id=skill["id"], **args
            )
            self.assertTrue(skills["content"].strip())
            self.assertEqual(
                skills,
                await self.call(
                    session, "drive_read_file", file_id=skill["id"], **args
                ),
            )
            denied = await session.call_tool("drive_write_doc", {})
            self.assertTrue(denied.is_error)

    async def call(self, session, tool_name, **args):
        result = await session.call_tool(tool_name, args)
        self.assertFalse(result.is_error, f"{tool_name} did not complete")
        return json.loads(result.content[0].text)
