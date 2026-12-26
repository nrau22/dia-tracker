#!/usr/bin/env python3
"""DiaTracker-ilmoitukset: lukee tietokannan ja lähettää viestit ntfy.sh:n kautta."""
import json, os, sys, urllib.request
from datetime import datetime, timedelta, date, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Helsinki")
URL = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_KEY"]
TOPIC = os.environ["NTFY_TOPIC"]
APP_URL = os.environ.get("APP_URL", "")
QS, QE = os.environ.get("QUIET_START", ""), os.environ.get("QUIET_END", "")  # esim. 22 ja 7
DRY = os.environ.get("DRY_RUN") == "1"
HOUR = timedelta(hours=1)
sent = set()


def api(method, path, body=None, prefer=None):
    headers = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{URL}/rest/v1/{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode()
        return json.loads(text) if text else None


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def hhmm(dt):
    return dt.astimezone(TZ).strftime("%d.%m. klo %H:%M")


def quiet():
    if not (QS and QE):
        return False
    h, s, e = datetime.now(TZ).hour, int(QS), int(QE)
    return (h >= s or h < e) if s > e else (s <= h < e)


def publish(title, msg, prio=3, tags=""):
    if DRY:
        print(f"[DRY] {title}: {msg}")
        return
    headers = {"Title": title, "Priority": str(prio), "Tags": tags}
    if APP_URL:
        headers["Click"] = APP_URL
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg.encode(), headers=headers, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def send(key, title, msg, prio=3, tags=""):
    if key in sent:
        return
    if quiet():
        print(f"Hiljainen aika, siirretään: {title}")
        return
    publish(title, msg, prio, tags)
    if not DRY:
        api("POST", "notif_log", {"key": key}, "resolution=ignore-duplicates")
    sent.add(key)


def tightest(left, limits):
    """Pienin raja, jonka sisällä ollaan (esim. 6 h, jos aikaa on 5 h jäljellä), tai None."""
    inside = [t for t in limits if left <= t]
    return min(inside) if inside else None


def timer(prefix, label, ev, hours, pre_limits, late_step=None, expire=False, end=None):
    """pre_limits: tuntirajat ennen umpeutumista. late_step: myöhässä-muistutuksen väli tunteina (None = vain kerran).
    expire=True: kyse on vanhenemisesta (insuliini), ei vaihtamisesta."""
    end = end or parse(ev["occurred_at"]) + hours * HOUR
    left = (end - datetime.now(end.tzinfo)).total_seconds() / 3600
    base = f"{prefix}:{ev['id']}"
    if left <= 0:
        n = 0 if late_step is None else int(-left // late_step)
        if expire:
            send(f"{base}:late{n}", f"{label} vanhentunut",
                 f"{label} vanheni {hhmm(end)}. Ota uusi ampulli käyttöön.", 4, "rotating_light")
        else:
            send(f"{base}:late{n}", f"{label} myöhässä",
                 f"{label} olisi pitänyt vaihtaa {hhmm(end)}. Myöhässä {int(-left)} h.", 4, "rotating_light")
        return
    t = tightest(left, pre_limits)
    if t is not None:
        left_txt = f"{int(left // 24)} vrk {int(left % 24)} h" if left >= 24 else f"{int(left)} h {int(left % 1 * 60)} min"
        if expire:
            send(f"{base}:pre{t}", f"{label} vanhenee pian",
                 f"{label} vanhenee {hhmm(end)} ({left_txt} jäljellä).", 3, "warning")
        else:
            send(f"{base}:pre{t}", f"{label} vaihdettava pian",
                 f"{label}: {left_txt} jäljellä. Vaihto {hhmm(end)}.", 3, "warning")


def last(kind):
    r = api("GET", f"events?kind=eq.{kind}&order=occurred_at.desc&limit=1")
    return r[0] if r else None


def main():
    if "test" in sys.argv:
        publish("DiaTracker testi", "Ilmoitukset toimivat.", 3, "white_check_mark")
        return
    sent.update(r["key"] for r in api("GET", "notif_log?select=key"))

    s = last("set")
    if s:
        hrs = lambda e: 72 if e.get("variant") == "3" else 168
        full = s
        if s.get("partial"):  # vain setti vaihdettu: säiliön ikä rajoittaa
            r = api("GET", f"events?kind=eq.set&partial=eq.false&occurred_at=lte.{quote(s['occurred_at'], safe='')}&order=occurred_at.desc&limit=1")
            full = r[0] if r else s
        end = min(parse(s["occurred_at"]) + hrs(s) * HOUR, parse(full["occurred_at"]) + hrs(full) * HOUR)
        timer("set", f"Setti ({s.get('variant') or '7'} pv)", s, hrs(s), [12, 6], 6, end=end)
    n = last("sensor")
    if n and n.get("status") != "faulty":
        timer("sensor", "Sensori", n, 360, [24], 12)
    i = last("insulin_warm")
    if i:
        st = api("GET", "settings?key=eq.insulin_days")
        days = int(st[0]["value"]) if st else 28
        timer("ins", "NovoRapid (huoneenlämmössä)", i, days * 24, [72], expire=True)

    for it in api("GET", "inventory?select=*"):
        if it["item"] == "cannula":
            continue
        k = f"stock:{it['item']}:low"
        if it["qty"] <= it["warn_at"]:
            send(k, "Tarvike loppumassa", f"{it['label']}: {it['qty']} jäljellä (raja {it['warn_at']}). Tilaa lisää.", 3, "package")
        elif k in sent:
            api("DELETE", f"notif_log?key=eq.{quote(k)}")  # saldo palasi rajan yli, ilmoitus saa tulla uudelleen

    today = datetime.now(TZ).date()
    for e in api("GET", "expiries?select=*"):
        if not e["expires"]:
            continue
        d = date.fromisoformat(e["expires"])
        days = (d - today).days
        if days < 0:
            send(f"exp:{e['item']}:{d}:late", f"{e['label']} vanhentunut",
                 f"{e['label']} vanheni {d.strftime('%d.%m.%Y')}. Hanki uusi.", 4, "rotating_light")
        else:
            t = tightest(days, [30, 14, 7])
            if t is not None:
                send(f"exp:{e['item']}:{d}:{t}", f"{e['label']} vanhenee pian",
                     f"{e['label']} vanhenee {d.strftime('%d.%m.%Y')} ({days} pv). Hanki uusi.", 3, "warning")
    # Muistion muistutukset: lähetetään kun aika on tullut, merkitään lähetetyksi
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n in api("GET", f"notes?select=id,body&reminded=eq.false&remind_at=lte.{now_utc}&order=remind_at"):
        if quiet():
            print("Hiljainen aika, muistutus siirretään")
            break
        publish("Muistutus", n["body"][:300], 3, "bell")
        if not DRY:
            api("PATCH", f"notes?id=eq.{n['id']}", {"reminded": True})


if __name__ == "__main__":
    main()