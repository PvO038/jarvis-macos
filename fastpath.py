#!/usr/bin/env python3
"""Fast, deterministic answers for a small set of simple commands.

This module intentionally handles only self-contained requests that can be
answered quickly. Anything else returns None so the normal DSH agent can take
over. Home Assistant writes are sent through Home Assistant's own conversation
API only for short, single-intent home commands; the fast path never guesses.
"""

from __future__ import annotations

import ast
import json
import operator
import os
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass

HA_URL = os.environ.get(
    "JARVIS_HA_URL",
    "http://homeassistant.local:8123/api/conversation/process",
)
HA_TOKEN_SERVICE = os.environ.get(
    "JARVIS_HA_TOKEN_SERVICE",
    "jarvis.home-assistant",
)
HA_TIMEOUT_SECONDS = 4.0
_HA_TOKEN: str | None = None

HOME_KEYWORDS = (
    "lamp", "lampen", "licht", "lichten", "verlichting", "schakelaar",
    "stopcontact", "thermostaat", "temperatuur", "verwarming", "airco",
    "ventilator", "gordijn", "gordijnen", "rolluik", "rolluiken",
    "zonwering", "scene", "scène", "sfeer", "sensor", "sensoren",
    "televisie", "tv", "muziek",
    "speaker", "stekker", "apparaat", "apparaten",
)

APP_ALIASES = {
    "systeeminstellingen": ("com.apple.systempreferences", "Systeeminstellingen"),
    "system settings": ("com.apple.systempreferences", "Systeeminstellingen"),
    "rekenmachine": ("com.apple.calculator", "Rekenmachine"),
    "calculator": ("com.apple.calculator", "Rekenmachine"),
    "safari": ("com.apple.Safari", "Safari"),
    "notities": ("com.apple.Notes", "Notities"),
    "notes": ("com.apple.Notes", "Notities"),
    "kalender": ("com.apple.iCal", "Kalender"),
    "agenda": ("com.apple.iCal", "Kalender"),
    "calendar": ("com.apple.iCal", "Kalender"),
    "mail": ("com.apple.mail", "Mail"),
    "finder": ("com.apple.finder", "Finder"),
}

NUM = r"\d+(?:[.,]\d+)?"
OP = r"(?:\+|-|\*|/|×|x|:|plus|min|minus|keer|gedeeld\s+door|gedeeld|deel)"
EXPR_RE = re.compile(rf"(?<!\d){NUM}(?:\s*{OP}\s*{NUM})+(?!\d)", re.IGNORECASE)
ARITH_THRESHOLD = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
CALC_WORDS = {
    "reken", "bereken", "uit", "wat", "is", "hoeveel", "zijn", "de",
    "het", "even", "eens", "graag", "alsjeblieft", "voor", "mij", "kun",
    "kunt", "kan", "je",
}


@dataclass(frozen=True)
class FastResult:
    text: str
    activity: str
    source: str
    should_speak: bool = True


def _home_assistant_token() -> str:
    global _HA_TOKEN
    if _HA_TOKEN:
        return _HA_TOKEN
    token = subprocess.check_output(
        ["/usr/bin/security", "find-generic-password", "-s", HA_TOKEN_SERVICE, "-w"],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=5,
    ).strip()
    if not token:
        raise RuntimeError("geen Home Assistant-token")
    _HA_TOKEN = token
    return token


def _is_simple_home_request(norm: str) -> bool:
    if len(norm.split()) > 20:
        return False
    if not any(keyword in norm for keyword in HOME_KEYWORDS):
        return False
    if re.search(r"\b(daarna|vervolgens|verder|terwijl|maar|eerst|ook|en)\b", norm):
        return False
    if re.search(r"[.!?].+", norm):
        return False
    return True


def _try_home_assistant(text: str, norm: str) -> FastResult | None:
    if not _is_simple_home_request(norm):
        return None
    try:
        token = _home_assistant_token()
        payload = json.dumps({"text": text, "language": "nl"}).encode("utf-8")
        request = urllib.request.Request(
            HA_URL,
            data=payload,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=HA_TIMEOUT_SECONDS) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if body.get("continue_conversation"):
        return None
    response = body.get("response")
    if not isinstance(response, dict):
        return None
    response_type = response.get("response_type")
    data = response.get("data")
    if not isinstance(data, dict) or data.get("failed"):
        return None
    speech = (((response.get("speech") or {}).get("plain") or {}).get("speech"))
    if not isinstance(speech, str) or not speech.strip():
        return None

    speech = speech.strip()
    if response_type == "query_answer":
        if re.fullmatch(r"-?\d+(?:[.,]\d+)?", speech):
            if "hoeveel" in norm and not re.search(r"\b(graden|temperatuur)\b", norm):
                speech = f"Dat zijn er {speech}."
            else:
                speech = f"Dat is {speech}."
        elif speech[-1] not in ".!?":
            speech += "."
    elif response_type == "action_done":
        speech = "Gedaan: " + speech.rstrip(".!?") + "."
        return FastResult(
            text=speech,
            activity="Home Assistant",
            source="home_assistant",
            should_speak=False,
        )
    else:
        return None
    return FastResult(text=speech, activity="Home Assistant", source="home_assistant")


