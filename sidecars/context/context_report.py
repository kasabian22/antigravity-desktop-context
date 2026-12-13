#!/usr/bin/env python3
"""Context window usage report for Antigravity 2.0 conversations.

A port of the agy CLI `/context` command (cli/model.ContextModel in agy 1.4.4).
The CLI reads the live trajectory from memory; this script reads the same
protobufs from the conversation database (`steps` and `gen_metadata` tables).
"""

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import unquote, urlparse

# --- protobuf ----------------------------------------------------------------


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint")


class Msg:
    """Lazily decoded protobuf message: field number -> list of raw values."""

    def __init__(self, buf: bytes | None):
        self.fields: dict[int, list] = {}
        pos, n = 0, len(buf or b"")
        while pos < n:
            try:
                tag, pos = read_varint(buf, pos)
                fn, wt = tag >> 3, tag & 7
                if wt == 0:
                    val, pos = read_varint(buf, pos)
                elif wt == 2:
                    ln, pos = read_varint(buf, pos)
                    val = buf[pos : pos + ln]
                    pos += ln
                elif wt == 1:
                    val, pos = buf[pos : pos + 8], pos + 8
                elif wt == 5:
                    val, pos = buf[pos : pos + 4], pos + 4
                else:
                    break
            except ValueError:
                break
            self.fields.setdefault(fn, []).append(val)

    def has(self, fn: int) -> bool:
        return fn in self.fields

    def int(self, fn: int, signed32: bool = False) -> int:
        v = self.fields.get(fn, [0])[-1]
        v = v if isinstance(v, int) else 0
        if signed32 and v >= 1 << 63:
            v -= 1 << 64
        return v

    def bytes(self, fn: int) -> bytes:
        v = self.fields.get(fn, [b""])[-1]
        return v if isinstance(v, bytes) else b""

    def str(self, fn: int) -> str:
        return self.bytes(fn).decode("utf-8", errors="replace")

    def msg(self, fn: int) -> "Msg | None":
        return Msg(self.bytes(fn)) if self.has(fn) else None

    def msgs(self, fn: int) -> list["Msg"]:
        return [Msg(v) for v in self.fields.get(fn, []) if isinstance(v, bytes)]


# CortexStep oneof payload field numbers.
STEP_VIEW_FILE = 14
STEP_USER_INPUT = 19
STEP_PLANNER_RESPONSE = 20
STEP_CHECKPOINT = 30
STEP_CODE_ACTION = 10

STATUS_DONE = 3

# TokenType values of TopLevelTokenGroup.type.
TOKEN_SYSTEM_PROMPT, TOKEN_TOOLS, TOKEN_RULES, TOKEN_MCP_TOOLS, TOKEN_SKILLS = 1, 2, 3, 4, 5
TOKEN_SUBAGENTS, TOKEN_CHAT_MESSAGES, TOKEN_WORKFLOWS, TOKEN_PLUGINS, TOKEN_FLOWS = 6, 7, 8, 9, 10

# CortexStepType names (exa.cortex_pb), used to parse "N: TYPE" chat item names.
STEP_TYPES = {
    "UNSPECIFIED": 0, "DUMMY": 1, "FINISH": 2, "PLAN_INPUT": 3, "MQUERY": 4, "CODE_ACTION": 5,
    "GIT_COMMIT": 6, "GREP_SEARCH": 7, "VIEW_FILE": 8, "LIST_DIRECTORY": 9, "COMPILE": 10,
    "VIEW_CODE_ITEM": 13, "USER_INPUT": 14, "PLANNER_RESPONSE": 15, "ERROR_MESSAGE": 17,
    "RUN_COMMAND": 21, "CHECKPOINT": 23, "PROPOSE_CODE": 24, "FIND": 25, "SUGGESTED_RESPONSES": 27,
    "COMMAND_STATUS": 28, "MEMORY": 29, "READ_URL_CONTENT": 31, "VIEW_CONTENT_CHUNK": 32,
    "SEARCH_WEB": 33, "RETRIEVE_MEMORY": 34, "MCP_TOOL": 38, "MANAGER_FEEDBACK": 39,
    "TOOL_CALL_PROPOSAL": 40, "TOOL_CALL_CHOICE": 41, "TRAJECTORY_CHOICE": 42, "CLIPBOARD": 45,
    "VIEW_FILE_OUTLINE": 47, "POST_PR_REVIEW": 49, "LIST_RESOURCES": 51, "READ_RESOURCE": 52,
    "LINT_DIFF": 53, "FIND_ALL_REFERENCES": 54, "BRAIN_UPDATE": 55, "OPEN_BROWSER_URL": 56,
    "RUN_EXTENSION_CODE": 57, "PROPOSAL_FEEDBACK": 59, "TRAJECTORY_SEARCH": 60,
    "EXECUTE_BROWSER_JAVASCRIPT": 61, "LIST_BROWSER_PAGES": 62, "CAPTURE_BROWSER_SCREENSHOT": 63,
    "CLICK_BROWSER_PIXEL": 64, "READ_TERMINAL": 65, "CAPTURE_BROWSER_CONSOLE_LOGS": 66,
    "READ_BROWSER_PAGE": 67, "BROWSER_GET_DOM": 68, "CODE_SEARCH": 73, "BROWSER_INPUT": 74,
    "BROWSER_MOVE_MOUSE": 75, "BROWSER_SELECT_OPTION": 76, "BROWSER_SCROLL_UP": 77,
    "BROWSER_SCROLL_DOWN": 78, "BROWSER_CLICK_ELEMENT": 79, "BROWSER_PRESS_KEY": 80,
    "TASK_BOUNDARY": 81, "NOTIFY_USER": 82, "CODE_ACKNOWLEDGEMENT": 83, "INTERNAL_SEARCH": 84,
    "BROWSER_SUBAGENT": 85, "FILE_CHANGE": 86, "MOVE": 87, "BROWSER_SCROLL": 88,
    "KNOWLEDGE_GENERATION": 89, "EPHEMERAL_MESSAGE": 90, "GENERATE_IMAGE": 91,
    "DELETE_DIRECTORY": 92, "COMPILE_APPLET": 93, "INSTALL_APPLET_DEPENDENCIES": 94,
    "INSTALL_APPLET_PACKAGE": 95, "BROWSER_RESIZE_WINDOW": 96, "BROWSER_DRAG_PIXEL_TO_PIXEL": 97,
    "CONVERSATION_HISTORY": 98, "KNOWLEDGE_ARTIFACTS": 99, "SEND_COMMAND_INPUT": 100,
    "SYSTEM_MESSAGE": 101, "WAIT": 102, "AGENCY_TOOL_CALL": 103, "CIDER_AGENT_DUMMY": 104,
    "BUILD_CLEANER": 105, "BLAZE_BUILD_TARGETS": 106, "BLAZE_TEST_TARGETS": 107,
    "SET_UP_FIREBASE": 108, "MOMA": 109, "RESTART_DEV_SERVER": 110, "DEPLOY_FIREBASE": 111,
    "SHELL_EXEC": 112, "BROWSER_MOUSE_WHEEL": 113, "LINT_APPLET": 114, "KI_INSERTION": 116,
    "RETRIEVE_CONTENT": 117, "CRITIQUE": 118, "FINDINGS": 119, "BROWSER_MOUSE_UP": 120,
    "BROWSER_MOUSE_DOWN": 121, "WORKSPACE_API": 122, "BROWSER_LIST_NETWORK_REQUESTS": 123,
    "BROWSER_GET_NETWORK_REQUEST": 124, "BROWSER_REFRESH_PAGE": 125, "EDIT_NOTEBOOK": 126,
    "INVOKE_SUBAGENT": 127, "WRITE_BLOB": 128, "READ_NOTEBOOK": 129, "PROPOSE_AI_COMMENTS": 130,
    "START_CODE_REVIEW": 131, "GENERIC": 132, "SET_UP_CLOUD_SQL": 133, "EXECUTE_NOTEBOOK": 134,
    "CLOUD_SQL_UPDATE_SCHEMA": 135, "RPC_ACTION": 136, "CLOUD_SQL_EXECUTE_SQL": 137,
    "ASK_QUESTION": 138, "DIRECTORY_RULES": 139, "TOOL_SEARCH": 140,
}

