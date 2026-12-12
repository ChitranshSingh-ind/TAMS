import io
import json
from PyQt6.QtWidgets import QApplication

from app.services.mcp_server import (
    TAMSMCPServer,
    TOOL_REGISTRY,
    get_mcp_client_config,
)
from app.ui.settings_dialog import SettingsDialog


def _call_tool(server: TAMSMCPServer, name: str, arguments: dict | None = None) -> tuple[bool, dict | str]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )
    assert resp is not None
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return True, text
    return False, json.loads(text)


def test_mcp_protocol_handshake_resources_and_prompts():
    server = TAMSMCPServer(ensure_db=False)

    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "pytest"}},
        }
    )
    assert init_resp["result"]["protocolVersion"] == "2025-03-26"
    assert init_resp["result"]["serverInfo"]["name"] == "tams-mcp"

    # Notification must not produce a response
    notif = server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif is None

    ping = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping["result"] == {}

    tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert "bulk_create_students" in tool_names
    assert len(tool_names) == len(TOOL_REGISTRY)

    res_list = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    uris = {r["uri"] for r in res_list["result"]["resources"]}
    assert "tams://schema/student-import" in uris
    assert "tams://overview" in uris

    guide = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "tams://schema/student-import"},
        }
    )
    assert "bulk_create_students" in guide["result"]["contents"][0]["text"]

    prompts = server.handle_message({"jsonrpc": "2.0", "id": 6, "method": "prompts/list"})
    assert any(p["name"] == "import_students_from_photo" for p in prompts["result"]["prompts"])

    prompt_get = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "prompts/get",
            "params": {"name": "import_students_from_photo", "arguments": {"batch_name": "Class 10"}},
        }
    )
    assert "Class 10" in prompt_get["result"]["messages"][0]["content"]["text"]


