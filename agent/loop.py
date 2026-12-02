# agent/loop.py
"""Autonomous Enterprise AI Operator Runtime.

Implements the Goal -> Plan -> Execute -> Verify loop across
Playwright browser automation, document parsing, company SOP knowledge base,
REST APIs, and Human-in-the-Loop approval gates.
"""

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from agent.planner import decompose_goal
from agent.state import AgentState, AgentStatus
from agent.verifier import OutcomeVerifier
from hitl.approval_gate import HITLTool
from memory.company_kb import PolicyQueryTool
from tools.api_tools import APICallTool
from tools.base import BaseTool, ToolResult
from tools.browser_tools import (
    BrowserSession,
    ClickTool,
    NavigateTool,
    ReadPageTextTool,
    ScreenshotTool,
    TypeTool,
)
from tools.file_tools import ReadCSVTool, ReadPDFTool

OPERATOR_SYSTEM_PROMPT = """You are an autonomous enterprise AI operator.

Your job is to execute business goals end-to-end using computer tools on behalf of the company.

You have access to these tools:
- browser_navigate(url): Open a web page
- browser_click(selector): Click an element, button, or link
- browser_type(selector, text): Fill text into a form input
- browser_read_page(): Read all visible text from current page
- browser_screenshot(label): Capture visual screenshot evidence
- read_pdf(filepath): Extract text & data from PDF documents
- read_csv(filepath): Read CSV or Excel spreadsheets
- call_api(url, method, payload): Make REST API requests
- query_company_policy(question): Look up corporate SOPs & spending limits
- request_human_approval(reason, data, risk_level): Pause for manager approval

CRITICAL OPERATING RULES:
1. POLICY FIRST: Consult company SOPs (query_company_policy) before irreversible actions.
2. EVIDENCE CAPTURE: Always capture a browser_screenshot after completing major milestones.
3. HITL GUARDRAILS: Request human approval (request_human_approval) when invoice amounts exceed threshold ($2,000.00).
4. HUMAN DECISIONS ARE FINAL: If request_human_approval is rejected, STOP immediately. Never continue the transaction.
5. RESILIENCE: If a tool fails twice in a row, pause and try an alternative approach.
6. OUTCOME VERIFICATION: Always verify that the requested outcome was actually completed.

Loop: Think -> Choose Tool -> Execute -> Observe -> Verify
"""

PORTAL_BASE = os.getenv("PORTAL_BASE_URL", "http://127.0.0.1:8001")
PORTAL_API_KEY = os.getenv("PORTAL_API_KEY", "dev-portal-key")
APPROVAL_THRESHOLD = 2000.0
DEFAULT_EXPENSE_LIMIT = 500.0
KNOWN_VENDORS = ("Acme Corporation", "Beta Technologies Ltd", "CloudScale Systems")


def _portal_headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {PORTAL_API_KEY}"}


def _parse_amount(value: str) -> float:
    return float(value.replace(",", "").replace("$", "").strip())


def _parse_date(value: str) -> str:
    """Convert 'November 15, 2024' -> '2024-11-15'; leave anything else untouched."""
    from datetime import datetime

    try:
        return datetime.strptime(value.strip(), "%B %d, %Y").strftime("%Y-%m-%d")
    except Exception:
        return value.strip()


