"""The WiFi QR code: the network's name and password in the format phone cameras understand
("WIFI:T:WPA;S:<name>;P:<password>;;"). Scanning it offers to join the network."""

from __future__ import annotations

from .config import WifiConfig
from .state import QrCard

TITLE = "WiFi QR code"  # above a card without a code


def _escape(value: str) -> str:
    """Backslash before the characters that have a meaning in the WIFI: format."""
    for ch in '\\;,:"':
        value = value.replace(ch, "\\" + ch)
    return value


def wifi_payload(ssid: str, password: str = "", security: str = "WPA",
                 hidden: bool = False) -> str:
    """The text of the QR code. `security`: "WPA", "WEP" or "nopass" (open network)."""
    parts = [f"T:{security}", f"S:{_escape(ssid)}"]
    if security != "nopass":
        parts.append(f"P:{_escape(password)}")
    if hidden:
        parts.append("H:true")
    return "WIFI:" + ";".join(parts) + ";;"


def wifi_card(cfg: WifiConfig) -> QrCard:
    """The card to show: the code with "WiFi: <name>" above it and the password under it
    (or, without a usable config, a card that says what's missing)."""
    if not cfg.ssid:
        return QrCard(None, TITLE, "Set the network name in Home Assistant or wifi.ssid")
    if cfg.security != "nopass" and not cfg.password:
        return QrCard(None, TITLE, "Set the password in Home Assistant or wifi.password")
    if cfg.security == "nopass":
        text = "Scan to join the WiFi"
    elif cfg.show_password:
        text = f"Password: {cfg.password}"
    else:
        text = "Scan to join the WiFi"
    return QrCard(wifi_payload(cfg.ssid, cfg.password, cfg.security, cfg.hidden),
                  f"WiFi: {cfg.ssid}", text)