CAT_USER, CAT_AGENT, CAT_TOOL, CAT_CHECKPOINT, CAT_SYSTEM = 0, 1, 2, 3, 4

# --- formatting --------------------------------------------------------------


def fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        v = n / 1_000_000.0
        return f"{v:.0f}M" if v.is_integer() else f"{v:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000.0:.1f}k"
    return str(n)


def fmt_ctx_limit(n: int) -> str:
    return fmt_tok(n)


def go_div4(n: int) -> int:
    """Go's int division by 4 (truncates toward zero)."""
    return int(n / 4)


def shorten_path(uri: str) -> str:
    p = uri
    if p.startswith("file:"):
        parsed = urlparse(p)
        p = unquote(parsed.path)
        if len(p) > 2 and p[0] == "/" and p[2] == ":":
            p = p[1:]
    p = p.replace("\\", "/")
    home = str(Path.home()).replace("\\", "/").rstrip("/")
    is_win_path = os.name == "nt" or bool(re.match(r"^[A-Za-z]:(?:/|$)", p))
    p_cmp = p.lower() if is_win_path else p
    home_cmp = home.lower() if is_win_path else home
    if p_cmp == home_cmp:
        return "~"
    if p_cmp.startswith(home_cmp + "/"):
        return "~" + p[len(home) :]
    return p


# --- stats (model.ContextModel.collectStats) ---------------------------------


def step_category(step_type: int) -> int:
    if step_type == 14:
        return CAT_USER
    if step_type == 15:
        return CAT_AGENT
    if step_type == 23:
        return CAT_CHECKPOINT
    if step_type in (0, 2, 101):
        return CAT_SYSTEM
    return CAT_TOOL


STEP_GENERIC = 140
GENERIC_TYPE = 132
ORIGINAL_STEP_TYPE_URL = "/gemini_coder.Step"


def packed_original_step(generic: Msg) -> bytes | None:
    """The typed step a GENERIC step wraps (rehydration.originalStepAny)."""
    result = generic.msg(2)
    if result is None:
        return None
    payload = result.msg(6)
    if payload is not None and payload.str(1).endswith(ORIGINAL_STEP_TYPE_URL):
        return payload.bytes(2)
    for entry in result.msgs(5):
        if entry.str(1) == "__original_cortex_step":
            value = entry.msg(2)
            if value is not None and value.str(1).endswith(ORIGINAL_STEP_TYPE_URL):
                return value.bytes(2)
    return None


def is_skill_file(path: str) -> bool:
    return path.replace("\\", "/").endswith("/SKILL.md")


