"""The Job-local tools that the agent of a lab check uses to explain the failed rows.

This module imports no AI module and no LangChain. Each function gets the LangChain `tool` decorator as an argument.
The agent can run a tool on a thread of its own. There, the tool closes its database connection when it ends.
"""

import functools
import threading
from collections import Counter

from django.db import connection

from containerlab_orchestrator.clab_client import ClabApiClient
from containerlab_orchestrator.constants import AI_TOOL_READ_TIMEOUT
from containerlab_orchestrator.lab_check import (
    CHECK_LAB_DELETED_MESSAGE,
    ERROR,
    FAIL,
    intent_text,
    show_command_output,
    show_command_refusal,
)
from containerlab_orchestrator.models import Lab

AGENT_TEXT_LIMIT = 8000
"""The most characters of stdout or stderr that run_show_command returns."""

EXPLANATION_LIMIT = 500
"""The most characters of one explanation."""

EXPLANATIONS_TYPE_MESSAGE = "Send a list of objects with row and text."
"""The answer for an item that is not an object with only the keys row and text."""

ROW_INDEX_MESSAGE = "Row {row} is not a failed or error row."
"""The answer for a row index that does not point to a fail or error row."""

TEXT_MESSAGE = f"The text of row {{row}} must be a string of 1 to {EXPLANATION_LIMIT} characters."
"""The answer for an explanation text that is not a string, is blank, or is too long."""

DUPLICATE_ROW_MESSAGE = "Row {row} has more than one explanation."
"""The answer for a row index that occurs in more than one item of a call."""

EXPLANATIONS_ACCEPTED_MESSAGE = "Accepted: explanations for {count} rows."
"""The answer when the tool keeps the explanations."""


class ExecLog:
    """The exec calls of the agent phase, as (node, command, return code), shared safely between threads."""

    def __init__(self):
        """Start with no entry."""
        self._lock = threading.Lock()
        self._entries = []

    def add(self, node, command, return_code):
        """Add one exec call. The return code is None when the host gave no result."""
        with self._lock:
            self._entries.append((node, command, return_code))

    @property
    def entries(self):
        """Return a copy of the entries, in call order."""
        with self._lock:
            return list(self._entries)


def _closes_connection(function):
    """Return the function, made to close the database connection when it runs off the thread that made it."""
    job_thread = threading.get_ident()

    @functools.wraps(function)
    def run(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        finally:
            if threading.get_ident() != job_thread:
                connection.close()

    return run


def lab_exec_tool(lab, user, log, tool):
    """Return the run_show_command tool of one run, bound to the lab and the user of the Job."""

    @tool
    @_closes_connection
    def run_show_command(node: str, command: str) -> str:
        """Run one allowed show command on one node of the lab, and return the output. Send the node name and the exact command. A refused command gives the allowed commands for the node."""
        current = Lab.objects.select_related("host", "status").filter(pk=lab.pk).first()
        if current is None:
            return CHECK_LAB_DELETED_MESSAGE.format(lab=lab.name)
        command = command.strip()
        lab_node, refusal = show_command_refusal(current, user, node, command)
        if refusal:
            return refusal
        client = ClabApiClient(current.host, read_timeout=AI_TOOL_READ_TIMEOUT)
        answer, return_code = show_command_output(client, current, lab_node, command, AGENT_TEXT_LIMIT)
        log.add(lab_node.node_name, command, return_code)
        return answer

    return run_show_command


def intent_tool(intent, tool):
    """Return the nautobot_intent tool of one run, which gives the intent of the lab."""

    @tool
    @_closes_connection
    def nautobot_intent() -> str:
        """Return the Nautobot intent of the lab as JSON: each checked node, its linked interfaces, and the peer of each."""
        return intent_text(intent)[0]

    return nautobot_intent


def _explanation_error(item, explainable_rows):
    """Return the error text for one submitted explanation, or an empty text for a valid one."""
    if not isinstance(item, dict) or set(item) != {"row", "text"}:
        return EXPLANATIONS_TYPE_MESSAGE
    row, text = item["row"], item["text"]
    if isinstance(row, bool) or not isinstance(row, int) or row not in explainable_rows:
        return ROW_INDEX_MESSAGE.format(row=row)
    if not isinstance(text, str) or not text.strip() or len(text) > EXPLANATION_LIMIT:
        return TEXT_MESSAGE.format(row=row)
    return ""


def explanations_tool(rows, accepted, tool):
    """Return the submit_explanations tool of one run.

    Args:
        rows: The check rows that the agent explains.
        accepted: The holder of the last accepted explanations, as a dict of row index to text.
        tool: The LangChain tool decorator.
    """
    explainable_rows = {index for index, row in enumerate(rows) if row["result"] in (FAIL, ERROR)}

    @tool
    @_closes_connection
    def submit_explanations(explanations: list[dict]) -> str:
        """Send one short explanation for each row with result fail or error, as a list of {"row": <row index>, "text": <1 to 500 characters>}, with one item for each row. A new call replaces the explanations of the last accepted call."""
        checked = [(item, _explanation_error(item, explainable_rows)) for item in explanations]
        errors = [error for _, error in checked if error]
        row_counts = Counter(item["row"] for item, error in checked if not error)
        errors += [DUPLICATE_ROW_MESSAGE.format(row=row) for row, count in row_counts.items() if count > 1]
        if errors:
            return "\n".join(errors)
        explained = {item["row"]: item["text"] for item in explanations}
        accepted.accept(explained)
        return EXPLANATIONS_ACCEPTED_MESSAGE.format(count=len(explained))

    return submit_explanations
