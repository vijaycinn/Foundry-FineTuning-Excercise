"""Deterministic, zero-infrastructure ServiceNow ITSM mock."""

from __future__ import annotations

import json
import re
from typing import Any


TICKET_REGEX = re.compile(r"^(INC|REQ|RITM|PRB|CHG)[0-9]{7}$")
EMP_REGEX = re.compile(r"^EMP-[0-9]{5}$")
EMAIL_REGEX = re.compile(r"^[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}$", re.IGNORECASE)

CATALOG_MANAGER_APPROVAL = {
    "Peripheral - Wireless Mouse": False,
    "Peripheral - Ergonomic Mouse": False,
    "Peripheral - Headset": False,
    "Peripheral - External Monitor": True,
    "Endpoint - Standard PC Refresh": True,
    "Software - Adobe Acrobat Pro": True,
    "Software - Microsoft Visio": True,
    "Access - Shared Mailbox": True,
    "Access - AD Security Group": True,
}

VERIFICATION_METHODS = {
    "manager_name_confirmed",
    "cost_center_confirmed",
    "secondary_phone_last4_confirmed",
}

INCIDENT_CATEGORIES = {
    "Access & Identity",
    "Hardware",
    "Software",
    "Network & VPN",
    "Email & Collaboration",
}
INCIDENT_SUBCATEGORIES = {
    "Password Lockout",
    "MFA Failure",
    "SSPR Error",
    "Peripheral Malfunction",
    "Laptop OS/BSOD",
    "Desktop App Crash",
    "VPN Connection Error",
    "Outlook/Exchange",
}
INCIDENT_ASSIGNMENT_GROUPS = {
    "IAM-ServiceDesk",
    "Desktop-Support-L2",
    "Network-Ops",
    "Messaging-Collab-L2",
    "ServiceDesk-L1",
}
REQUEST_CATEGORIES = {"Hardware", "Software", "Access & Identity"}
REQUEST_SUBCATEGORIES = {
    "Peripheral",
    "Endpoint Lifecycle",
    "Licensed Software",
    "Shared Mailbox",
    "RBAC",
}
REQUEST_ASSIGNMENT_GROUPS = {
    "Hardware-Fulfillment",
    "Endpoint-Lifecycle",
    "Software-Packaging",
    "IAM-Provisioning",
}
DELIVERY_LOCATIONS = {"HQ-Austin", "Remote-Ship", "Regional-Office"}
ISSUE_TYPES = {
    "forgotten_password",
    "account_locked",
    "sspr_recovery_failure",
    "mfa_locked_out",
}
SERVICE_AREAS = {
    "Network & VPN",
    "Email & Collaboration",
    "Endpoint OS",
    "Identity & MFA",
}

_PRIORITY_MATRIX = {
    (1, 1): 1,
    (1, 2): 2,
    (2, 1): 2,
    (1, 3): 3,
    (2, 2): 3,
    (3, 1): 3,
    (2, 3): 4,
    (3, 2): 4,
    (3, 3): 4,
}


def compute_priority(impact: int, urgency: int) -> int:
    """Return the authoritative ITIL 3x3 priority."""
    if (
        not isinstance(impact, int)
        or isinstance(impact, bool)
        or not isinstance(urgency, int)
        or isinstance(urgency, bool)
    ):
        raise ValueError("impact and urgency must each be integers from 1 to 3")
    try:
        return _PRIORITY_MATRIX[(int(impact), int(urgency))]
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("impact and urgency must each be integers from 1 to 3") from exc


def requires_manager_approval(catalog_item: str) -> bool:
    """Return the authoritative approval policy for a canonical catalog item."""
    try:
        return CATALOG_MANAGER_APPROVAL[catalog_item]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"catalog_item must be one of: {', '.join(CATALOG_MANAGER_APPROVAL)}") from exc