class Step:
    def __init__(self, idx: int, payload: bytes, step_type: int, status: int, metadata: bytes | None):
        self.idx = idx
        self.pos = idx
        self.pb = Msg(payload)
        self.type = self.pb.int(1) if self.pb.has(1) else step_type
        self.status = self.pb.int(4) if self.pb.has(4) else status
        self.md = self.pb.msg(5) or Msg(metadata)
        self.view_file_override: Msg | None = None
        if self.type == GENERIC_TYPE:
            self.rehydrate()

    def rehydrate(self):
        """Turn a GENERIC tool step back into its typed step, like the CLI's rehydration.RehydrateStep."""
        generic = self.pb.msg(STEP_GENERIC)
        if generic is None:
            return
        original = packed_original_step(generic)
        if original is not None:
            self.pb = Msg(original)
            self.type = self.pb.int(1)
            self.md = self.pb.msg(5) or Msg(b"")
            return
        tc = self.md.msg(4)
        if tc is None or tc.str(2) not in ("view_file", "read_file"):
            return
        try:
            args = json.loads(tc.str(3) or "{}")
        except json.JSONDecodeError:
            return
        path = next((args[k] for k in ("AbsolutePath", "Path", "FilePath") if isinstance(args.get(k), str) and args[k]), "")
        if path:
            self.type = 8  # VIEW_FILE
            self.view_file_override = Msg(
                b"\x0a" + _varint(len(path.encode())) + path.encode() + (b"\x88\x01\x01" if is_skill_file(path) else b"")
            )

    def payload(self, fn: int) -> Msg | None:
        if fn == STEP_VIEW_FILE and self.view_file_override is not None:
            return self.view_file_override
        return self.pb.msg(fn)

    def artifact_path(self) -> str | None:
        ca = self.payload(STEP_CODE_ACTION)
        if ca is not None and ca.int(21):
            result = ca.msg(2)
            edit = result.msg(1) if result is not None else None
            if edit is not None:
                uri = edit.str(8)
                if uri:
                    return uri
        tc = self.md.msg(4)
        if tc is not None and tc.str(2) in ("write_file", "edit_file"):
            raw_args = tc.str(3)
            if raw_args and "ArtifactMetadata" in raw_args:
                with suppress(json.JSONDecodeError):
                    args = json.loads(raw_args)
                    if isinstance(args, dict) and isinstance(args.get("ArtifactMetadata"), dict) and args["ArtifactMetadata"]:
                        for key in ("Path", "AbsolutePath", "TargetFile"):
                            val = args.get(key)
                            if isinstance(val, str) and val:
                                return val
        return None

    def tool_summary(self) -> tuple[str, str]:
        tc = self.md.msg(4)
        if tc is None:
            return "", ""
        name = tc.str(2)
        raw_args = tc.str(3)
        if not name or not raw_args:
            return name, ""
        with suppress(json.JSONDecodeError):
            args = json.loads(raw_args)
            if not isinstance(args, dict):
                return name, ""
            if name in ("read_file", "view_file", "write_file", "edit_file", "view_file_outline", "view_code_item"):
                for key in ("Path", "AbsolutePath", "FilePath", "TargetFile"):
                    val = args.get(key)
                    if isinstance(val, str) and val:
                        return name, Path(val.replace("\\", "/")).name or val
            if name == "run_command":
                summary = args.get("toolSummary")
                if isinstance(summary, str) and summary:
                    return name, summary
        return name, ""


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def estimate_step_tokens(step: Step) -> int:
    ui = step.payload(STEP_USER_INPUT)
    pr = step.payload(STEP_PLANNER_RESPONSE)
    if ui is not None:
        n = len(ui.bytes(2))  # user_response
    elif pr is not None:
        n = len(pr.bytes(1))  # response
    else:
        tc = step.md.msg(4)  # tool_call
        n = len(tc.bytes(3)) if tc else 0  # arguments_json
        out = step.md.int(23, signed32=True)  # tool_call_output_tokens
        if out > 0:
            return out
    if n == 0:
        return 0
    return max(1, go_div4(n))


def step_tokens(step: Step) -> int:
    usage = step.md.msg(9)  # model_usage
    if usage is not None:
        return usage.int(3)  # output_tokens
    return estimate_step_tokens(step)


def compaction_tokens(step: Step) -> int:
    for ri in reversed(step.md.msgs(28)):  # retry_infos
        usage = ri.msg(2)
        if usage is None:
            continue
        resp = usage.int(10)
        if resp:
            return resp
        out, thinking = usage.int(3), usage.int(9)
        return out - thinking if thinking < out else 0
    return 0


def checkpoint_summary_tokens(step: Step) -> int:
    t = compaction_tokens(step)
    if t:
        return t
    ck = step.payload(STEP_CHECKPOINT) or Msg(b"")
    return go_div4(len(ck.bytes(4)) + len(ck.bytes(5)) + len(ck.bytes(6)))


def checkpoint_newer_than_generation(steps: list[Step], chat_start: Msg | None) -> tuple[int, Step | None]:
    i = len(steps) - 1
    while i >= 0:
        s = steps[i]
        if s.payload(STEP_CHECKPOINT) is not None and s.status == STATUS_DONE:
            break
        i -= 1
    if i < 0:
        return -1, None
    for s in steps[i + 1 :]:
        if s.payload(STEP_PLANNER_RESPONSE) is not None and s.status == STATUS_DONE:
            return -1, None
    gen_ck = chat_start.int(2, signed32=True) if chat_start is not None else -1
    ck_idx = steps[i].payload(STEP_CHECKPOINT).int(1)
    if gen_ck >= ck_idx:
        return -1, None
    return i, steps[i]


def chat_tokens_by_category(items: list[Msg]) -> tuple[bool, list[int]]:
    out = [0, 0, 0, 0]  # user, agent, tool, system
    if not items:
        return False, out
    for it in items:
        left, sep, right = it.str(1).partition(": ")
        if not sep or not re.fullmatch(r"[+-]?[0-9]+", left) or right not in STEP_TYPES:
            return False, [0, 0, 0, 0]
        cat = step_category(STEP_TYPES[right])
        tok = it.int(3, signed32=True)
        if cat == CAT_USER:
            out[0] += tok
        elif cat in (CAT_AGENT, CAT_CHECKPOINT):
            out[1] += tok
        elif cat == CAT_TOOL:
            out[2] += tok
        else:
            out[3] += tok
    return True, out


def detect_system_files(home: str, workspace: str | None, app_dir: str) -> list[tuple[str, int]]:
    if not home:
        return []
    gemini = Path(home) / ".gemini"
    disp = "~/" + gemini.name
    found = []
    f = gemini / "GEMINI.md"
    if f.exists() and not f.is_dir():
        found.append(disp + "/GEMINI.md")
    for sub in ("skills", "rules", "agents", "global_workflows"):
        if (gemini / sub).is_dir():
            found.append(f"{disp}/{sub}/")
    if app_dir:
        for sub in ("rules", "skills", "agents", "global_workflows"):
            if (gemini / app_dir / sub).is_dir():
                found.append(f"{disp}/{app_dir}/{sub}/")
    for sub in ("rules", "skills", "plugins"):
        if (gemini / "config" / sub).is_dir():
            found.append(f"{disp}/config/{sub}/")
    if workspace:
        ws = Path(workspace)
        for doc in ("AGENTS.md", "GEMINI.md"):
            doc_path = ws / doc
            if doc_path.exists() and not doc_path.is_dir():
                found.append(doc)
        for root in (".agents", "_agents"):
            for sub in ("rules", "skills", "agents", "workflows"):
                if (ws / root / sub).is_dir():
                    found.append(f"{root}/{sub}/")
            hooks = ws / root / "hooks.json"
            if hooks.exists() and not hooks.is_dir():
                found.append(f"{root}/hooks.json")
    return [(p, 0) for p in found]


CAT_TO_KEY = {
    CAT_USER: "user",
    CAT_AGENT: "agent",
    CAT_CHECKPOINT: "agent",
    CAT_TOOL: "tool",
    CAT_SYSTEM: "system_messages",
}