def test_mcp_stdio_loop_handles_valid_and_malformed_lines():
    server = TAMSMCPServer(ensure_db=False)
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        "{not valid json}\n"
        '{"jsonrpc":"2.0","id":2,"method":"unknown/method"}\n'
    )
    stdout = io.StringIO()
    server.run_stdio(stdin=stdin, stdout=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 3
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700
    assert lines[2]["error"]["code"] == -32601


def test_mcp_bulk_student_import_from_sheet_and_student_ops():
    server = TAMSMCPServer(ensure_db=False)

    # 1. Create initial batch
    is_err, batch_res = _call_tool(
        server,
        "create_batch",
        {"name": "MCP Batch 10A", "days": "Mon,Wed,Fri", "monthly_fee": 1500},
    )
    assert not is_err
    batch_id = batch_res["batch"]["id"]

    # 2. Dry run bulk import
    is_err, dry_res = _call_tool(
        server,
        "bulk_create_students",
        {
            "default_batch_id": batch_id,
            "dry_run": True,
            "students": [
                {"full_name": "Aarav Sharma", "parent_phone": "9876543210"},
                {"first_name": "Diya", "last_name": "Verma", "admission_number": "MCP-ADM-002"},
            ],
        },
    )
    assert not is_err
    assert dry_res["dry_run"] is True
    assert dry_res["summary"]["created"] == 2

    # 3. Actual bulk import with:
    #    - full_name splitting & auto admission number
    #    - explicit admission_number
    #    - missing batch auto-created via create_missing_batches=True
    #    - one invalid row (missing name) isolated cleanly
    is_err, bulk_res = _call_tool(
        server,
        "bulk_create_students",
        {
            "default_batch_id": batch_id,
            "create_missing_batches": True,
            "students": [
                {
                    "full_name": "Aarav Sharma",
                    "parent_name": "Rajesh Sharma",
                    "parent_phone": "9876543210",
                    "school_name": "DPS",
                },
                {
                    "first_name": "Diya",
                    "last_name": "Verma",
                    "admission_number": "MCP-ADM-002",
                    "batch_name": "MCP Batch 11B",
                    "monthly_fee": 2000,
                },
                {"parent_phone": "9999999999"},  # invalid: no name
            ],
        },
    )
    assert not is_err
    assert bulk_res["summary"] == {"total": 3, "created": 2, "skipped": 0, "errors": 1}
    created_ids = [item["student"]["id"] for item in bulk_res["created"]]

    # 4. Duplicate admission_number is skipped cleanly
    is_err, dup_res = _call_tool(
        server,
        "bulk_create_students",
        {
            "default_batch_id": batch_id,
            "students": [{"first_name": "Diya", "admission_number": "MCP-ADM-002"}],
        },
    )
    assert not is_err
    assert dup_res["summary"]["skipped"] == 1

    # 5. Search & update student
    is_err, search_res = _call_tool(server, "list_students", {"search": "Aarav"})
    assert not is_err
    assert search_res["total_matched"] >= 1

    is_err, upd_res = _call_tool(
        server,
        "update_student",
        {"student_id": created_ids[0], "school_name": "KV Central"},
    )
    assert not is_err
    assert upd_res["student"]["school_name"] == "KV Central"

    # 6. Bulk update status
    is_err, bulk_upd = _call_tool(
        server,
        "bulk_update_students",
        {"student_ids": created_ids, "new_status": "ACTIVE"},
    )
    assert not is_err
    assert bulk_upd["updated_count"] == 2


def test_mcp_fees_attendance_tests_lessons_expenses_and_overview():
    server = TAMSMCPServer(ensure_db=False)

    _, b = _call_tool(server, "create_batch", {"name": "MCP Ops Batch", "monthly_fee": 1200})
    batch_id = b["batch"]["id"]
    _, st = _call_tool(
        server,
        "create_student",
        {"first_name": "Kabir", "last_name": "Rao", "batch_id": batch_id, "parent_phone": "9111222333"},
    )
    student_id = st["student"]["id"]

    # Fees & bulk payment
    is_err, fee_res = _call_tool(
        server,
        "create_fee",
        {
            "student_id": student_id,
            "batch_id": batch_id,
            "academic_year": "2026-27",
            "fee_month": 12,
            "amount_due": 1200,
        },
    )
    assert not is_err
    fee_id = fee_res["fee"]["id"]

    is_err, pay_res = _call_tool(
        server,
        "bulk_record_fee_payments",
        {"payments": [{"fee_id": fee_id, "amount": 1200, "payment_method": "UPI"}]},
    )
    assert not is_err
    assert pay_res["summary"]["recorded"] == 1

    # Attendance
    is_err, att_res = _call_tool(
        server,
        "save_batch_attendance",
        {
            "batch_id": batch_id,
            "attendance_date": "2026-12-04",
            "records": [{"student_id": student_id, "status": "PRESENT"}],
        },
    )
    assert not is_err
    assert att_res["saved_count"] == 1

    # Tests & results
    is_err, test_res = _call_tool(
        server,
        "create_test",
        {"batch_id": batch_id, "name": "Unit Test 1", "test_date": "2026-12-05", "max_marks": 50},
    )
    assert not is_err
    test_id = test_res["test"]["id"]

    is_err, marks_res = _call_tool(
        server,
        "save_test_results",
        {"test_id": test_id, "entries": [{"student_id": student_id, "marks": 45}]},
    )
    assert not is_err
    assert marks_res["saved_count"] == 1

    # Lessons & homework
    is_err, lesson_res = _call_tool(
        server,
        "create_lesson",
        {"batch_id": batch_id, "title": "Algebra Basics", "planned_date": "2026-12-06"},
    )
    assert not is_err
    assert lesson_res["lesson"]["status"] == "PLANNED"

    is_err, hw_res = _call_tool(
        server,
        "create_homework",
        {"batch_id": batch_id, "title": "Exercise 1.1", "assigned_date": "2026-12-06"},
    )
    assert not is_err
    assert hw_res["homework"]["title"] == "Exercise 1.1"

    # Expenses
    is_err, exp_res = _call_tool(
        server,
        "create_expense",
        {
            "description": "Whiteboard Markers",
            "category": "Stationery",
            "amount": 250,
            "expense_date": "2026-12-04",
            "paid_immediately": True,
        },
    )
    assert not is_err
    assert exp_res["expense"]["status"] == "PAID"

    # Overview
    is_err, ov_res = _call_tool(server, "get_dashboard_overview")
    assert not is_err
    assert "overview" in ov_res
    assert "active_batches" in ov_res


def test_mcp_client_config_and_settings_tab(qapp):
    cfg = get_mcp_client_config("tams")
    assert "mcpServers" in cfg
    assert "tams" in cfg["mcpServers"]
    assert "command" in cfg["mcpServers"]["tams"]

    dlg = SettingsDialog(initial_tab=5)
    assert dlg.settings_menu.count() == 6
    assert "AI / MCP" in dlg.settings_menu.item(5).text()
    parsed = json.loads(dlg.mcp_config_edit.toPlainText())
    assert "mcpServers" in parsed
    dlg._on_copy_mcp_config()
    assert qapp.clipboard().text() == dlg.mcp_config_edit.toPlainText()
    dlg.close()