def parse_invoice_fields(text: str) -> Dict[str, Any]:
    """Extract vendor, amount, PO number and due date from invoice text."""
    vendor = ""
    match = re.search(r"From:\s*(.+)", text, re.IGNORECASE)
    if match:
        vendor = match.group(1).strip()
    if not vendor:
        lowered = text.lower()
        for known in KNOWN_VENDORS:
            if known.lower() in lowered:
                vendor = known
                break
    if not vendor:
        vendor = "Unknown Vendor"

    amount = 0.0
    for pattern in (
        r"TOTAL DUE[:\s]+\$?([\d,]+\.\d{2})",
        r"([\d,]+\.\d{2})\s*USD",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            amount = _parse_amount(match.group(1))
            break

    po_match = re.search(r"PO(?:\s*Reference)?\s*:\s*(PO-\d{4}-\d+)", text, re.IGNORECASE)
    due_match = re.search(r"Due Date:\s*([A-Za-z]+ \d{1,2}, \d{4})", text, re.IGNORECASE)

    return {
        "vendor": vendor,
        "amount": amount,
        "po_number": po_match.group(1) if po_match else "",
        "due_date": _parse_date(due_match.group(1)) if due_match else "",
    }


def _claim_amount(claim: Dict[str, Any]) -> float:
    try:
        return float(str(claim.get("amount", 0)).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


class EnterpriseAgentLoop:
    """Core runtime engine driving the autonomous operator."""

    def __init__(self, max_steps: int = 20):
        self.max_steps = max_steps
        self.tools: Dict[str, BaseTool] = {
            "browser_navigate": NavigateTool(),
            "browser_click": ClickTool(),
            "browser_type": TypeTool(),
            "browser_read_page": ReadPageTextTool(),
            "browser_screenshot": ScreenshotTool(),
            "read_pdf": ReadPDFTool(),
            "read_csv": ReadCSVTool(),
            "call_api": APICallTool(),
            "query_company_policy": PolicyQueryTool(),
            "request_human_approval": HITLTool(),
        }
        self.verifier = OutcomeVerifier()

    def execute_tool(self, tool_name: str, params: Dict[str, Any]) -> ToolResult:
        tool = self.tools.get(tool_name)
        if not tool:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                output="",
                error=f"Tool '{tool_name}' not found in registry.",
            )
        try:
            return tool.execute(**params)
        except Exception as e:
            return ToolResult(
                tool_name=tool_name,
                success=False,
                output="",
                error=f"Tool execution exception: {str(e)}",
            )

    def _get_llm_client(self):
        api_key = os.getenv("OPENAI_API_KEY") or os.getenv("HF_TOKEN") or os.getenv("API_KEY")
        base_url = os.getenv("OPENAI_BASE_URL") or os.getenv("API_BASE_URL")
        if not api_key or api_key in ("dummy", "test", ""):
            return None, None
        try:
            from openai import OpenAI
            return OpenAI(api_key=api_key, base_url=base_url), os.getenv("MODEL_NAME") or "gpt-4o"
        except Exception:
            return None, None

    def run(
        self,
        goal: str,
        company_context: str = "",
        auto_approve_hitl: bool = False,
    ) -> AgentState:
        """Run the Goal -> Plan -> Execute -> Verify loop.

        HITL is enforced by default: high-value actions pause for a human and
        are abandoned if the request is rejected or times out.
        """
        state = AgentState(goal=goal, company_context=company_context, max_steps=self.max_steps)
        state.status = AgentStatus.PLANNING

        try:
            # Phase 1: Planning & Goal Decomposition
            plan_data = decompose_goal(goal, company_context)
            state.plan = plan_data.get("steps", [])
            state.status = AgentStatus.EXECUTING

            state.messages.append({"role": "system", "content": OPERATOR_SYSTEM_PROMPT})
            state.messages.append({
                "role": "user",
                "content": f"Business Goal: {goal}\nPlan:\n{json.dumps(state.plan, indent=2)}",
            })

            client, model = self._get_llm_client()
            if client:
                state = self._run_llm_loop(client, model, state, auto_approve_hitl)
                self._populate_retrieved_data_from_log(state)
            else:
                state = self._run_deterministic_loop(state, auto_approve_hitl)

            # Phase 2: Verification
            if state.status != AgentStatus.FAILED:
                state.status = AgentStatus.VERIFYING
                self._verify_execution(state)
        finally:
            BrowserSession.get_instance().stop()

        return state

    # ------------------------------------------------------------------
    # Deterministic (offline) execution
    # ------------------------------------------------------------------

    def _run_deterministic_loop(self, state: AgentState, auto_approve: bool) -> AgentState:
        """Executes the enterprise task deterministically when no LLM is configured."""
        goal_lower = state.goal.lower()

        # Step 1: Policy lookup
        state.step_count += 1
        pol_res = self.execute_tool(
            "query_company_policy",
            {"question": "What is the approval threshold for vendor invoices and expense claims?"},
        )
        state.record_action(
            tool_name="query_company_policy",
            params={"question": "threshold"},
            output=pol_res.output,
            success=pol_res.success,
            thought="Checking approval thresholds and invoicing SOP before taking action.",
        )

        if any(keyword in goal_lower for keyword in ("expense", "claim", "csv")):
            return self._run_expense_flow(state, auto_approve)

        return self._run_invoice_flow(state, auto_approve, goal_lower)

    def _run_invoice_flow(self, state: AgentState, auto_approve: bool, goal_lower: str) -> AgentState:
        pdf_file = "mock_enterprise/data/invoice_beta_ltd.pdf" if "beta" in goal_lower else "mock_enterprise/data/invoice_acme_corp.pdf"

        state.step_count += 1
        pdf_res = self.execute_tool("read_pdf", {"filepath": pdf_file})
        state.record_action(
            tool_name="read_pdf",
            params={"filepath": pdf_file},
            output=pdf_res.output,
            success=pdf_res.success,
            error=pdf_res.error,
            thought=f"Extracting invoice details from {pdf_file}.",
        )
        if not pdf_res.success:
            state.status = AgentStatus.FAILED
            state.final_summary = f"Execution halted: could not read invoice ({pdf_res.error})."
            return state

        fields = parse_invoice_fields(pdf_res.output)
        vendor, amount = fields["vendor"], fields["amount"]
        if amount <= 0:
            state.status = AgentStatus.FAILED
            state.final_summary = "Execution halted: could not determine the invoice total from the document."
            return state

        state.retrieved_data = {
            "vendor": vendor,
            "amount": amount,
            "po_number": fields["po_number"],
            "due_date": fields["due_date"],
        }

        if amount >= APPROVAL_THRESHOLD:
            state.step_count += 1
            state.status = AgentStatus.AWAITING_HUMAN
            if auto_approve:
                hitl_res = ToolResult(
                    tool_name="request_human_approval",
                    success=True,
                    output=(
                        f"Human Approved (DEMO MODE): invoice of ${amount:,.2f} "
                        "auto-approved for this demo run."
                    ),
                )
            else:
                hitl_res = self.execute_tool(
                    "request_human_approval",
                    {
                        "reason": f"Invoice total ${amount:,.2f} exceeds the ${APPROVAL_THRESHOLD:,.2f} auto-approval threshold.",
                        "data": state.retrieved_data,
                        "risk_level": "medium",
                    },
                )
            state.record_action(
                tool_name="request_human_approval",
                params=state.retrieved_data,
                output=hitl_res.output,
                success=hitl_res.success,
                error=hitl_res.error,
                thought=f"Amount ${amount:,.2f} exceeds the ${APPROVAL_THRESHOLD:,.2f} threshold. Requesting manager approval.",
            )
            if not hitl_res.success:
                state.status = AgentStatus.FAILED
                state.final_summary = (
                    f"Execution halted: human rejected the ${amount:,.2f} invoice "
                    f"({hitl_res.error or hitl_res.output}). No data was submitted."
                )
                return state
            state.status = AgentStatus.EXECUTING

        if not self._portal_login(state):
            state.status = AgentStatus.FAILED
            state.final_summary = "Execution halted: could not authenticate to the ERP portal."
            return state

        state.step_count += 1
        submit_res = self._submit_invoice_form(
            vendor=vendor,
            amount=amount,
            due_date=fields["due_date"],
            po_number=fields["po_number"],
        )
        state.record_action(
            tool_name="browser_click",
            params={"selector": "#submit-btn", "vendor": vendor, "amount": amount},
            output=submit_res.output,
            success=submit_res.success,
            error=submit_res.error,
            thought="Submitting the parsed invoice to the ERP portal.",
        )

        state.step_count += 1
        shot_res = self.execute_tool("browser_screenshot", {"label": "invoice_submitted_proof"})
        state.record_action(
            tool_name="browser_screenshot",
            params={"label": "invoice_submitted_proof"},
            output=shot_res.output,
            success=shot_res.success,
            evidence=shot_res.evidence,
            thought="Invoice submitted to portal. Capturing screenshot evidence.",
        )
        return state

    def _run_expense_flow(self, state: AgentState, auto_approve: bool) -> AgentState:
        csv_path = "mock_enterprise/data/employee_expense_report.csv"
        state.step_count += 1
        csv_res = self.execute_tool("read_csv", {"filepath": csv_path})
        state.record_action(
            tool_name="read_csv",
            params={"filepath": csv_path},
            output=f"{len(csv_res.output) if isinstance(csv_res.output, list) else 0} rows parsed.",
            success=csv_res.success,
            error=csv_res.error,
            thought=f"Reading employee expense claims from {csv_path}.",
        )
        if not csv_res.success or not isinstance(csv_res.output, list):
            state.status = AgentStatus.FAILED
            state.final_summary = f"Execution halted: could not read expense report ({csv_res.error})."
            return state

        limit = self._expense_limit(state.goal, state.company_context)

        flagged = [claim for claim in csv_res.output if _claim_amount(claim) > limit]
        state.retrieved_data = {
            "expense_limit": limit,
            "total_claims": len(csv_res.output),
            "expense_claims": flagged,
        }

        high_value = [c for c in flagged if _claim_amount(c) >= APPROVAL_THRESHOLD]
        if high_value:
            state.step_count += 1
            state.status = AgentStatus.AWAITING_HUMAN
            if auto_approve:
                hitl_res = ToolResult(
                    tool_name="request_human_approval",
                    success=True,
                    output="Human Approved (DEMO MODE): high-value expense claims auto-approved for this demo run.",
                )
            else:
                hitl_res = self.execute_tool(
                    "request_human_approval",
                    {
                        "reason": f"{len(high_value)} expense claim(s) exceed ${APPROVAL_THRESHOLD:,.2f} and require manager review.",
                        "data": high_value,
                        "risk_level": "high",
                    },
                )
            state.record_action(
                tool_name="request_human_approval",
                params=high_value,
                output=hitl_res.output,
                success=hitl_res.success,
                error=hitl_res.error,
                thought="High-value expense claims detected. Requesting manager approval.",
            )
            if not hitl_res.success:
                state.status = AgentStatus.FAILED
                state.final_summary = "Execution halted: human rejected the high-value expense claims."
                return state
            state.status = AgentStatus.EXECUTING

        if not self._portal_login(state):
            state.status = AgentStatus.FAILED
            state.final_summary = "Execution halted: could not authenticate to the ERP portal."
            return state

        submitted = 0
        for claim in flagged:
            state.step_count += 1
            submit_res = self._submit_invoice_form(
                vendor=str(claim.get("employee_name", "Unknown Employee")),
                amount=_claim_amount(claim),
                due_date=str(claim.get("date", "")),
                po_number=str(claim.get("claim_id", "")),
            )
            state.record_action(
                tool_name="browser_click",
                params={"selector": "#submit-btn", "claim_id": claim.get("claim_id")},
                output=submit_res.output,
                success=submit_res.success,
                error=submit_res.error,
                thought=f"Logging flagged claim {claim.get('claim_id')} ({claim.get('employee_name')}) into the ERP portal.",
            )
            if submit_res.success:
                submitted += 1

        state.step_count += 1
        shot_res = self.execute_tool("browser_screenshot", {"label": "expense_audit_proof"})
        state.record_action(
            tool_name="browser_screenshot",
            params={"label": "expense_audit_proof"},
            output=shot_res.output,
            success=shot_res.success,
            evidence=shot_res.evidence,
            thought="Expense audit complete. Capturing screenshot evidence.",
        )
        state.retrieved_data["submitted_count"] = submitted
        return state

    def _expense_limit(self, goal: str, context: str) -> float:
        text = f"{goal} {context}"
        match = re.search(
            r"expense[^$]{0,60}\$([\d,]+(?:\.\d{2})?)", text, re.IGNORECASE
        ) or re.search(r"\$([\d,]+(?:\.\d{2})?)", text)
        return _parse_amount(match.group(1)) if match else DEFAULT_EXPENSE_LIMIT

    def _populate_retrieved_data_from_log(self, state: AgentState) -> None:
        """Recover invoice/expense facts from tool output when an LLM drove the run."""
        if state.retrieved_data:
            return

        for entry in reversed(state.action_log):
            if not entry.get("success"):
                continue
            tool_name = entry.get("tool")
            output = entry.get("output")

            if tool_name == "read_pdf" and isinstance(output, str):
                fields = parse_invoice_fields(output)
                if fields["amount"] > 0:
                    state.retrieved_data = fields
                    return

            if tool_name == "read_csv" and isinstance(output, list):
                limit = self._expense_limit(state.goal, state.company_context)
                flagged = [claim for claim in output if _claim_amount(claim) > limit]
                state.retrieved_data = {
                    "expense_limit": limit,
                    "total_claims": len(output),
                    "expense_claims": flagged,
                }
                return

    def _portal_login(self, state: AgentState) -> bool:
        nav_res = self.execute_tool("browser_navigate", {"url": f"{PORTAL_BASE}/"})
        if not nav_res.success:
            state.record_action(
                tool_name="browser_navigate",
                params={"url": f"{PORTAL_BASE}/"},
                output=nav_res.output,
                success=False,
                error=nav_res.error,
                thought="Opening the ERP portal login page.",
            )
            return False

        self.execute_tool("browser_type", {"selector": "#username", "text": "agent"})
        self.execute_tool("browser_type", {"selector": "#password", "text": "company123"})
        login_res = self.execute_tool("browser_click", {"selector": "#login-btn"})

        authenticated = login_res.success
        if authenticated:
            try:
                BrowserSession.get_instance().get_page().wait_for_selector("#new-invoice-btn", timeout=5000)
            except Exception:
                authenticated = False

        state.record_action(
            tool_name="browser_login",
            params={"username": "agent"},
            output="Authenticated to the ERP portal." if authenticated else "Portal login failed.",
            success=authenticated,
            error=None if authenticated else (login_res.error or "Dashboard did not load after login."),
            thought="Authenticating to the ERP portal with operator credentials.",
        )
        return authenticated

    def _submit_invoice_form(
        self,
        vendor: str,
        amount: float,
        due_date: str,
        po_number: str,
    ) -> ToolResult:
        page = BrowserSession.get_instance().get_page()
        nav_res = self.execute_tool("browser_navigate", {"url": f"{PORTAL_BASE}/invoice/new"})
        if not nav_res.success:
            return nav_res
        try:
            page.wait_for_selector("#vendor_name", timeout=5000)
        except Exception:
            return ToolResult(
                tool_name="browser_click",
                success=False,
                output="",
                error="Invoice form did not open.",
            )

        self.execute_tool("browser_type", {"selector": "#vendor_name", "text": vendor})
        self.execute_tool("browser_type", {"selector": "#amount", "text": f"{amount:.2f}"})
        self.execute_tool("browser_type", {"selector": "#due_date", "text": due_date})
        self.execute_tool("browser_type", {"selector": "#po_number", "text": po_number})
        submit_res = self.execute_tool("browser_click", {"selector": "#submit-btn"})
        if not submit_res.success:
            return submit_res

        try:
            page.wait_for_selector("#success-alert", timeout=5000)
        except Exception:
            return ToolResult(
                tool_name="browser_click",
                success=False,
                output="",
                error="Submission confirmation was not displayed.",
            )
        return ToolResult(
            tool_name="browser_click",
            success=True,
            output=f"Invoice for {vendor} (${amount:,.2f}) submitted successfully.",
        )

    # ------------------------------------------------------------------
    # LLM-driven execution
    # ------------------------------------------------------------------

    def _run_llm_loop(self, client, model: str, state: AgentState, auto_approve: bool) -> AgentState:
        """Executes LLM tool-calling loop with failure recovery and exponential backoff."""
        openai_tools = [t.schema() for t in self.tools.values()]
        halted_by_human = False

        while state.step_count < state.max_steps:
            state.step_count += 1
            try:
                response = client.chat.completions.create(
                    model=model,
                    messages=state.messages,
                    tools=openai_tools,
                    tool_choice="auto",
                    temperature=0.1,
                )
            except Exception as e:
                # Exponential backoff for rate limits
                time.sleep(2)
                state.error_count += 1
                state.last_error = str(e)
                if state.error_count > 3:
                    state.status = AgentStatus.FAILED
                    break
                continue

            msg = response.choices[0].message
            state.messages.append(msg.model_dump(exclude_none=True))

            if not msg.tool_calls:
                state.final_summary = msg.content
                break

            # Execute tool calls
            for call in msg.tool_calls:
                tool_name = call.function.name
                try:
                    args = json.loads(call.function.arguments or "{}")
                except Exception:
                    args = {}

                if tool_name == "request_human_approval" and auto_approve:
                    tool_res = ToolResult(
                        tool_name=tool_name,
                        success=True,
                        output="Human Approved (DEMO MODE): approval gate auto-approved for this demo run.",
                    )
                else:
                    tool_res = self.execute_tool(tool_name, args)
                state.record_action(
                    tool_name=tool_name,
                    params=args,
                    output=tool_res.output,
                    success=tool_res.success,
                    error=tool_res.error,
                    evidence=tool_res.evidence,
                )

                # Feed observation back to LLM
                state.messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(
                        {"success": tool_res.success, "output": tool_res.output, "error": tool_res.error}
                    ),
                })

                # A rejected approval is a hard stop, regardless of what the LLM wants next.
                if tool_name == "request_human_approval" and not tool_res.success:
                    state.status = AgentStatus.FAILED
                    state.final_summary = f"Execution halted: human rejected the action ({tool_res.error})."
                    halted_by_human = True
                    break

                # Resilience: Consecutive failure recovery
                if not tool_res.success:
                    state.error_count += 1
                    state.last_error = tool_res.error
                    if state.error_count >= 2:
                        recovery_prompt = (
                            f"RECOVERY ALERT: Tool '{tool_name}' failed consecutively. "
                            f"Error: {tool_res.error}. Consider alternative approach or check policies."
                        )
                        state.messages.append({"role": "user", "content": recovery_prompt})
                else:
                    state.error_count = 0

            if halted_by_human:
                break

        return state

    def _verify_execution(self, state: AgentState) -> None:
        """Verifies final state using database and DOM verification strategies."""
        if "expense_claims" in state.retrieved_data:
            claims = state.retrieved_data.get("expense_claims", [])
            v_result = self.verifier.verify_expense_submissions(claims)
        else:
            vendor = state.retrieved_data.get("vendor")
            amount = state.retrieved_data.get("amount")
            if not vendor or amount is None:
                state.verified = False
                state.verification_details = {
                    "verified": False,
                    "method": "verification_failed",
                    "details": "No invoice data was extracted, so the outcome cannot be verified.",
                }
                state.status = AgentStatus.FAILED
                state.final_summary = state.verification_details["details"]
                return

            v_result = self.verifier.verify_invoice_submission(
                expected_vendor=str(vendor),
                expected_amount=float(amount),
                po_number=state.retrieved_data.get("po_number") or None,
            )

        # Strategy 3: independent LLM judge, only when no deterministic proof exists.
        if not v_result.get("verified"):
            state_summary = json.dumps(
                {
                    "status": state.status.value,
                    "steps": state.step_count,
                    "actions": [
                        {"tool": entry["tool"], "success": entry["success"]}
                        for entry in state.action_log
                    ],
                }
            )
            judge = self.verifier.llm_judge_verification(state.goal, state.evidence, state_summary)
            if judge.get("judged_by") == "llm" and judge.get("achieved"):
                v_result = {
                    "verified": True,
                    "method": "llm_judge",
                    "confidence": judge.get("confidence", 0.5),
                    "evidence": None,
                    "details": f"LLM judge confirmed the outcome: {judge.get('reasoning', '')}",
                }

        state.verified = bool(v_result.get("verified", False))
        state.verification_details = v_result
        if state.verified:
            state.status = AgentStatus.COMPLETED
            state.final_summary = f"Goal successfully completed and verified. {v_result.get('details', '')}"
        else:
            state.status = AgentStatus.FAILED
            state.final_summary = f"Goal execution completed but verification failed: {v_result.get('details', '')}"