GROUP_TO_KEY = {
    TOKEN_RULES: "rules",
    TOKEN_MCP_TOOLS: "mcp_tools",
    TOKEN_SKILLS: "skills",
    TOKEN_SUBAGENTS: "subagents",
    TOKEN_WORKFLOWS: "legacy_workflows",
    TOKEN_PLUGINS: "plugins",
    TOKEN_FLOWS: "workflows",
}


def _record_file(order: list[str], items: dict[str, dict], short: str, tok: int, in_context: bool) -> None:
    if short not in items:
        items[short] = {"path": short, "tokens": tok, "compacted": not in_context}
        order.append(short)
    elif items[short]["compacted"] and in_context:
        items[short] = {"path": short, "tokens": tok, "compacted": False}


def _format_file_items(order: list[str], items: dict[str, dict]) -> list[dict]:
    out = []
    for key in order:
        item = items[key]
        entry: dict = {"path": item["path"], "tokens": item["tokens"]}
        if item["compacted"]:
            entry["compacted"] = True
        out.append(entry)
    return out


def collect_stats(
    steps: list[Step],
    gen: Msg | None,
    limit: int,
    steps_by_idx: dict[int, Step] | None = None,
) -> dict:
    st: dict = {k: 0 for k in (
        "user", "agent", "tool", "checkpoint", "system_messages", "system_prompt", "system_tools",
        "system_overhead", "rules", "skills", "subagents", "legacy_workflows", "workflows",
        "plugins", "mcp_tools",
    )}
    st["has_breakdown"] = False
    st["active_checkpoint"] = -1
    checkpoints: list[dict] = []
    k_order, k_items = [], {}
    a_order, a_items = [], {}
    s_order, s_items = [], {}
    steps_map = steps_by_idx if steps_by_idx is not None else {s.idx: s for s in steps}

    chat = gen.msg(1) if gen is not None else None
    chat_start = chat.msg(9) if chat is not None else None
    newer_pos, newer_step = checkpoint_newer_than_generation(steps, chat_start)
    has_newer = newer_step is not None
    st["compacted"] = has_newer

    cwm = chat_start.msg(10) if chat_start is not None else None
    breakdown = cwm.msg(3) if cwm is not None else None
    chat_tok, chat_items = 0, []
    chat_ok, chat_cats = False, [0, 0, 0, 0]
    chat_item_tokens: dict[int, int] = {}
    chat_item_rows: list[tuple[int, str, int]] = []
    if breakdown is not None:
        for g in breakdown.msgs(1):
            if g.int(2) == TOKEN_CHAT_MESSAGES:
                chat_tok, chat_items = g.int(4, signed32=True), g.msgs(5)
                break
        if chat_tok and not has_newer:
            chat_ok, chat_cats = chat_tokens_by_category(chat_items)
            if chat_ok:
                for it in chat_items:
                    left, _, right = it.str(1).partition(": ")
                    sidx = int(left)
                    itok = it.int(3, signed32=True)
                    chat_item_tokens[sidx] = itok
                    chat_item_rows.append((sidx, right, itok))
    min_in_ctx = min(chat_item_tokens) if chat_item_tokens else None

    for pos, step in enumerate(steps):
        cat = step_category(step.type)
        tok = step_tokens(step)
        counted = 0 if has_newer and newer_pos > pos else tok
        if cat == CAT_USER:
            st["user"] += counted
        elif cat == CAT_AGENT:
            st["agent"] += counted
        elif cat == CAT_TOOL:
            st["tool"] += counted
        elif cat == CAT_CHECKPOINT:
            st["checkpoint"] += tok
            ck = step.payload(STEP_CHECKPOINT)
            if ck is not None:
                checkpoints.append({
                    "index": ck.int(1),
                    "start": ck.int(11),
                    "end": ck.int(12),
                    "intent": ck.str(4),
                })
        else:
            st["system_messages"] += counted

        if has_newer:
            in_context = pos >= newer_pos
            file_tok = tok
        elif chat_item_tokens:
            if step.idx in chat_item_tokens:
                in_context = True
                file_tok = chat_item_tokens[step.idx]
            elif min_in_ctx is not None and step.idx < min_in_ctx:
                in_context = False
                file_tok = tok
            else:
                in_context = True
                file_tok = tok
        else:
            in_context = True
            file_tok = tok

        ca = step.payload(STEP_CODE_ACTION)
        result = ca.msg(2) if ca is not None else None
        edit = result.msg(1) if result is not None else None
        if edit is not None and ca is not None and ca.int(24):  # is_knowledge_file
            uri = edit.str(8)
            if uri:
                _record_file(k_order, k_items, shorten_path(uri), file_tok, in_context)

        art_uri = step.artifact_path()
        if art_uri:
            _record_file(a_order, a_items, shorten_path(art_uri), file_tok, in_context)

        vf = step.payload(STEP_VIEW_FILE)
        if vf is not None and vf.int(17):  # is_skill_file
            uri = vf.str(1)
            if uri:
                _record_file(s_order, s_items, shorten_path(uri), file_tok, in_context)

    raw_details: dict[str, dict[str, int]] = {}

    def _add_detail(cat_key: str, name: str, ctok: int) -> None:
        if ctok > 0 and name:
            bucket = raw_details.setdefault(cat_key, {})
            bucket[name] = bucket.get(name, 0) + ctok

    if breakdown is not None:
        st["has_breakdown"] = True
        seen_prompt = seen_tools = False
        for g in breakdown.msgs(1):
            gtype, gtok = g.int(2), g.int(4, signed32=True)
            if gtype == TOKEN_SYSTEM_PROMPT:
                extracted = 0
                for child in g.msgs(5):
                    name, ctok = child.str(1), child.int(3, signed32=True)
                    if name == "flows":
                        st["workflows"] += ctok
                        _add_detail("workflows", name, ctok)
                    elif name == "skills":
                        st["skills"] += ctok
                        _add_detail("skills", name, ctok)
                    elif name == "subagents":
                        st["subagents"] += ctok
                        _add_detail("subagents", name, ctok)
                    else:
                        _add_detail("system_prompt", name, ctok)
                        continue
                    extracted += ctok
                st["system_prompt"] = gtok - extracted
                seen_prompt = True
            elif gtype == TOKEN_TOOLS:
                st["system_tools"] = gtok
                for child in g.msgs(5):
                    _add_detail("system_tools", child.str(1), child.int(3, signed32=True))
                seen_tools = True
            elif gtype in GROUP_TO_KEY:
                key = GROUP_TO_KEY[gtype]
                st[key] += gtok
                for child in g.msgs(5):
                    _add_detail(key, child.str(1), child.int(3, signed32=True))

        if not seen_prompt and not seen_tools and chat_tok:
            usage = chat.msg(4)
            api_input = usage.int(2) + usage.int(5) if usage is not None else 0
            if chat_tok < api_input:
                st["system_overhead"] = api_input - chat_tok

        if chat_tok and not has_newer:
            if chat_ok:
                st["user"], st["agent"], st["tool"], st["system_messages"] = chat_cats
            else:
                keys = ("user", "agent", "tool", "system_messages")
                est = sum(st[k] for k in keys)
                if est == 0:
                    st["agent"] = chat_tok
                else:
                    f = chat_tok / est
                    for k in keys:
                        st[k] = int(st[k] * f)
                    diff = chat_tok - sum(st[k] for k in keys)
                    if diff:
                        largest = max(keys, key=lambda k: st[k])
                        st[largest] += diff

    if chat_start is not None:
        st["active_checkpoint"] = chat_start.int(2, signed32=True)
    if has_newer:
        st["agent"] += checkpoint_summary_tokens(newer_step)
        st["active_checkpoint"] = newer_step.payload(STEP_CHECKPOINT).int(1)

    st["total"] = sum(st[k] for k in (
        "user", "agent", "tool", "system_messages", "system_prompt", "system_tools", "system_overhead",
        "rules", "skills", "subagents", "legacy_workflows", "workflows", "plugins", "mcp_tools",
    ))
    st["limit"] = limit
    st["checkpoints"] = checkpoints
    st["knowledge_items"] = _format_file_items(k_order, k_items)
    st["artifact_items"] = _format_file_items(a_order, a_items)
    st["skill_items"] = _format_file_items(s_order, s_items)
    st["knowledge_files"] = [(it["path"], it["tokens"]) for it in st["knowledge_items"]]
    st["artifact_files"] = [(it["path"], it["tokens"]) for it in st["artifact_items"]]
    st["skill_files"] = [(it["path"], it["tokens"]) for it in st["skill_items"]]
    st["category_details"] = {
        k: [{"name": nm, "tokens": tk} for nm, tk in sorted(v.items(), key=lambda kv: kv[1], reverse=True)]
        for k, v in raw_details.items()
        if v
    }
    heavy = []
    for sidx, stype_name, itok in sorted(chat_item_rows, key=lambda x: x[2], reverse=True)[:5]:
        if itok <= 0:
            continue
        step_obj = steps_map.get(sidx)
        tool_name, label = step_obj.tool_summary() if step_obj is not None else ("", "")
        heavy.append({
            "idx": sidx,
            "step_type": stype_name,
            "category": CAT_TO_KEY[step_category(STEP_TYPES[stype_name])],
            "tool": tool_name,
            "label": label,
            "tokens": itok,
            "pct": round(pct(itok, limit), 1),
        })
    st["heavy_steps"] = heavy
    return st


