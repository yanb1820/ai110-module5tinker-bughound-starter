import json
import re
from typing import Any, Dict, List, Optional

from reliability.risk_assessor import assess_risk


BARE_EXCEPT_REPLACEMENT = "except Exception as e:\n        # [BugHound] log or handle the error\n        "


class BugHoundAgent:
    """
    BugHound runs a small agentic workflow:

    1) PLAN: decide what to look for
    2) ANALYZE: detect issues (heuristics or LLM)
    3) ACT: propose a fix (heuristics or LLM)
    4) TEST: run simple reliability checks
    5) REFLECT: decide whether to apply the fix automatically
    """

    def __init__(self, client: Optional[Any] = None):
        # client should implement: complete(system_prompt: str, user_prompt: str) -> str
        self.client = client
        self.logs: List[Dict[str, str]] = []

    # ----------------------------
    # Public API
    # ----------------------------
    def run(self, code_snippet: str) -> Dict[str, Any]:
        self.logs = []
        self._log("PLAN", "Planning a quick scan + fix proposal workflow.")

        issues = self.analyze(code_snippet)
        self._log("ANALYZE", f"Found {len(issues)} issue(s).")

        fixed_code = self.propose_fix(code_snippet, issues)
        if fixed_code.strip() == "":
            self._log("ACT", "No fix produced (refused, error, or empty output).")

        risk = assess_risk(original_code=code_snippet, fixed_code=fixed_code, issues=issues)
        self._log("TEST", f"Risk assessed as {risk.get('level', 'unknown')} (score={risk.get('score', '-')}).")

        if risk.get("should_autofix"):
            self._log("REFLECT", "Fix appears safe enough to auto-apply under current policy.")
        else:
            self._log("REFLECT", "Fix is not safe enough to auto-apply. Human review recommended.")

        return {
            "issues": issues,
            "fixed_code": fixed_code,
            "risk": risk,
            "logs": self.logs,
        }

    # ----------------------------
    # Workflow steps
    # ----------------------------
    def analyze(self, code_snippet: str) -> List[Dict[str, str]]:
        if not self._can_call_llm():
            self._log("ANALYZE", "Using heuristic analyzer (offline mode).")
            return self._heuristic_analyze(code_snippet)

        self._log("ANALYZE", "Using LLM analyzer.")
        system_prompt = (
            "You are BugHound, a code review assistant. "
            "Your response must be ONLY a valid JSON array — no explanation, no prose, no markdown, no backticks. "
            "If there are no issues, return an empty array: []"
        )
        user_prompt = (
            "Analyze this Python code for potential issues.\n"
            "Return ONLY a JSON array using this exact format (no other text):\n"
            '[{"type": "Reliability", "severity": "High", "msg": "description of issue"}]\n\n'
            f"CODE:\n{code_snippet}"
        )

        raw = self._call_llm("ANALYZE", system_prompt, user_prompt, fallback_name="heuristics")
        if raw is None:
            return self._heuristic_analyze(code_snippet)

        issues = self._parse_json_array_of_issues(raw)

        if issues is None:
            preview = raw[:120].replace("\n", "\\n") if raw else "(empty)"
            self._log("ANALYZE", f"LLM output was not parseable JSON. Raw output preview: {preview!r}")
            self._log("ANALYZE", "Falling back to heuristics.")
            return self._heuristic_analyze(code_snippet)

        return issues

    def propose_fix(self, code_snippet: str, issues: List[Dict[str, str]]) -> str:
        if not issues:
            self._log("ACT", "No issues, returning original code unchanged.")
            return code_snippet

        if not self._can_call_llm():
            self._log("ACT", "Using heuristic fixer (offline mode).")
            return self._heuristic_fix(code_snippet, issues)

        self._log("ACT", "Using LLM fixer.")
        system_prompt = (
            "You are BugHound, a careful refactoring assistant. "
            "Return ONLY the full rewritten Python code. No markdown, no backticks."
        )
        user_prompt = (
            "Rewrite the code to address the issues listed. "
            "Preserve behavior when possible. Keep changes minimal.\n\n"
            f"ISSUES (JSON):\n{json.dumps(issues)}\n\n"
            f"CODE:\n{code_snippet}"
        )

        raw = self._call_llm("ACT", system_prompt, user_prompt, fallback_name="heuristic fixer")
        if raw is None:
            return self._heuristic_fix(code_snippet, issues)

        cleaned = self._strip_code_fences(raw).strip()

        if not cleaned or cleaned.startswith("```"):
            self._log("ACT", "LLM returned empty or unstrippable output. Falling back to heuristic fixer.")
            return self._heuristic_fix(code_snippet, issues)

        if "def " in code_snippet and "def " not in cleaned:
            self._log("ACT", "LLM returned incomplete fix (missing function body). Falling back to heuristic fixer.")
            return self._heuristic_fix(code_snippet, issues)

        return cleaned

    # ----------------------------
    # Heuristic analyzer/fixer
    # ----------------------------
    def _heuristic_analyze(self, code: str) -> List[Dict[str, str]]:
        issues: List[Dict[str, str]] = []

        non_comment_code = "\n".join(
            line for line in code.splitlines()
            if not line.strip().startswith("#")
        )
        if "print(" in non_comment_code:
            issues.append(
                {
                    "type": "Code Quality",
                    "severity": "Low",
                    "msg": "Found  print statements. Consider using logging for non-toy code.",
                }
            )

        if re.search(r"\bexcept\s*:\s*(\n|#|$)", code):
            issues.append(
                {
                    "type": "Reliability",
                    "severity": "High",
                    "msg": "Found a bare `except:`. Catch a specific exception or use `except Exception as e:`.",
                }
            )

        if "TODO" in code:
            issues.append(
                {
                    "type": "Maintainability",
                    "severity": "Medium",
                    "msg": "Found TODO comments. Unfinished logic can hide bugs or missing cases.",
                }
            )

        return issues

    def _heuristic_fix(self, code: str, issues: List[Dict[str, str]]) -> str:
        fixed = code

        issue_types = {i.get("type") for i in issues}

        if "Reliability" in issue_types:
            fixed = re.sub(r"\bexcept\s*:\s*", BARE_EXCEPT_REPLACEMENT, fixed)

        if "Code Quality" in issue_types:
            if "import logging" not in fixed:
                fixed = "import logging\n\n" + fixed
            fixed = fixed.replace("print(", "logging.info(")

        return fixed

    # ----------------------------
    # Parsing + utilities
    # ----------------------------
    def _parse_json_array_of_issues(self, text: str) -> Optional[List[Dict[str, str]]]:
        text = self._strip_code_fences(text.strip())
        parsed = self._try_json_loads(text)
        if isinstance(parsed, dict):
            parsed = [parsed]
        if isinstance(parsed, list):
            return self._normalize_issues(parsed)

        # Fall back to the first [...] block inside surrounding prose.
        array_str = self._extract_first_json_array(text)
        parsed = self._try_json_loads(array_str) if array_str else None
        if isinstance(parsed, list):
            return self._normalize_issues(parsed)

        return None

    def _normalize_issues(self, arr: List[Any]) -> List[Dict[str, str]]:
        return [
            {
                "type": str(item.get("type", "Issue")),
                "severity": str(item.get("severity", "Unknown")),
                "msg": str(item.get("msg", "")).strip(),
            }
            for item in arr
            if isinstance(item, dict)
        ]

    def _try_json_loads(self, s: str) -> Any:
        try:
            return json.loads(s)
        except Exception:
            return None

    def _extract_first_json_array(self, s: str) -> Optional[str]:
        start = s.find("[")
        if start == -1:
            return None
        depth = 0
        for i in range(start, len(s)):
            if s[i] == "[":
                depth += 1
            elif s[i] == "]":
                depth -= 1
                if depth == 0:
                    return s[start : i + 1]
        return None

    def _strip_code_fences(self, text: str) -> str:
        text = text.strip()
        match = re.search(r"```(?:\w+)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(1)
        return text

    def _call_llm(self, step: str, system_prompt: str, user_prompt: str, fallback_name: str) -> Optional[str]:
        """Returns the LLM output, or None (after logging) if the call raised."""
        try:
            return self.client.complete(system_prompt=system_prompt, user_prompt=user_prompt)
        except Exception as e:
            self._log(step, f"API Error: {e}. Falling back to {fallback_name}.")
            return None

    def _can_call_llm(self) -> bool:
        return self.client is not None and hasattr(self.client, "complete")

    def _log(self, step: str, message: str) -> None:
        self.logs.append({"step": step, "message": message})