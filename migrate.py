"""Offline, idempotent import from a read-only snapshot of legacy SQLite."""

import argparse
import sqlite3
from pathlib import Path
from hub import Hub, CARDS


def import_rows(hub, card, path):
    if card not in CARDS:
        raise ValueError(card)
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    dest = hub.db
    dest.execute("BEGIN IMMEDIATE")
    before = dest.total_changes
    try:
        for table in ("text_messages", "call_records"):
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
            for r in db.execute("SELECT * FROM " + table):
                ref = f"import:{table}:{r['id']}"
                if dest.execute(
                    "SELECT 1 FROM history WHERE card=? AND ref=?", (card, ref)
                ).fetchone():
                    continue
                if table == "text_messages":
                    incoming = r["type"] == "incoming"
                    kind = "收到" if incoming else "发出"
                    peer = r["from"] if incoming else r["to"]
                    body = r["content"]
                    moment = r["created_at"]
                else:
                    kind = "呼入" if r["direction"] == "inbound" else "呼出"
                    peer, body, moment = r["peer"], "", r["started_at"]
                dest.execute(
                    "INSERT INTO history(card,moment,kind,peer,body,state,ref) VALUES(?,?,?,?,?,?,?)",
                    (card, int(moment) // 1000, kind, peer, body, r["status"], ref),
                )
        dest.commit()
        return dest.total_changes - before
    except Exception:
        dest.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("card", choices=CARDS)
    p.add_argument("snapshot", type=Path)
    p.add_argument("--target", default="data/staging")
    args = p.parse_args()
    app = Hub(args.target, False)
    print(args.card, import_rows(app, args.card, args.snapshot))
    app.db.close()


def migrate_preferences(hub, card, snapshot, recordings):
    """Import explicitly selected operational settings without copying credentials."""
    import json, shutil, time

    db = sqlite3.connect(Path(snapshot).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        props = {
            k: json.loads(v)
            for k, v in db.execute(
                "SELECT id,value FROM properties WHERE id in ('notification_channels','auto_flymode_config','call_config','sip_phone_alert','sms_filter_keywords')"
            )
        }
        call = props.get("call_config", {})
        bark = next(
            (x for x in props.get("notification_channels", []) if x["type"] == "bark"),
            {},
        )
        fly = props.get("auto_flymode_config", {})
        cfg = hub.cards[card].settings.copy()
        cfg.update(
            calls=card != "HK" and not call.get("callsDisabled", True),
            record=card != "HK" and call.get("autoRecordEnabled", False),
            notify=bark.get("enabled", False),
            private=False,
            formats=bark.get("config", {}).get("formats", {}),
            idle=fly.get("idleTimeoutHours", 0) if fly.get("enabled") else 0,
            alert=card == "CN" and props.get("sip_phone_alert", False),
        )
        hub.save(card, cfg)
        if card == "CN":
            hub.save("words", props.get("sms_filter_keywords", []))
        for row in db.execute("SELECT * FROM scheduled_tasks WHERE enabled=1"):
            days = row["interval_days"]
            due = (row["last_run_at"] or row["created_at"]) // 1000 + days * 86400
            if not 1 <= days <= 365 or due <= time.time():
                raise ValueError("存在过期或无效的定时短信，需人工核对")
            hub.db.execute(
                "INSERT OR IGNORE INTO tasks(id,card,number,body,days,due) VALUES(?,?,?,?,?,?)",
                (
                    card + str(row["id"]),
                    card,
                    row["phone_number"],
                    row["content"],
                    days,
                    due,
                ),
            )
        for row in db.execute(
            "SELECT id,recording_path FROM call_records WHERE length(recording_path)>0"
        ):
            path = Path(recordings) / Path(row["recording_path"]).name
            if path.is_file() and not path.is_symlink() and path.suffix == ".wav":
                shutil.copyfile(
                    path,
                    hub.cards[card].recording("import:call_records:" + str(row["id"])),
                )
    finally:
        db.close()