# --- rendering ---------------------------------------------------------------

CATEGORIES = [
    ("◉", "User messages", "user", True),
    ("◉", "Agent responses", "agent", True),
    ("◉", "Tool calls", "tool", True),
    ("⛁", "System prompt", "system_prompt", False),
    ("⛁", "System tools", "system_tools", False),
    ("⛁", "System overhead", "system_overhead", False),
    ("⛁", "Rules", "rules", False),
    ("⛁", "Skills", "skills", False),
    ("⛁", "Subagents", "subagents", False),
    ("⛁", "Legacy workflows", "legacy_workflows", False),
    ("⛁", "Workflows", "workflows", False),
    ("⛁", "Plugins", "plugins", False),
    ("⛁", "MCP tools", "mcp_tools", False),
    ("◉", "System messages", "system_messages", False),
]

GRID_COLORS = ["\x1b[90m", "\x1b[36m", "\x1b[35m", "\x1b[33m", "\x1b[34m", "\x1b[31m", "\x1b[2m"]


def pct(n: int, limit: int) -> float:
    return n / limit * 100.0 if limit else 0.0


def stats_heading(st: dict) -> str:
    if st["compacted"]:
        return "Estimated after compaction · updates next turn"
    if st["has_breakdown"]:
        return "Token usage by category"
    return "Estimated usage (awaiting generation)"


def render_stats(st: dict, model: str) -> str:
    used, limit = st["total"], st["limit"]
    out = []
    if limit:
        out.append(f"{model} · {fmt_tok(used)}/{fmt_ctx_limit(limit)} tokens\n ({min(100.0, pct(used, limit)):.1f}%)\n")
    else:
        out.append(f"{model} · {fmt_tok(used)}/Unknown tokens\n")
    out.append(stats_heading(st) + "\n")
    for icon, name, key, always in CATEGORIES:
        tok = st[key]
        if always or tok:
            out.append(f"{icon} {name}: {fmt_tok(tok)} tokens ({pct(tok, limit):.1f}%)\n")
    free = limit - used if used < limit else 0
    out.append(f"□ Free space: {fmt_tok(free)} ({pct(free, limit):.1f}%)\n")
    if st["checkpoint"]:
        out.append(f"⊠ Checkpoint buffer: {fmt_tok(st['checkpoint'])} tokens (not counted in usage)\n")
    return "".join(out)


def grid_segments(st: dict) -> list[int]:
    """Token totals of the grid's six colored segments, in drawing order."""
    return [
        st["system_prompt"] + st["system_tools"] + st["system_overhead"],
        st["user"],
        st["agent"],
        st["tool"],
        sum(st[k] for k in ("rules", "skills", "subagents", "legacy_workflows", "workflows", "plugins", "mcp_tools")),
        st["system_messages"],
    ]


