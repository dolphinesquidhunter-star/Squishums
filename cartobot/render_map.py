#!/usr/bin/env python3
"""Render map.json (written by dodbot.py) to html/maps/map.html (grid view, one
panel per floor) and html/maps/map.dot (Graphviz), plus one HTML and DOT file per area.
Usage: python3 render_map.py"""
import html
import json
import os
import re
from collections import deque

import html_pages

HERE = os.path.dirname(os.path.abspath(__file__))
OFF = {"north": (0, -1, 0), "south": (0, 1, 0), "east": (1, 0, 0), "west": (-1, 0, 0),
       "northeast": (1, -1, 0), "northwest": (-1, -1, 0), "southeast": (1, 1, 0),
       "southwest": (-1, 1, 0), "up": (0, 0, 1), "down": (0, 0, -1)}
CELL = 34


def layout(rooms):
    """Give every room grid coordinates by walking exits; each connected group
    gets its own origin. Collisions are nudged to the nearest free cell."""
    pos, taken = {}, {}
    group_of = {}
    groups = []
    for start in sorted(rooms, key=int):
        if start in pos:
            continue
        gi = len(groups)
        groups.append([])
        pos[start] = (0, 0, 0)
        taken[(gi, 0, 0, 0)] = start
        q = deque([start])
        while q:
            cur = q.popleft()
            group_of[cur] = gi
            groups[gi].append(cur)
            x, y, z = pos[cur]
            for d, nxt in rooms[cur]["exits"].items():
                if not nxt or nxt == "X" or nxt not in rooms or nxt in pos:
                    continue
                dx, dy, dz = OFF[d]
                p = (x + dx, y + dy, z + dz)
                r = 0
                while (gi,) + p in taken:
                    r += 1
                    p = (x + dx * (r + 1), y + dy * (r + 1) + (r if not dx and not dy else 0), z + dz)
                pos[nxt] = p
                taken[(gi,) + p] = nxt
                q.append(nxt)
    return pos, group_of, groups


UNKNOWN = "Unknown area"


def area_of(r):
    return r.get("area") or UNKNOWN


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "area"
    return s + "-area" if s == "map" else s   # html/maps/map.* is the full map


def node(rid):
    return "r" + rid.replace("-", "m")   # vnums can be negative


def write_dot(path, rooms, all_rooms, name):
    """rooms: the ones to draw. Exits to rooms outside it point at one dashed
    node per neighbouring area."""
    with open(path, "w") as f:
        f.write(f'digraph "{name.replace(chr(34), "")}" {{\n node [shape=box,fontsize=9];\n')
        for rid, r in rooms.items():
            f.write(f' {node(rid)} [label="#{rid} {r["name"].replace(chr(34), "")}"];\n')
        outside = set()
        for rid, r in rooms.items():
            for d, t in r["exits"].items():
                if not t or t == "X" or t not in all_rooms:
                    continue
                lab = d[:2] if len(d) > 5 else d[0]
                if t in rooms:
                    f.write(f' {node(rid)} -> {node(t)} [label="{lab}",fontsize=7];\n')
                else:
                    other = area_of(all_rooms[t])
                    o = "a_" + slug(other).replace("-", "_")
                    if o not in outside:
                        outside.add(o)
                        f.write(f' {o} [label="to {other}",shape=ellipse,style=dashed];\n')
                    f.write(f' {node(rid)} -> {o} [label="{lab}",fontsize=7,style=dashed];\n')
        f.write("}\n")


def main():
    with open(os.path.join(HERE, "map.json")) as f:
        rooms = json.load(f)["rooms"]
    out = os.path.join(HERE, "html", "maps")
    os.makedirs(out, exist_ok=True)
    write_dot(os.path.join(out, "map.dot"), rooms, rooms, "dod")
    areas = {}
    for rid, r in rooms.items():
        areas.setdefault(area_of(r), {})[rid] = r
    links = []
    for name in sorted(areas, key=lambda a: (a == UNKNOWN, a)):
        sub = areas[name]
        base = os.path.join(out, slug(name))
        write_dot(base + ".dot", sub, rooms, name)
        write_html(base + ".html", sub, rooms, name, home="map.html")
        vn = sorted(int(v) for v in sub)
        links.append(f'<li><a href="{slug(name)}.html">{html.escape(name)}</a> '
                     f'<small>{len(sub)} rooms · vnums {vn[0]}–{vn[-1]} · '
                     f'<a href="{slug(name)}.dot">dot</a></small></li>')
    write_html(os.path.join(out, "map.html"), rooms, rooms, "Dawn of Demise map",
               area_links="<h2>Areas</h2><ul>" + "".join(links) + "</ul>")
    pages = html_pages.main(rooms, area_of, slug)
    print(f"wrote html/maps/map.html, html/maps/map.dot, {len(areas)} area maps, "
          f"and html/{', html/'.join(pages)}: {len(rooms)} rooms")


