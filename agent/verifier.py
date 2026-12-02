# agent/verifier.py
import json
import os
from typing import Any, Dict, List, Optional

from tools.api_tools import APICallTool
from tools.browser_tools import ReadPageTextTool, ScreenshotTool

DEFAULT_API_BASE = os.getenv("PORTAL_BASE_URL", "http://127.0.0.1:8001")


class OutcomeVerifier:
    """Outcome Verification Engine.

    Verifies that the agent's actions actually achieved the requested business goal
    using three complementary verification strategies:
    1. Database check: Query the backend ERP API to confirm record existence.
    2. DOM check: Inspect browser page text and capture screenshot proof.
    3. LLM Judge: Evaluate evidence against original success criteria.
    """

    def __init__(self, api_base: str = DEFAULT_API_BASE, api_key: Optional[str] = None):
        self.api_base = api_base
        self.api_key = api_key or os.getenv("PORTAL_API_KEY", "dev-portal-key")

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _list_invoices(self) -> Optional[List[Dict[str, Any]]]:
        result = APICallTool().execute(
            url=f"{self.api_base}/api/invoices",
            method="GET",
            headers=self._headers(),
        )
        if not (result.success and isinstance(result.output, dict)):
            return None
        body = result.output.get("body", {})
        if isinstance(body, dict):
            invoices = body.get("invoices", [])
            return invoices if isinstance(invoices, list) else []
        return body if isinstance(body, list) else []

    def verify_invoice_submission(
        self,
        expected_vendor: str,
        expected_amount: float,
        po_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify that an invoice was actually created and logged in the ERP system."""
        # Strategy 1: Direct backend database/API check
        invoices = self._list_invoices()
        if invoices is not None:
            for inv in invoices:
                vendor_match = inv.get("vendor", "").strip().lower() == expected_vendor.strip().lower()
                try:
                    amount_match = abs(float(inv.get("amount", 0.0)) - float(expected_amount)) < 0.05
                except (TypeError, ValueError):
                    amount_match = False
                po_match = True if not po_number else (
                    inv.get("po_number", "").strip().lower() == po_number.strip().lower()
                )

                if vendor_match and amount_match and po_match:
                    return {
                        "verified": True,
                        "method": "database_check",
                        "confidence": 1.0,
                        "evidence": inv,
                        "details": (
                            f"Confirmed invoice #{inv.get('id')} in ERP database for {expected_vendor} "
                            f"(${expected_amount:,.2f}). Status: {inv.get('status')}"
                        ),
                    }

        # Strategy 2: Browser DOM check (must show the success banner *and* the exact record)
        page_reader = ReadPageTextTool()
        page_result = page_reader.execute()

        if page_result.success:
            text = page_result.output
            lowered = text.lower()
            success_banner = "invoice processed successfully" in lowered or "success" in lowered
            vendor_on_page = expected_vendor.lower() in lowered
            amount_on_page = any(
                candidate in text
                for candidate in (f"{expected_amount:,.2f}", f"{expected_amount:.2f}")
            )
            if success_banner and vendor_on_page and amount_on_page:
                shot = ScreenshotTool().execute(label="verification_proof")
                return {
                    "verified": True,
                    "method": "dom_check",
                    "confidence": 0.9,
                    "evidence": shot.evidence,
                    "details": f"Found submission confirmation for {expected_vendor} on the page.",
                }

        return {
            "verified": False,
            "method": "verification_failed",
            "confidence": 0.0,
            "evidence": None,
            "details": (
                f"Could not verify submission for vendor '{expected_vendor}' "
                f"with amount ${expected_amount:,.2f}."
            ),
        }

    def verify_expense_submissions(self, claims: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Verify every flagged expense claim was logged in the ERP system."""
        if not claims:
            return {
                "verified": True,
                "method": "expense_audit",
                "confidence": 1.0,
                "evidence": None,
                "details": "No expense claims exceeded the configured limit; nothing required logging.",
            }

        invoices = self._list_invoices()
        if invoices is None:
            return {
                "verified": False,
                "method": "expense_audit",
                "confidence": 0.0,
                "evidence": None,
                "details": "Could not reach the ERP API to verify expense claims.",
            }

        missing = []
        for claim in claims:
            claim_id = str(claim.get("claim_id", "")).strip().lower()
            employee = str(claim.get("employee_name", "")).strip().lower()
            try:
                amount = float(str(claim.get("amount", 0)).replace(",", ""))
            except (TypeError, ValueError):
                amount = 0.0

            found = any(
                inv.get("po_number", "").strip().lower() == claim_id
                and inv.get("vendor", "").strip().lower() == employee
                and abs(float(inv.get("amount", 0.0)) - amount) < 0.05
                for inv in invoices
            )
            if not found:
                missing.append(claim.get("claim_id"))

        if missing:
            return {
                "verified": False,
                "method": "expense_audit",
                "confidence": 0.0,
                "evidence": None,
                "details": f"Expense claims missing from the ERP ledger: {', '.join(map(str, missing))}.",
            }

        return {
            "verified": True,
            "method": "expense_audit",
            "confidence": 1.0,
            "evidence": claims,
            "details": f"All {len(claims)} flagged expense claim(s) were logged in the ERP ledger.",
        }

    def llm_judge_verification(
        self,
        goal: str,
        evidence: List[str],
        state_summary: str,
    ) -> Dict[str, Any]:
        """Use LLM as an impartial judge to determine if evidence proves completion."""
        api_key = os.getenv("OPENAI_API_KEY") or os.getenv("HF_TOKEN") or os.getenv("API_KEY")
        base_url = os.getenv("OPENAI_BASE_URL") or os.getenv("API_BASE_URL")
        model_name = os.getenv("MODEL_NAME") or "gpt-4o"

        if not api_key or api_key in ("dummy", "test", ""):
            # No model available: do not fabricate success from the mere presence of files.
            return {
                "achieved": False,
                "confidence": 0.0,
                "reasoning": "No LLM configured; deterministic verification is authoritative.",
                "judged_by": "fallback",
            }

        try:
            from openai import OpenAI

            client = OpenAI(api_key=api_key, base_url=base_url)
            prompt = f"""You are an enterprise auditor evaluating an autonomous AI agent's task execution.

Original Goal:
{goal}

Evidence Artifacts Collected:
{chr(10).join(evidence) if evidence else "None"}

Execution State Summary:
{state_summary}

Determine with high confidence whether the requested business outcome was achieved.
Respond ONLY with a JSON object:
{{"achieved": true/false, "confidence": 0.0-1.0, "reasoning": "Explanation of verification findings"}}
"""
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
                temperature=0.0,
            )
            result = json.loads(response.choices[0].message.content or "{}")
            result["judged_by"] = "llm"
            return result
        except Exception as e:
            return {
                "achieved": False,
                "confidence": 0.0,
                "reasoning": f"LLM judge unavailable ({e}).",
                "judged_by": "fallback",
            }