def render_grid(st: dict, width: int, rows: int, color: bool) -> list[str]:
    cols = max(10, width // 2)
    total_cells = max(1, rows) * cols
    limit = st["limit"]
    counts = [0 if not tok or not limit else max(1, int(tok / limit * total_cells)) for tok in grid_segments(st)]
    used = sum(counts)
    if used > total_cells:
        f = total_cells / used
        counts = [int(c * f) for c in counts]
    counts.append(total_cells - sum(counts))

    cells = []
    for i, n in enumerate(counts):
        glyph = "□" if i == 6 else "◉"
        cells.extend([f"{GRID_COLORS[i]}{glyph}\x1b[0m" if color else glyph] * n)
    return [" ".join(cells[r * cols : (r + 1) * cols]) for r in range(len(cells) // cols)]


def checkpoint_view(st: dict) -> dict | None:
    cks = st["checkpoints"]
    if not cks:
        return None
    active, historical = None, 0
    for ck in cks:
        if st["active_checkpoint"] >= 0 and ck["index"] == st["active_checkpoint"]:
            active = ck
        else:
            historical += 1
    if active is None:
        active, historical = cks[-1], len(cks) - 1
    text = active["intent"]
    if len(text.encode()) > 70:
        text = text.encode()[:67].decode("utf-8", errors="ignore") + "..."
    if not text:
        text = f"steps {active['start']}–{active['end']}"
    return {"count": len(cks), "active_number": active["index"] + 1, "active_text": text, "historical": historical}


def render_checkpoints(st: dict) -> str:
    view = checkpoint_view(st)
    if view is None:
        return ""
    out = [
        f"Checkpoints ({view['count']}) · /rewind\n",
        f"└ Checkpoint {view['active_number']} (active, in context): {view['active_text']}\n",
    ]
    if view["historical"]:
        out.append(f"  {view['historical']} historical checkpoint(s) (summarized, not in context)\n")
    return "".join(out)


def render_file_section(title: str, subtitle: str, items: list[tuple[str, int]]) -> str:
    if not items:
        return ""
    out = [f"\n{title} · {subtitle}\n"]
    for path, tok in items:
        out.append(f" └ {path}: {fmt_tok(tok)} tokens\n" if tok > 0 else f" └ {path}\n")
    return "".join(out)


def render(st: dict, model: str, system_files: list[tuple[str, int]], term_width: int, color: bool) -> str:
    stats = render_stats(st, model)
    grid_width = max(20, (2 * term_width) // 5)
    if term_width >= 70 and term_width - grid_width - 6 >= 40:
        grid = render_grid(st, grid_width, max(3, stats.count("\n")), color)
        stat_lines = stats.rstrip("\n").split("\n")
        pad = max(10, grid_width // 2) * 2 - 1
        lines = []
        for i in range(max(len(grid), len(stat_lines))):
            g = grid[i] if i < len(grid) else " " * pad
            s = stat_lines[i] if i < len(stat_lines) else ""
            lines.append(f"{g}   {s}".rstrip())
        body = "\n".join(lines) + "\n"
    else:
        grid = render_grid(st, term_width if term_width >= 20 else 40, 3, color)
        body = stats + "\n" + "\n".join(grid) + "\n"

    parts = ["└ Context Usage\n", "\n", body]
    ck = render_checkpoints(st)
    if ck:
        parts += ["\n", ck]
    parts.append(render_file_section("Knowledge files", "/rules", st["knowledge_files"]))
    parts.append(render_file_section("Artifact files", "/artifact", st["artifact_files"]))
    parts.append(render_file_section("Skill files", "/skill", st["skill_files"]))
    parts.append(render_file_section("System files", "auto-loaded", system_files))
    parts.append("\nRelated: /artifact · /skill · /rewind")
    return "".join(parts)


# --- main --------------------------------------------------------------------


def _db_ro_uri(db_path: Path) -> str:
    return db_path.resolve().as_uri() + "?mode=ro"


def load_db(db_path: Path) -> tuple[list[Step], Msg | None, list[Msg], dict[int, Step]]:
    conn = sqlite3.connect(_db_ro_uri(db_path), uri=True, timeout=5.0)
    try:
        gen_rows = conn.execute("SELECT data FROM gen_metadata ORDER BY idx").fetchall()
        gen_msgs = [Msg(r[0]) for r in gen_rows if r[0]]
        gen = gen_msgs[-1] if gen_msgs else None

        chat = gen.msg(1) if gen is not None else None
        chat_start = chat.msg(9) if chat is not None else None
        cwm = chat_start.msg(10) if chat_start is not None else None
        breakdown = cwm.msg(3) if cwm is not None else None

        chat_tok = 0
        chat_items: list[Msg] = []
        if breakdown is not None:
            for g in breakdown.msgs(1):
                if g.int(2) == TOKEN_CHAT_MESSAGES:
                    chat_tok, chat_items = g.int(4, signed32=True), g.msgs(5)
                    break

        chat_ok = False
        if chat_tok:
            chat_ok, _ = chat_tokens_by_category(chat_items)

        use_fast = False
        extra_indices: set[int] = set()
        if breakdown is not None and chat_tok and chat_ok:
            ck_row = conn.execute(
                "SELECT idx, step_payload FROM steps WHERE step_type = 23 AND status = 3 ORDER BY idx DESC LIMIT 1"
            ).fetchone()
            has_newer_sql = False
            if ck_row is not None:
                ck_db_idx, ck_pb_bytes = ck_row[0], ck_row[1]
                pr_row = conn.execute(
                    "SELECT idx FROM steps WHERE step_type = 15 AND status = 3 AND idx > ? LIMIT 1",
                    (ck_db_idx,),
                ).fetchone()
                if pr_row is not None:
                    extra_indices.add(pr_row[0])
                else:
                    ck_payload = Msg(ck_pb_bytes).msg(STEP_CHECKPOINT) if ck_pb_bytes else None
                    if ck_payload is not None:
                        gen_ck = chat_start.int(2, signed32=True) if chat_start is not None else -1
                        if gen_ck < ck_payload.int(1):
                            has_newer_sql = True

            if not has_newer_sql:
                use_fast = True
                parsed_items = []
                for it in chat_items:
                    left, _, _ = it.str(1).partition(": ")
                    parsed_items.append((int(left), it.int(3, signed32=True)))
                for sidx, _ in sorted(parsed_items, key=lambda x: x[1], reverse=True)[:5]:
                    extra_indices.add(sidx)

        if use_fast:
            if extra_indices:
                placeholders = ",".join("?" for _ in extra_indices)
                rows = conn.execute(
                    f"SELECT idx, step_type, status, metadata, step_payload FROM steps "
                    f"WHERE step_type IN (5, 8, 23, 132) OR idx IN ({placeholders}) ORDER BY idx",
                    sorted(extra_indices),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT idx, step_type, status, metadata, step_payload FROM steps "
                    "WHERE step_type IN (5, 8, 23, 132) ORDER BY idx"
                ).fetchall()
        else:
            rows = conn.execute("SELECT idx, step_type, status, metadata, step_payload FROM steps ORDER BY idx").fetchall()

        steps = [Step(r[0], r[4] or b"", r[1], r[2], r[3]) for r in rows]
        steps_by_idx = {s.idx: s for s in steps}
    finally:
        conn.close()
    return steps, gen, gen_msgs, steps_by_idx


def load(db_path: Path) -> tuple[list[Step], Msg | None]:
    steps, gen, _, _ = load_db(db_path)
    return steps, gen


# Native context windows from the model catalog, which the CLI fetches from the server
# (ModelInfo.max_tokens) and never writes to disk. Matched by model ID prefix; the first
# match wins. Add a row when a new model family ships.
NATIVE_CONTEXT_WINDOWS = [
    ("claude-opus-4-6", 250_000),
    ("claude-sonnet-4-6", 250_000),
    ("claude-", 1_000_000),
    ("gpt-oss-", 131_072),
    ("gemini-", 1_048_576),
]

EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
WORD_LABELS = {"gpt": "GPT", "oss": "OSS"}


def model_id(gen: Msg | None) -> str:
    planner = gen.msg(3) if gen is not None else None
    return planner.str(28) if planner is not None else ""  # planner_config.model_name


def model_label(slug: str) -> str:
    """Catalog-style label from a model ID: gemini-3.8-flash-medium -> Gemini 3.8 Flash (Medium)."""
    parts = slug.split("-")
    effort = parts.pop().capitalize() if len(parts) > 1 and parts[-1] in EFFORT_LEVELS else ""
    words: list[str] = []
    for p in parts:
        if p.isdigit() and words and words[-1][-1:].isdigit():
            words[-1] += "." + p  # claude-opus-5-5 -> 5.5
        elif p in WORD_LABELS:
            words.append(WORD_LABELS[p])
        elif p[:1].isdigit():
            words.append(p.upper())  # 120b -> 120B
        else:
            words.append(p.capitalize())
    label = " ".join(words).replace("GPT OSS", "GPT-OSS")
    return f"{label} ({effort})" if effort else label


def model_name(gen: Msg | None) -> str:
    chat = gen.msg(1) if gen is not None else None
    if chat is not None and chat.str(21):  # model_display_name
        return chat.str(21)
    if model_id(gen):
        return model_label(model_id(gen))
    if chat is not None and chat.str(19):  # response_model
        return chat.str(19)
    return "Unknown Model"


def context_limit(gen: Msg | None) -> int:
    """The model's native window, like the CLI; else the request budget (max_context_tokens)."""
    slug = model_id(gen)
    for prefix, tokens in NATIVE_CONTEXT_WINDOWS:
        if slug.startswith(prefix):
            return tokens
    return request_budget(gen)


def request_budget(gen: Msg | None) -> int:
    chat = gen.msg(1) if gen is not None else None
    start = chat.msg(9) if chat is not None else None
    cwm = start.msg(10) if start is not None else None
    return cwm.int(4, signed32=True) if cwm is not None else 0


def extract_api_usage(gen: Msg | None, breakdown_total: int) -> dict:
    chat = gen.msg(1) if gen is not None else None
    usage = chat.msg(4) if chat is not None else None
    if usage is None:
        return {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "response_tokens": 0,
            "total_input_tokens": 0,
            "cache_hit_pct": 0.0,
            "breakdown_delta": 0,
        }
    in_t = usage.int(2)
    out_t = usage.int(3)
    cr_t = usage.int(5)
    think_t = usage.int(9)
    resp_t = usage.int(10)
    tot_in = in_t + cr_t
    hit_pct = round(cr_t / tot_in * 100.0, 1) if tot_in > 0 else 0.0
    delta = tot_in - breakdown_total if tot_in > 0 else 0
    return {
        "input_tokens": in_t,
        "cache_read_tokens": cr_t,
        "output_tokens": out_t,
        "thinking_tokens": think_t,
        "response_tokens": resp_t,
        "total_input_tokens": tot_in,
        "cache_hit_pct": hit_pct,
        "breakdown_delta": delta,
    }


def extract_history_and_totals(gen_msgs: list[Msg], budget: int, current_tokens: int) -> tuple[dict, list[dict], dict]:
    sum_in = sum_cr = sum_out = sum_think = 0
    all_history: list[dict] = []
    prev_cwm = 0

    for i, gm in enumerate(gen_msgs):
        ch = gm.msg(1)
        u = ch.msg(4) if ch is not None else None
        cs = ch.msg(9) if ch is not None else None
        cwm = cs.msg(10) if cs is not None else None
        cwm_total = cwm.int(1, signed32=True) if cwm is not None else 0
        if cwm_total <= 0 and cwm is not None:
            bd = cwm.msg(3)
            if bd is not None:
                cwm_total = sum(g.int(4, signed32=True) for g in bd.msgs(1))
        in_t = u.int(2) if u is not None else 0
        out_t = u.int(3) if u is not None else 0
        cr_t = u.int(5) if u is not None else 0
        think_t = u.int(9) if u is not None else 0
        sum_in += in_t
        sum_cr += cr_t
        sum_out += out_t
        sum_think += think_t

        compacted_drop = prev_cwm > 0 and cwm_total > 0 and cwm_total < prev_cwm * 0.75
        all_history.append({
            "turn": i + 1,
            "tokens": cwm_total,
            "api_input": in_t + cr_t,
            "compacted": compacted_drop,
        })
        if cwm_total > 0:
            prev_cwm = cwm_total

    tot_in = sum_in + sum_cr
    session_totals = {
        "turns": len(gen_msgs),
        "input_tokens": sum_in,
        "cache_read_tokens": sum_cr,
        "output_tokens": sum_out,
        "thinking_tokens": sum_think,
        "avg_cache_hit_pct": round(sum_cr / tot_in * 100.0, 1) if tot_in > 0 else 0.0,
    }

    last_compact_idx = 0
    for idx, pt in enumerate(all_history):
        if pt["compacted"]:
            last_compact_idx = idx
    seg = [pt for pt in all_history[last_compact_idx:] if pt["tokens"] > 0]
    tokens_per_turn = 0
    if len(seg) >= 2:
        avg_delta = (seg[-1]["tokens"] - seg[0]["tokens"]) / (len(seg) - 1)
        if avg_delta > 0:
            tokens_per_turn = round(avg_delta)
    est_turns_to_budget = (
        int((budget - current_tokens) // tokens_per_turn)
        if (budget > 0 and tokens_per_turn > 0 and current_tokens < budget)
        else None
    )
    burn_rate = {
        "tokens_per_turn": tokens_per_turn,
        "est_turns_to_budget": est_turns_to_budget,
    }
    return session_totals, all_history[-40:], burn_rate


def build_report_data(
    db_path: Path,
    conv_id: str,
    workspace: str | None = None,
    limit_override: int = 0,
    app_dir: str = "antigravity",
    width: int = 100,
    model_catalog: str | None = None,
) -> dict:
    steps, gen, gen_msgs, steps_by_idx = load_db(db_path)
    catalog_entry = {}
    if model_catalog:
        with open(model_catalog, encoding="utf-8") as fh:
            catalog_entry = json.load(fh).get(model_id(gen)) or {}
    limit = limit_override if limit_override > 0 else int(catalog_entry.get("maxTokens") or 0) or context_limit(gen)
    st = collect_stats(steps, gen, limit, steps_by_idx=steps_by_idx)
    model = catalog_entry.get("displayName") or model_name(gen)
    system_files = detect_system_files(os.path.expanduser("~"), workspace, app_dir)
    budget = request_budget(gen)
    api_usage = extract_api_usage(gen, st["total"])
    session_totals, history, burn_rate = extract_history_and_totals(gen_msgs, budget, st["total"])

    return {
        "conversation_id": conv_id,
        "model": model,
        "heading": stats_heading(st),
        "grid_segments": grid_segments(st),
        "checkpoint_view": checkpoint_view(st),
        "text": render(st, model, system_files, width, False),
        "model_id": model_id(gen),
        "request_budget_tokens": budget,
        "budget_pct": round(min(100.0, pct(st["total"], budget)), 1) if budget > 0 else 0.0,
        "used_tokens": st["total"],
        "limit_tokens": limit,
        "used_pct": round(min(100.0, pct(st["total"], limit)), 1),
        "free_tokens": limit - st["total"] if st["total"] < limit else 0,
        "has_breakdown": st["has_breakdown"],
        "compacted": st["compacted"],
        "checkpoint_buffer": st["checkpoint"],
        "categories": [
            {"icon": icon, "name": name, "key": key, "tokens": st[key], "pct": round(pct(st[key], limit), 1)}
            for icon, name, key, always in CATEGORIES
            if always or st[key]
        ],
        "category_details": st["category_details"],
        "heavy_steps": st["heavy_steps"],
        "api_usage": api_usage,
        "session_totals": session_totals,
        "history": history,
        "burn_rate": burn_rate,
        "active_checkpoint": st["active_checkpoint"],
        "checkpoints": st["checkpoints"],
        "knowledge_files": st["knowledge_items"],
        "artifact_files": st["artifact_items"],
        "skill_files": st["skill_items"],
        "system_files": [{"path": p} for p, _ in system_files],
    }


def run_worker() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            db_path = Path(req["db"]).expanduser()
            if not db_path.is_file():
                resp: dict = {"error": "no-database", "message": f"Conversation database not found: {db_path}"}
            else:
                resp = build_report_data(
                    db_path=db_path,
                    conv_id=db_path.stem,
                    workspace=req.get("workspace") or None,
                    limit_override=int(req.get("limit") or 0),
                    app_dir=req.get("app_dir") or "antigravity",
                    width=int(req.get("width") or 100),
                    model_catalog=req.get("model_catalog") or None,
                )
        except Exception as exc:
            resp = {"error": "failed", "message": str(exc)}
        print(json.dumps(resp, ensure_ascii=False), flush=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Analyze Antigravity 2.0 conversation context usage.")
    parser.add_argument("--conversation-id", help="Conversation UUID (auto-detected if omitted)")
    parser.add_argument("--db", help="Path to a conversation .db file (e.g. one from ~/.gemini/antigravity-cli/conversations)")
    parser.add_argument("--workspace", help="Active workspace path", default=None)
    parser.add_argument("--limit", type=int, default=0, help="Context window token limit override")
    parser.add_argument("--app-dir", default="antigravity", help="App data folder under ~/.gemini (default: antigravity)")
    parser.add_argument("--width", type=int, default=100, help="Terminal width used for the grid layout")
    parser.add_argument("--color", action="store_true", help="Color the grid segments with ANSI escapes")
    parser.add_argument("--json", action="store_true", help="Output JSON data")
    parser.add_argument("--worker", action="store_true", help="Run persistent JSON-lines worker on stdin/stdout")
    parser.add_argument("--model-catalog", help='JSON file of {"<model id>": {"maxTokens": n, "displayName": "..."}} '
                        "from the app's live model catalog; overrides the built-in limits and labels")
    args = parser.parse_args()

    if args.worker:
        run_worker()
        return

    if args.db:
        db_path = Path(args.db).expanduser()
        conv_id = db_path.stem
    else:
        conv_dir = Path.home() / ".gemini" / "antigravity" / "conversations"
        conv_id = args.conversation_id
        if not conv_id:
            dbs = sorted(conv_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not dbs:
                raise SystemExit("No conversation databases found.")
            conv_id = dbs[0].stem
        db_path = conv_dir / f"{conv_id}.db"
    if not db_path.is_file():
        raise SystemExit(f"Conversation database not found: {db_path}")

    if args.json:
        data = build_report_data(
            db_path=db_path,
            conv_id=conv_id,
            workspace=args.workspace,
            limit_override=args.limit,
            app_dir=args.app_dir,
            width=args.width,
            model_catalog=args.model_catalog,
        )
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return

    steps, gen, _, steps_by_idx = load_db(db_path)
    catalog_entry = {}
    if args.model_catalog:
        with open(args.model_catalog, encoding="utf-8") as fh:
            catalog_entry = json.load(fh).get(model_id(gen)) or {}
    limit = args.limit if args.limit > 0 else int(catalog_entry.get("maxTokens") or 0) or context_limit(gen)
    st = collect_stats(steps, gen, limit, steps_by_idx=steps_by_idx)
    model = catalog_entry.get("displayName") or model_name(gen)
    system_files = detect_system_files(os.path.expanduser("~"), args.workspace, args.app_dir)
    print(render(st, model, system_files, args.width, args.color))


if __name__ == "__main__":
    main()
