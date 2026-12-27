"""Info pages written next to the maps by render_map.py:
html/index.html (the player), html/areas.html, html/vnums.html, html/mobs.html,
html/items.html, and html/cartobot-src.zip (the source, linked from every page).
Reads state.json, map.json and only the character name from config.json."""
import html
import json
import os
import time
import zipfile

from dodbot import kill_level

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "html")
E = html.escape

CSS = """
:root{--bg:#f7f7f5;--fg:#222;--muted:#666;--line:#ddd;--accent:#4a7bd0;--bad:#d04040;--warn:#c08010;--good:#2f8a4a}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#16181c;--fg:#ddd;--muted:#999;--line:#333;--accent:#6d9bf0}}
:root[data-theme="dark"]{--bg:#16181c;--fg:#ddd;--muted:#999;--line:#333;--accent:#6d9bf0}
body{background:var(--bg);color:var(--fg);font:14px system-ui,sans-serif;margin:0;padding:16px;max-width:1100px}
a{color:var(--accent)} nav a{margin-right:14px} h1{margin:12px 0} h2{font-size:16px;margin:22px 0 8px}
.wrap{overflow-x:auto} table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600} td.n{text-align:right;font-variant-numeric:tabular-nums}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.tile{border:1px solid var(--line);border-radius:6px;padding:8px 10px}
.tile b{display:block;font-size:20px} .tile span{color:var(--muted);font-size:12px}
.bad{color:var(--bad)} .warn{color:var(--warn)} .good{color:var(--good)} small{color:var(--muted)}
input{font:inherit;padding:4px 8px;margin:4px 0 10px;width:100%;max-width:320px;
  background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:4px}
"""

FILTER_JS = """<script>
document.querySelectorAll('input[data-filter]').forEach(function(inp){
  var rows = document.querySelectorAll('#' + inp.dataset.filter + ' tbody tr');
  inp.addEventListener('input', function(){
    var q = inp.value.toLowerCase();
    rows.forEach(function(r){ r.style.display = r.textContent.toLowerCase().indexOf(q) < 0 ? 'none' : ''; });
  });
});
</script>"""

NAV = [("index.html", "Player"), ("areas.html", "Areas"), ("vnums.html", "Rooms by vnum"),
       ("mobs.html", "Mobs"), ("items.html", "Items"), ("maps/map.html", "Map"),
       ("cartobot-src.zip", "Source")]

# what goes in the source zip: code and docs only. Never config.json (the
# password), nor map.json/state.json (data, and megabytes of it)
SOURCE = ["dodbot.py", "render_map.py", "html_pages.py", "quotes.py", "html.sh", "README.md"]


def write_source_zip():
    path = os.path.join(OUT, "cartobot-src.zip")
    with zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
        for name in SOURCE:
            if os.path.exists(os.path.join(HERE, name)):
                z.write(os.path.join(HERE, name), os.path.join("cartobot", name))
    os.replace(path + ".tmp", path)     # never serve a half-written zip


def page(title, body, script=False):
    nav = "".join(f'<a href="{h}">{t}</a>' for h, t in NAV)
    return (f'<!doctype html><html><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)}</title><style>{CSS}</style></head><body>'
            f'<nav>{nav}</nav><h1>{E(title)}</h1>{body}'
            f'{FILTER_JS if script else ""}</body></html>')


def table(tid, head, rows, numeric=()):
    th = "".join(f"<th>{h}</th>" for h in head)
    body = "".join("<tr>" + "".join(
        f'<td class="n">{c}</td>' if i in numeric else f"<td>{c}</td>"
        for i, c in enumerate(row)) + "</tr>" for row in rows)
    return f'<div class="wrap"><table id="{tid}"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def tiles(items):
    return '<div class="tiles">' + "".join(
        f'<div class="tile"><b>{v}</b><span>{E(k)}</span></div>' for k, v in items) + "</div>"


def write(name, text):
    with open(os.path.join(OUT, name), "w") as f:
        f.write(text)