def _evaluate(expr: str) -> int | float:
    tree = ast.parse(expr, mode="eval")

    def visit(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and type(node.op) in ARITH_THRESHOLD:
            left = visit(node.left)
            right = visit(node.right)
            if isinstance(node.op, ast.Div) and right == 0:
                raise ZeroDivisionError
            return ARITH_THRESHOLD[type(node.op)](left, right)
        raise ValueError("ongeldige expressie")

    return visit(tree)


def _format_number(value: int | float) -> str:
    if isinstance(value, float) and abs(value - round(value)) < 1e-9:
        value = int(round(value))
    if isinstance(value, int):
        return f"{value:,}".replace(",", ".")
    return f"{value:.6f}".rstrip("0").rstrip(".").replace(".", ",")


def _normalize_expression(expr: str) -> str:
    expr = expr.lower()
    replacements = (
        ("gedeeld door", "/"),
        ("gedeeld", "/"),
        ("deel", "/"),
        ("keer", "*"),
        ("plus", "+"),
        ("minus", "-"),
        ("min", "-"),
        ("×", "*"),
        ("x", "*"),
        (":", "/"),
        (",", "."),
    )
    for old, new in replacements:
        expr = expr.replace(old, new)
    return re.sub(r"\s+", "", expr)


def _parse_arithmetic(phrase: str) -> FastResult | None:
    if not re.search(r"\b(reken|bereken|wat\s+is|hoeveel\s+is|wat\s+zijn|hoeveel\s+zijn)\b", phrase, re.IGNORECASE):
        return None
    match = EXPR_RE.search(phrase)
    if not match:
        return None
    residue = phrase[:match.start()] + " " + phrase[match.end():]
    words = re.findall(r"[a-zà-ÿ]+", residue.lower())
    if any(word not in CALC_WORDS for word in words):
        return None
    normalized = _normalize_expression(match.group(0))
    try:
        value = _evaluate(normalized)
    except Exception:
        return None
    display = normalized.replace("*", " × ").replace("/", " ÷ ").replace("+", " + ").replace("-", " - ").replace(".", ",")
    display = re.sub(r"\s+", " ", display).strip()
    return FastResult(
        text=f"{display} = {_format_number(value)}.",
        activity="Rekenen",
        source="arithmetic",
    )


def _open_app(bundle_id: str) -> bool:
    try:
        result = subprocess.run(
            ["open", "-b", bundle_id],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if result.returncode != 0:
            return False
        time.sleep(0.2)
        return True
    except Exception:
        return False


def _try_mac_action(text: str, norm: str) -> FastResult | None:
    opened_name = ""
    remainder = norm
    app_match = re.match(
        r"^(?:open|start)\s+(?:(?:de|het|even)\s+)*"
        r"(?P<app>" + "|".join(re.escape(alias) for alias in sorted(APP_ALIASES, key=len, reverse=True)) + r")"
        r"(?:\s+(?P<rest>.+?))?\s*$",
        norm,
        re.IGNORECASE,
    )
    if app_match:
        alias = app_match.group("app").lower()
        if alias not in APP_ALIASES:
            return None
        bundle_id, opened_name = APP_ALIASES[alias]
        rest = (app_match.group("rest") or "").strip()
        if rest:
            rest = re.sub(r"^en\s+", "", rest, flags=re.IGNORECASE)
            calc = _parse_arithmetic(rest)
            if calc is None or bundle_id != "com.apple.calculator":
                return None
            if not _open_app(bundle_id):
                return None
            return FastResult(
                text=calc.text,
                activity="Mac: app openen",
                source="open_app",
            )
        if not _open_app(bundle_id):
            return None
        return FastResult(
            text=f"De {opened_name} is open.",
            activity="Mac: app openen",
            source="open_app",
            should_speak=False,
        )

    calc = _parse_arithmetic(norm)
    if calc is not None:
        return calc
    return None


def try_fast_path(text: str) -> FastResult | None:
    """Return a fast result for a clearly simple request, else None."""
    norm = text.strip().lower()
    if not norm:
        return None
    result = _try_home_assistant(text, norm)
    if result is not None:
        return result
    return _try_mac_action(text, norm)
