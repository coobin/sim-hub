"""Keep the carrier's dialing address separate from the displayed phone number."""

import os
import re

PREFIX = "125831"


def split_peer(card, raw):
    if card == "CN" and raw.startswith(PREFIX):
        peer = raw[len(PREFIX) :]
        if re.fullmatch(r"[0-9]{3,}", peer):
            return True, peer
    return False, raw


def suffix(secondary):
    value = os.getenv("CN_SUB_SUFFIX" if secondary else "CN_MAIN_SUFFIX", "")
    return value if re.fullmatch("[0-9]{4}", value) else ""


def label(card, secondary):
    if card != "CN":
        return card
    name = suffix(secondary) or ("副号" if secondary else "")
    return f"CN · {name}" if name else "CN"


def describe(card, raw):
    secondary, peer = split_peer(card, raw)
    return dict(display_peer=peer, line=label(card, secondary), secondary=secondary)


def valid_destination(card, number):
    if not re.fullmatch(r"\+?[0-9]{3,18}", number):
        return False
    if card == "CN" and number.startswith(PREFIX):
        secondary, peer = split_peer(card, number)
        return secondary and not peer.startswith(PREFIX)
    return True