def main(rooms, area_of, slug):
    with open(os.path.join(HERE, "state.json")) as f:
        st = json.load(f)
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            name = json.load(f).get("name", "the bot")   # never anything else from config
    except OSError:
        name = "the bot"
    os.makedirs(OUT, exist_ok=True)

    areas = {}
    for rid, r in rooms.items():
        areas.setdefault(area_of(r), []).append(rid)
    worn = st.get("worn_areas", {})

    def area_link(a):
        return f'<a href="maps/{slug(a)}.html">{E(a)}</a>'

    def frontier(r):
        return sum(1 for t in r["exits"].values() if t is None)

    # --- player
    skills = sorted(st.get("skills", {}).items(), key=lambda kv: -kv[1])
    wins = sorted(((m, s) for m, s in st.get("mob_stats", {}).items() if s.get("wins")),
                  key=lambda kv: -kv[1]["wins"])[:10]
    fares = st.get("fares", {})
    body = tiles([
        ("level", st.get("level", "?")),
        ("kills", f'{st.get("kills", 0):,}'),
        ("deaths", st.get("deaths", 0)),
        ("experience earned", f'{st.get("xp_gained", 0):,}'),
        ("rooms mapped", f"{len(rooms):,}"),
        ("areas visited", len(areas)),
        ("unexplored exits", sum(frontier(r) for r in rooms.values())),
        ("copper", f'{st.get("copper", 0):,}'),
        ("deity", E(st.get("deity") or "none")),
        ("favor", E(str(st.get("favor", "?")))),
    ])
    body += f'<p><small>State saved {E(st.get("updated", "?"))}; page built {time.strftime("%Y-%m-%d %H:%M")}.</small></p>'
    if worn:
        body += "<h2>Areas giving no experience</h2><ul>" + "".join(
            f"<li>{area_link(a)}: {50 - n} more kills elsewhere to reset</li>"
            for a, n in worn.items()) + "</ul>"
    if fares:
        body += "<h2>Known passages</h2>" + table("fares", ["Destination", "Price", "Paid to", "From room", "Taken"], [
            (E(d), E(f["price"]), E(f.get("npc") or "?"),
             f'#{E(str(f["room"]))}' if f.get("room") else "?", "yes" if f.get("taken") else "no")
            for d, f in fares.items()])
    body += "<h2>Skills</h2>" + table("skills", ["Skill", "Learned"],
                                     [(E(k), f"{v}%") for k, v in skills], numeric=(1,))
    if wins:
        body += "<h2>Most-killed mobs</h2>" + table("prey", ["Mob", "Wins"],
                                                   [(E(m), s["wins"]) for m, s in wins], numeric=(1,))
    write("index.html", page(f"{name}", body))

    # --- areas
    rows = []
    for a in sorted(areas, key=lambda a: -len(areas[a])):
        ids = areas[a]
        vn = sorted(int(v) for v in ids)
        rs = [rooms[i] for i in ids]
        status = (f'<span class="warn">no xp ({50 - worn[a]} kills to reset)</span>' if a in worn
                  else "")
        rows.append((area_link(a), f"{vn[0]}–{vn[-1]}", len(ids), sum(frontier(r) for r in rs),
                     sum(1 for r in rs if r.get("danger_level")), status,
                     f'<a href="maps/{slug(a)}.dot">dot</a>'))
    body = ('<input data-filter="areas" placeholder="Filter areas">'
            + table("areas", ["Area", "Vnums", "Rooms", "Unexplored exits", "Danger rooms", "Status", ""],
                    rows, numeric=(2, 3, 4)))
    write("areas.html", page("Areas", body, script=True))

    # --- rooms by vnum
    rows = []
    for rid in sorted(rooms, key=int):
        r = rooms[rid]
        exits = ", ".join(
            f'{d}→{"?" if t is None else "none" if t == "X" else "#" + t}'
            + (" (locked)" if r.get("blocked", {}).get(d) else "")
            for d, t in r["exits"].items() if t != "X")
        flags = " ".join(f for f, on in (("danger", r.get("danger_level")), ("healer", r.get("healer")),
                                         ("no-fight", r.get("safe")), ("dark", r.get("dark"))) if on)
        rows.append((f'<span id="v{E(rid)}">#{E(rid)}</span>', E(r["name"]), area_link(area_of(r)),
                     E(exits), flags, r.get("visits", 0)))
    body = (f"<p>{len(rooms):,} rooms.</p>"
            '<input data-filter="vnums" placeholder="Filter by vnum, name, area, exit…">'
            + table("vnums", ["Vnum", "Name", "Area", "Exits", "Flags", "Visits"], rows, numeric=(5,)))
    write("vnums.html", page("Rooms by vnum", body, script=True))

    # --- mobs
    stats = st.get("mob_stats", {})
    level = st.get("level", 0)
    rows = []
    for line, info in sorted(st.get("mob_lines", {}).items()):
        if not info.get("kw"):
            continue
        s = stats.get(line, {})
        need = kill_level(info, s)
        cls = "" if need is None else "good" if need <= level else "bad"
        rows.append((E(line), E(info["kw"]), f'<span class="{cls}">{"?" if need is None else need}</span>',
                     s.get("wins", 0), s.get("flees", 0), s.get("deaths", 0),
                     "never attack" if s.get("never") else ""))
    body = ("<p>Kill level is the bot's estimate of the level at which it kills that mob "
            "easily, from <code>consider</code> and its fights: green ones it hunts now.</p>"
            '<input data-filter="mobs" placeholder="Filter mobs">'
            + table("mobs", ["Mob", "Keyword", "Kill level", "Wins", "Flees", "Deaths", ""], rows,
                    numeric=(2, 3, 4, 5)))
    write("mobs.html", page("Mobs", body, script=True))

    # --- items: where each was bought, looted or seen lying about
    def where(rids):
        out = []
        for rid in rids:
            r = rooms.get(rid)
            out.append(f'<a href="vnums.html#v{E(rid)}">#{E(rid)}</a>'
                       + (f" {E(r['name'])}, {area_link(area_of(r))}" if r else ""))
        return "<br>".join(out)

    def money(cp):
        parts, left = [], cp
        for unit, v in (("pp", 500), ("gp", 100), ("ep", 50), ("sp", 10), ("cp", 1)):
            if left >= v:
                parts.append(f"{left // v} {unit}")
                left %= v
        return " ".join(parts) or "free"

    ids = st.get("item_ids", {})

    def stats(name):
        i = ids.get(name.lower())
        if not i:
            return ""
        if i.get("failed"):
            return "<small>couldn't identify</small>"
        bits = [i.get("type", ""), i.get("wear", "")]
        bits += [f"{k} {i[k]}" for k in ("level", "avg_damage", "armor", "weight", "value") if k in i]
        bits += [f"{k} {v:+d}" for k, v in i.get("affects", {}).items()]
        return E(", ".join(b for b in bits if b)) or f'<small title="{E(i.get("raw", ""))}">identified</small>'

    rows = []
    for rid, shop in st.get("shops", {}).items():
        for it in shop.get("items", []):
            lv = it.get("level")
            rows.append((it["name"].lower(), E(it["name"]), "sold", where([rid]),
                         money(it["cp"]) + (f" <small>(level {lv})</small>" if lv else ""),
                         stats(it["name"])))
    for item, mobs in st.get("loot", {}).items():
        for mob, e in mobs.items():
            rows.append((item.lower(), E(item), "dropped by " + E(mob), where(e["rooms"]),
                         f'{e["n"]} looted', stats(item)))
    for line, e in st.get("floor_items", {}).items():
        rows.append((line.lower(), E(line), "lying about", where(e["rooms"]), "", ""))
    rows.sort(key=lambda r: r[0])
    body = (f"<p>{len(rows):,} sources: shop lists (<code>list</code>), what the bot "
            "looted from corpses, and objects it saw lying in rooms. Stats are from "
            "the bot's scrolls of identify.</p>"
            '<input data-filter="items" placeholder="Filter by item, mob, room, area…">'
            + table("items", ["Item", "How", "Where", "Price / count", "Identified"], [r[1:] for r in rows]))
    write("items.html", page("Items", body, script=True))
    write_source_zip()
    return ["index.html", "areas.html", "vnums.html", "mobs.html", "items.html", "cartobot-src.zip"]