def write_html(path, rooms, all_rooms, heading, home=None, area_links=""):
    pos, group_of, groups = layout(rooms)

    # --- html
    panels = []
    for gi, members in sorted(enumerate(groups), key=lambda g: -len(g[1])):
        for z in sorted({pos[m][2] for m in members}, reverse=True):
            layer = [m for m in members if pos[m][2] == z]
            xs = [pos[m][0] for m in layer]
            ys = [pos[m][1] for m in layer]
            minx, miny = min(xs), min(ys)
            w = (max(xs) - minx + 1) * CELL + CELL
            h = (max(ys) - miny + 1) * CELL + CELL

            def xy(m):
                return ((pos[m][0] - minx) * CELL + CELL, (pos[m][1] - miny) * CELL + CELL)

            parts = []
            for m in layer:
                x1, y1 = xy(m)
                for d, t in rooms[m]["exits"].items():
                    if t and t != "X" and t in pos and group_of.get(t) == gi and pos[t][2] == z:
                        x2, y2 = xy(t)
                        parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" class="e"/>')
            for m in layer:
                r = rooms[m]
                x, y = xy(m)
                cls = "r"
                if r.get("danger_level"):
                    cls += " danger"
                elif any(t is None for t in r["exits"].values()):
                    cls += " frontier"
                ud = "".join(s for d, s in (("up", "▲"), ("down", "▼"))
                             if r["exits"].get(d) not in (None, "X"))
                tip = html.escape(f"#{m} {r['name']}\n" + "\n".join(r["things"][:8]))
                parts.append(f'<g><title>{tip}</title><rect x="{x-9}" y="{y-9}" width="18" '
                             f'height="18" rx="3" class="{cls}"/>'
                             f'<text x="{x}" y="{y+4}" class="ud">{ud}</text></g>')
            title = rooms[layer[0]]["name"]
            panels.append(f'<section><h2>Region {gi + 1} · floor {z} · {len(layer)} rooms '
                          f'<small>(e.g. {html.escape(title)})</small></h2>'
                          f'<div class="scroll"><svg width="{w}" height="{h}">{"".join(parts)}'
                          f'</svg></div></section>')

    total = len(rooms)
    back = f'<p><a href="{home}">← all areas</a></p>' if home else ""
    frontier = sum(1 for r in rooms.values() if any(t is None for t in r["exits"].values()))
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(heading)}</title><style>
:root{{--bg:#f7f7f5;--fg:#222;--room:#4a7bd0;--edge:#999;--front:#e0a020;--danger:#d04040}}
@media (prefers-color-scheme: dark){{:root:not([data-theme="light"]){{--bg:#16181c;--fg:#ddd;--room:#6d9bf0;--edge:#555}}}}
:root[data-theme="dark"]{{--bg:#16181c;--fg:#ddd;--room:#6d9bf0;--edge:#555}}
body{{background:var(--bg);color:var(--fg);font:14px system-ui,sans-serif;margin:0;padding:16px}}
.scroll{{overflow:auto;max-width:100%}} h2{{font-size:15px;margin:18px 0 6px}} small{{opacity:.6;font-weight:400}}
.e{{stroke:var(--edge);stroke-width:2}} .r{{fill:var(--room)}} .frontier{{fill:var(--front)}}
.danger{{fill:var(--danger)}} a{{color:var(--room)}} .ud{{font-size:10px;fill:#fff;text-anchor:middle;pointer-events:none}}
</style></head><body>
<p><a href="../index.html">Player</a> · <a href="../areas.html">Areas</a> · <a href="../vnums.html">Rooms by vnum</a> · <a href="../mobs.html">Mobs</a> · <a href="../items.html">Items</a> · <a href="../cartobot-src.zip">Source</a></p>
{back}<h1>{html.escape(heading)}</h1>
<p>{total} rooms mapped · {frontier} with unexplored exits (amber) · red = rooms where the bot died.
Hover a room for its name and contents. ▲▼ = up/down exits.</p>
{area_links}
{''.join(panels)}
</body></html>"""
    with open(path, "w") as f:
        f.write(page)


if __name__ == "__main__":
    main()