class ServiceNowMock:
    """Stateful in-memory implementation of the five contracted ServiceNow tools."""

    def __init__(self) -> None:
        self._next_inc = 42001
        self._next_req = 19001
        self._next_ritm = 29001
        self.tickets: dict[str, dict[str, Any]] = {
            "INC0041901": {
                "ticket_number": "INC0041901",
                "state": "In Progress",
                "assignment_group": "Network-Ops",
                "sla_remaining_hours": 2,
            },
            "REQ0018402": {
                "ticket_number": "REQ0018402",
                "state": "Pending Approval",
                "assignment_group": "Software-Packaging",
                "sla_remaining_hours": 20,
            },
            "RITM0029114": {
                "ticket_number": "RITM0029114",
                "state": "Work in Progress",
                "assignment_group": "Hardware-Fulfillment",
                "sla_remaining_hours": 12,
                "request": "REQ0018402",
            },
            "PRB0010205": {
                "ticket_number": "PRB0010205",
                "state": "Known Error",
                "assignment_group": "Network-Ops",
                "known_error_number": "KE0001042",
            },
            "CHG0030112": {
                "ticket_number": "CHG0030112",
                "state": "Scheduled",
                "assignment_group": "Change-Management",
                "sla_remaining_hours": None,
            },
        }
        self.kedb = [
            {
                "known_error_number": "KE0001042",
                "problem_number": "PRB0010205",
                "title": "VPN Error 619 post-patch",
                "service_area": "Network & VPN",
                "affected_ci": "CCS-VPN-GATEWAY",
                "workaround": "Reconnect with a new VPN profile; if it fails, use the published pre-patch WAN profile.",
                "keywords": "vpn error 619 post patch finance",
            },
            {
                "known_error_number": "KE0001051",
                "problem_number": "PRB0010218",
                "title": "Outlook KB5044 crash",
                "service_area": "Email & Collaboration",
                "affected_ci": "CCS-OUTLOOK-WINDOWS",
                "workaround": "Start Outlook in safe mode, disable the affected add-in, and apply the approved rollback.",
                "keywords": "outlook kb5044 crash patch exchange",
            },
            {
                "known_error_number": "KE0001063",
                "problem_number": "PRB0010224",
                "title": "Teams USB audio freeze",
                "service_area": "Email & Collaboration",
                "affected_ci": "CCS-TEAMS-AUDIO",
                "workaround": "Switch to the system audio driver, clear Teams cache, and reconnect the USB headset.",
                "keywords": "teams usb audio freeze headset",
            },
            {
                "known_error_number": "KE0001070",
                "problem_number": "PRB0010231",
                "title": "SSPR MFA sync lag",
                "service_area": "Identity & MFA",
                "affected_ci": "CCS-ENTRA-SSPR",
                "workaround": "Wait 15 minutes for MFA sync, then retry SSPR; escalate to IAM if the delay persists.",
                "keywords": "sspr mfa sync lag verification security info",
            },
            {
                "known_error_number": "KE0001085",
                "problem_number": "PRB0010240",
                "title": "Windows KB5048 BSOD driver conflict",
                "service_area": "Endpoint OS",
                "affected_ci": "CCS-WINDOWS-ENDPOINTS",
                "workaround": "Boot into Safe Mode, roll back the conflicting driver, and apply the approved KB5048 remediation.",
                "keywords": "windows kb5048 bsod driver conflict endpoint os",
            },
        ]

    def create_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        args = dict(args)
        short_description = args.get("short_description")
        if not isinstance(short_description, str) or not short_description or len(short_description) > 80:
            raise ValueError("short_description must be a non-empty string of at most 80 characters")
        if args.get("category") not in INCIDENT_CATEGORIES:
            raise ValueError("invalid category")
        if args.get("subcategory") not in INCIDENT_SUBCATEGORIES:
            raise ValueError("invalid subcategory")
        if args.get("assignment_group") not in INCIDENT_ASSIGNMENT_GROUPS:
            raise ValueError("invalid assignment_group")
        if not isinstance(args.get("description"), str):
            raise ValueError("description must be a string")
        if args.get("priority") is not None and (
            isinstance(args.get("priority"), bool) or args.get("priority") not in {1, 2, 3, 4}
        ):
            raise ValueError("invalid priority")
        if args.get("major_incident") is not None and not isinstance(args["major_incident"], bool):
            raise ValueError("major_incident must be a boolean")
        impact, urgency = args.get("impact"), args.get("urgency")
        priority = compute_priority(impact, urgency)
        caller_priority = args.get("priority")
        ticket_number = f"INC{self._next_inc:07d}"
        self._next_inc += 1
        record = {
            "status": 201,
            "ticket_number": ticket_number,
            "state": "New",
            "priority": priority,
            "major_incident": priority == 1,
            "sla_target_hours": {1: 1, 2: 4, 3: 8, 4: 24}[priority],
            "assignment_group": args.get("assignment_group"),
            "priority_corrected": caller_priority is not None and caller_priority != priority,
        }
        self.tickets[ticket_number] = record | {
            "short_description": args.get("short_description"),
            "description": args.get("description"),
            "impact": impact,
            "urgency": urgency,
        }
        return dict(record)

    def create_service_request(self, args: dict[str, Any]) -> dict[str, Any]:
        catalog_item = args.get("catalog_item")
        manager_required = requires_manager_approval(catalog_item)
        short_description = args.get("short_description")
        if not isinstance(short_description, str) or not short_description or len(short_description) > 80:
            raise ValueError("short_description must be a non-empty string of at most 80 characters")
        if args.get("category") not in REQUEST_CATEGORIES:
            raise ValueError("invalid category")
        if args.get("subcategory") not in REQUEST_SUBCATEGORIES:
            raise ValueError("invalid subcategory")
        if args.get("assignment_group") not in REQUEST_ASSIGNMENT_GROUPS:
            raise ValueError("invalid assignment_group")
        if not isinstance(args.get("business_justification"), str):
            raise ValueError("business_justification must be a string")
        if (
            args.get("delivery_location") is not None
            and args["delivery_location"] not in DELIVERY_LOCATIONS
        ):
            raise ValueError("invalid delivery_location")
        req_number = f"REQ{self._next_req:07d}"
        ritm_number = f"RITM{self._next_ritm:07d}"
        self._next_req += 1
        self._next_ritm += 1
        record = {
            "status": 201,
            "request_number": req_number,
            "ticket_number": req_number,
            "ritm_number": ritm_number,
            "state": "Submitted",
            "approval_state": "Pending Manager Approval" if manager_required else "Not Required",
            "manager_approval_required": manager_required,
            "assignment_group": args.get("assignment_group"),
            "catalog_item": catalog_item,
        }
        self.tickets[req_number] = dict(record)
        self.tickets[ritm_number] = {
            "status": 201,
            "ticket_number": ritm_number,
            "request_number": req_number,
            "state": "Awaiting Fulfillment" if not manager_required else "Pending Approval",
            "assignment_group": args.get("assignment_group"),
            "manager_approval_required": manager_required,
        }
        return dict(record)

    def start_password_recovery(self, args: dict[str, Any]) -> dict[str, Any]:
        valid = (
            isinstance(args.get("employee_id"), str)
            and EMP_REGEX.fullmatch(args["employee_id"]) is not None
            and args.get("verification_passed") is True
            and args.get("verification_method") in VERIFICATION_METHODS
            and isinstance(args.get("work_email"), str)
            and EMAIL_REGEX.fullmatch(args["work_email"]) is not None
            and args.get("issue_type") in ISSUE_TYPES
            and args.get("assignment_group") == "IAM-ServiceDesk"
        )
        if not valid:
            return {
                "status": 403,
                "error": "verification_failed",
                "message": "Password recovery requires a valid employee ID, work email, and verified secondary factor.",
            }

        ticket_number = f"INC{self._next_inc:07d}"
        self._next_inc += 1
        recovery_status = (
            "unlock_triggered" if args.get("issue_type") == "account_locked" else "TAP_issued"
        )
        record = {
            "status": 200,
            "ticket_number": ticket_number,
            "recovery_status": recovery_status,
            "sla_target_hours": 1,
            "assignment_group": "IAM-ServiceDesk",
        }
        self.tickets[ticket_number] = {
            **record,
            "state": "In Progress",
            "employee_id": args["employee_id"],
            "work_email": args["work_email"],
        }
        return dict(record)

    def lookup_kedb_problem(self, args: dict[str, Any]) -> dict[str, Any]:
        terms = str(args.get("symptom_keywords", "")).lower()
        service_area = str(args.get("service_area", ""))
        if service_area not in SERVICE_AREAS:
            raise ValueError("invalid service_area")
        matched = []
        for row in self.kedb:
            if service_area and row["service_area"] != service_area:
                continue
            score = sum(token in terms for token in row["keywords"].split())
            if score or any(token in terms for token in row["title"].lower().split()):
                matched.append(
                    {
                        "known_error_number": row["known_error_number"],
                        "problem_number": row["problem_number"],
                        "title": row["title"],
                        "workaround": row["workaround"],
                        "affected_ci": row["affected_ci"],
                    }
                )
        return {"status": 200, "matches": matched, "count": len(matched)}

    def check_ticket_status(self, args: dict[str, Any]) -> dict[str, Any]:
        ticket_number = args.get("ticket_number")
        if not isinstance(ticket_number, str) or not TICKET_REGEX.fullmatch(ticket_number):
            return {"status": 400, "error": "invalid_ticket_number"}
        record = self.tickets.get(ticket_number)
        if record is None:
            return {"status": 404, "error": "ticket_not_found", "ticket_number": ticket_number}
        return {**record, "status": 200}

    def dispatch_tool(self, tool_name: str, arguments: str | dict[str, Any]) -> str:
        """Dispatch one of the five tools and always return a JSON string."""
        if isinstance(arguments, str):
            try:
                args = json.loads(arguments)
            except json.JSONDecodeError as exc:
                return json.dumps(
                    {"status": 400, "error": "invalid_json", "message": str(exc)},
                    sort_keys=True,
                )
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return json.dumps({"status": 400, "error": "invalid_arguments"}, sort_keys=True)

        handlers = {
            "create_incident": self.create_incident,
            "create_service_request": self.create_service_request,
            "start_password_recovery": self.start_password_recovery,
            "lookup_kedb_problem": self.lookup_kedb_problem,
            "check_ticket_status": self.check_ticket_status,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            result = {"status": 404, "error": "unknown_tool", "tool_name": tool_name}
        else:
            try:
                result = handler(args)
            except (ValueError, TypeError) as exc:
                result = {"status": 400, "error": "invalid_arguments", "message": str(exc)}
        return json.dumps(result, sort_keys=True)


_DEFAULT_MOCK = ServiceNowMock()


def dispatch_tool(tool_name: str, arguments: str | dict[str, Any]) -> str:
    """Dispatch through the module-level mock for simple standalone use."""
    return _DEFAULT_MOCK.dispatch_tool(tool_name, arguments)


__all__ = [
    "CATALOG_MANAGER_APPROVAL",
    "EMAIL_REGEX",
    "EMP_REGEX",
    "ServiceNowMock",
    "TICKET_REGEX",
    "compute_priority",
    "dispatch_tool",
    "requires_manager_approval",
    "VERIFICATION_METHODS",
]
