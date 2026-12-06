#!/usr/bin/env python3
"""The netlist as a graph: the nets, the parts on them, and the wires off the board.

The connections are `stripboard/nets.py`'s and are not repeated here; this only draws them,
and writes two files beside this one:

  * `nets.dot` -- Graphviz input: `dot -Tsvg stripboard/nets.dot -o nets.svg`;
  * `nets.graphml` -- the same graph for yEd (or anything that reads GraphML), with the
    layout Graphviz computed already in it: `dot -Tjson` gives every node's box and every
    edge's spline, and those become y:Geometry and y:Path.

GraphML is not one of Graphviz's input formats, which is why there are two files rather than
one: `.dot` is what Graphviz reads, `.graphml` is what a graph editor reads.  The GraphML is
yEd's dialect, the same one `docs/wiring/dot-to-graphml.py` writes.

The picture is the netlist as it is read.  A net is an ellipse and a part is a box with its
value, joined by one edge per net and part that share a pin, with every shared pin's number on
it -- so no pin is left out.  A pad (a wire off the board, named in `PADS`) is dashed, and a
rail (`RAILS`, no part of the circuit on it) is a grey note.  Nets that `EQUIV` says are one
node in the pedal but separate copper are joined by a dashed red edge.

Then it checks the drawing, not just the data: the GraphML is parsed back, every pin of every
net must appear on exactly one edge and name the net `nets.py` puts it on, and every node
must have the geometry Graphviz gave it.  A picture that says a pin is on the wrong net is
worse than no picture.

    python3 stripboard/nets_graph.py [nets.dot] [nets.graphml]
"""
import itertools
import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import nets as NET

HERE = Path(__file__).resolve().parent
DEFAULT_DOT = HERE / 'nets.dot'
DEFAULT_GRAPHML = HERE / 'nets.graphml'

# One colour per kind of thing, so the shape and the colour say the same thing.
NET_FILL, NET_LINE = '#CFE3FF', '#3D6DA8'
PART_FILL, PART_LINE = '#F6E7C8', '#8A6D3B'
PAD_FILL, PAD_LINE = '#FFF8D6', '#9A7B00'
RAIL_FILL, RAIL_LINE = '#E6E6E6', '#777777'
EDGE_LINE = '#6F6F6F'
SAME_LINE = '#A30000'

FONT = 11          # points, in both files
PAD_FONT = 10      # pads carry a description, so they start smaller
PIN_FONT = 9       # the pin numbers on the edges
WRAP = 34          # columns a pad's description is broken at, so its box stays readable

NS = {'g': 'http://graphml.graphdrawing.org/xmlns',
      'y': 'http://www.yworks.com/xml/graphml'}


# ---------------------------------------------------------------- the graph
# A node is {'id', 'kind', 'label': [lines]}; an edge is {'source', 'target', 'kind',
# 'label'}.  Ids are prefixed by kind so a node cannot be mistaken for another kind, and so
# the checks below can read the endpoint back out of an edge.


def wrap(text, width=WRAP):
    """The words of `text` in lines of at most `width` columns."""
    lines, line = [], ''
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f'{line} {word}'.strip()
    if line:
        lines.append(line)
    return lines


def node_id(name):
    """The node a netlist name is drawn as: a net, or a rail when it has no pins."""
    return f'{"net" if name in NET.NETS else "rail"}_{name}'


def nodes():
    """Every net, rail, part and pad, in a fixed order."""
    out = []
    for net in sorted(NET.NETS):
        out.append({'id': node_id(net), 'kind': 'net', 'label': [net]})
    for ref in sorted(NET.PARTS):
        out.append({'id': f'part_{ref}', 'kind': 'part',
                    'label': [ref, NET.PARTS[ref]['value']]})
    for label in sorted(NET.PADS):
        out.append({'id': f'pad_{label}', 'kind': 'pad',
                    'label': [label] + wrap(NET.PADS[label][1])})
    for rail in sorted(NET.RAILS):
        out.append({'id': node_id(rail), 'kind': 'rail',
                    'label': [rail] + wrap(NET.RAILS[rail])})
    return out


def edges():
    """One edge per net and part that share a pin, one per pad, one per equivalent pair.

    A part and a net are joined once however many pins they share (U1 has two on LIN1), with
    every pin's number on that edge."""
    out = []
    for net in sorted(NET.NETS):
        pins = {}
        for pin in NET.NETS[net]:
            ref, _, num = pin.partition('.')
            pins.setdefault(ref, []).append(int(num))
        for ref in sorted(pins):
            out.append({'source': node_id(net), 'target': f'part_{ref}', 'kind': 'pin',
                        'label': ','.join(str(n) for n in sorted(pins[ref]))})
    for label in sorted(NET.PADS):
        out.append({'source': f'pad_{label}', 'target': node_id(NET.PADS[label][0]),
                    'kind': 'pad', 'label': None})
    for group in NET.EQUIV:
        for a, b in itertools.combinations(sorted(group), 2):
            out.append({'source': node_id(a), 'target': node_id(b), 'kind': 'same',
                        'label': 'same node (star tag)'})
    return out


def check_netlist():
    """`nets.py`'s own checks, and the things a drawing needs that it does not say.

    The netlist checks itself when run directly; this re-runs them, because a script that
    draws a netlist must not draw a broken one, and adds the two things only this file cares
    about: a pad pointing at a name that exists, and an equivalence group of real nets."""
    problems = NET.check_parts()
    for label, (net, _) in sorted(NET.PADS.items()):
        if net not in NET.NETS and net not in NET.RAILS:
            problems.append(f'pad {label} is on {net}, which is no net and no rail')
    for group in NET.EQUIV:
        for net in sorted(group):
            if net not in NET.NETS:
                problems.append(f'EQUIV names {net}, which is not a net')
    for net in sorted(set(NET.NETS) & set(NET.RAILS)):
        problems.append(f'{net} is both a net and a rail')
    return problems


# ---------------------------------------------------------------- Graphviz input
def dot_escape(text):
    return text.replace('\\', '\\\\').replace('"', '\\"')


def dot_label(lines):
    """Graphviz's line break inside a quoted label."""
    return '\\n'.join(dot_escape(line) for line in lines)


# What each kind of node looks like in the .dot.  The GraphML's shape and colour are the
# same thing in yEd's dialect, and are set from the same table below.
DOT_NODE = {
    'net':  f'shape=ellipse, style=filled, fillcolor="{NET_FILL}", color="{NET_LINE}", '
            f'fontcolor="#10233d", penwidth=1.2',
    'part': f'shape=box, style="rounded,filled", fillcolor="{PART_FILL}", '
            f'color="{PART_LINE}", penwidth=1.0',
    'pad':  f'shape=box, style="dashed,filled", fillcolor="{PAD_FILL}", '
            f'color="{PAD_LINE}", penwidth=1.0, fontsize={PAD_FONT}',
    'rail': f'shape=note, style="dashed,filled", fillcolor="{RAIL_FILL}", color="{RAIL_LINE}", '
            f'penwidth=1.0',
}

DOT_EDGE = {
    'pin':  f'color="{EDGE_LINE}"',
    'pad':  f'style=dotted, color="{PAD_LINE}", penwidth=1.2',
    'same': f'style=dashed, color="{SAME_LINE}", fontcolor="{SAME_LINE}", penwidth=1.4',
}


def dot_source(ns, es):
    out = [
        '// stripboard/nets.py as a graph, from stripboard/nets_graph.py.',
        '// Change the netlist and run it again; do not edit this file.',
        'graph nets {',
        '  graph [rankdir=LR, bgcolor="#fdfcf8", pad="0.4", nodesep="0.35", ranksep="0.6",',
        '         splines=spline]',
        f'  node [fontname="Helvetica", fontsize={FONT}, margin="0.10,0.05"]',
        f'  edge [fontname="Helvetica", fontsize={PIN_FONT}, fontcolor="#444444", '
        f'color="{EDGE_LINE}"]',
    ]
    for n in ns:
        out.append(f'  "{n["id"]}" [label="{dot_label(n["label"])}", {DOT_NODE[n["kind"]]}];')
    for e in es:
        attrs = DOT_EDGE[e['kind']]
        if e['label']:
            attrs = f'label="{dot_escape(e["label"])}", {attrs}'
        out.append(f'  "{e["source"]}" -- "{e["target"]}" [{attrs}];')
    out.append('}')
    return '\n'.join(out) + '\n'


# ---------------------------------------------------------------- yEd GraphML
NODE_LABEL = ('alignment="center" autoSizePolicy="content" fontFamily="Dialog" fontSize="%g" '
              'fontStyle="%s" hasBackgroundColor="false" hasLineColor="false" '
              'horizontalTextPosition="center" iconTextGap="4" textColor="#000000" '
              'verticalTextPosition="bottom" visible="true"')


def esc(text):
    return (text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            .replace('"', '&quot;'))


def shape_node(label, geom, fill, line, shape, dashed=False, bold=False, font=FONT):
    x, y, w, h = geom
    border = 'dashed' if dashed else 'line'
    return ('<y:ShapeNode>\n'
            f'  <y:Geometry height="{h:.2f}" width="{w:.2f}" x="{x:.2f}" y="{y:.2f}"/>\n'
            f'  <y:Fill color="{fill}" transparent="false"/>\n'
            f'  <y:BorderStyle color="{line}" type="{border}" width="1.0"/>\n'
            '  <y:NodeLabel %s modelName="custom">%s'
            '<y:LabelModel><y:SmartNodeLabelModel distance="4.0"/></y:LabelModel>'
            '<y:ModelParameter><y:SmartNodeLabelModelParameter labelRatioX="0.0" '
            'labelRatioY="0.0" nodeRatioX="0.0" nodeRatioY="0.0" offsetX="0.0" offsetY="0.0" '
            'upX="0.0" upY="-1.0"/></y:ModelParameter></y:NodeLabel>\n'
            '  <y:Shape type="%s"/>\n'
            '</y:ShapeNode>') % (NODE_LABEL % (font, 'bold' if bold else 'plain'),
                                 # a character reference, so indenting the XML cannot put
                                 # spaces into a two-line label
                                 esc('\n'.join(label)).replace('\n', '&#10;'), shape)


# The GraphML's version of DOT_NODE: fill, border, shape, whether the border is dashed.
Y_NODE = {
    'net':  (NET_FILL, NET_LINE, 'ellipse', False, True),
    'part': (PART_FILL, PART_LINE, 'roundrectangle', False, False),
    'pad':  (PAD_FILL, PAD_LINE, 'roundrectangle', True, False),
    'rail': (RAIL_FILL, RAIL_LINE, 'rectangle', True, False),
}


def flatten(points, per_segment=6):
    """Graphviz's splines are 1 + 3n points; sample the cubics so yEd draws the curve."""
    if len(points) < 2 or (len(points) - 1) % 3:
        return points
    out = [points[0]]
    for i in range(1, len(points), 3):
        p0, c1, c2, p1 = out[-1], points[i], points[i + 1], points[i + 2]
        for k in range(1, per_segment + 1):
            t, mt = k / per_segment, 1 - k / per_segment
            out.append(tuple(mt ** 3 * a + 3 * mt ** 2 * t * b + 3 * mt * t ** 2 * c + t ** 3 * d
                             for a, b, c, d in zip(p0, c1, c2, p1)))
    return out


def poly_line(spline, source, target, kind, label):
    """One edge as yEd draws it: the path relative to its ends, then any label."""
    points = flatten(spline)
    src = (points[0][0] - source[0], points[0][1] - source[1])
    tgt = (points[-1][0] - target[0], points[-1][1] - target[1])
    bends = ''.join('<y:Point x="%g" y="%g"/>' % p for p in points[1:-1])
    colour, line = {'pin': (EDGE_LINE, 'line'), 'pad': (PAD_LINE, 'dotted'),
                    'same': (SAME_LINE, 'dashed')}[kind]
    label_xml = ''
    if label:
        # yEd places an edge label from its model, not from a box: `centered` puts it at the
        # middle of the edge, and lets yEd size it to the text.  No coordinates, so there is
        # nothing here that can disagree with the path.
        label_xml = ('<y:EdgeLabel alignment="center" configuration="AutoFlippingLabel" '
                     'fontFamily="Dialog" fontSize="%g" fontStyle="plain" '
                     'hasBackgroundColor="false" hasLineColor="false" '
                     'modelName="centered" modelPosition="center" preferredPlacement="anywhere" '
                     'ratio="0.5" textColor="%s" verticalTextPosition="bottom" '
                     'visible="true">%s</y:EdgeLabel>\n'
                     % (PIN_FONT, colour, esc(label)))
    return ('<y:PolyLineEdge>\n'
            '  <y:Path sx="%g" sy="%g" tx="%g" ty="%g">%s</y:Path>\n'
            '  <y:LineStyle color="%s" type="%s" width="1.0"/>\n'
            '  <y:Arrows source="none" target="none"/>\n'
            '  %s'
            '  <y:BendStyle smoothed="true"/>\n'
            '</y:PolyLineEdge>') % (src[0], src[1], tgt[0], tgt[1], bends, colour, line,
                                    label_xml)


def graphml_source(ns, es, boxes, splines):
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="no"?>',
        '<graphml xmlns="http://graphml.graphdrawing.org/xmlns" '
        'xmlns:java="http://www.yworks.com/xml/yfiles-common/1.0/java" '
        'xmlns:sys="http://www.yworks.com/xml/yfiles-common/markup/primitives/2.0" '
        'xmlns:x="http://www.yworks.com/xml/yfiles-common/markup/2.0" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:y="http://www.yworks.com/xml/graphml" '
        'xmlns:yed="http://www.yworks.com/xml/yed/3" '
        'xsi:schemaLocation="http://graphml.graphdrawing.org/xmlns '
        'http://www.yworks.com/xml/schema/graphml/1.1/ygraphml.xsd">',
        '  <!--Written by stripboard/nets_graph.py from stripboard/nets.py. '
        'Layout: graphviz dot.-->',
        '  <key for="node" id="d_node" yfiles.type="nodegraphics"/>',
        '  <key for="edge" id="d_edge" yfiles.type="edgegraphics"/>',
        '  <graph edgedefault="undirected" id="nets">',
    ]

    def put(text, pad):
        lines.append('\n'.join(pad + line for line in text.split('\n')))

    for n in ns:
        fill, line, shape, dashed, bold = Y_NODE[n['kind']]
        font = PAD_FONT if n['kind'] == 'pad' else FONT
        put(f'<node id="{n["id"]}">', '    ')
        put('<data key="d_node">', '      ')
        put(shape_node(n['label'], boxes[n['id']], fill, line, shape, dashed, bold, font),
            '        ')
        put('</data>', '      ')
        put('</node>', '    ')
    centres = {i: (b[0] + b[2] / 2, b[1] + b[3] / 2) for i, b in boxes.items()}
    for i, e in enumerate(es):
        put(f'<edge id="e{i}" source="{e["source"]}" target="{e["target"]}">', '    ')
        put('<data key="d_edge">', '      ')
        put(poly_line(splines[i], centres[e['source']], centres[e['target']],
                      e['kind'], e['label']), '        ')
        put('</data>', '      ')
        put('</edge>', '    ')
    lines.append('  </graph>')
    lines.append('</graphml>')
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- layout from Graphviz
def layout(dot_path):
    """Every node's box and every edge's spline, in points, with y down the page.

    Graphviz's coordinates have y up and may start at a negative bb, so both are shifted into
    yEd's box: origin top left, y down the page."""
    run = subprocess.run(['dot', '-Tjson', str(dot_path)], capture_output=True, text=True)
    if run.returncode:
        raise SystemExit(f'dot could not lay out {dot_path}:\n{run.stderr.strip()}')
    data = json.loads(run.stdout)
    bb = [float(v) for v in data['bb'].split(',')]
    height = bb[3] - bb[1]
    boxes = {}
    for obj in data['objects']:
        name = obj.get('name')
        if not name or 'pos' not in obj:
            continue                       # an edge object; the lines come from data['edges']
        cx, cy = (float(v) for v in obj['pos'].split(','))
        w, h = float(obj['width']) * 72.0, float(obj['height']) * 72.0
        boxes[name] = (cx - w / 2 - bb[0], height - (cy + h / 2 - bb[1]), w, h)
    splines = []
    for i, edge in enumerate(data['edges']):
        if 'pos' not in edge:
            raise SystemExit(f'dot drew no spline for edge {i} of {dot_path}')
        points = [(float(x) - bb[0], height - (float(y) - bb[1]))
                  for x, y in (p.split(',') for p in edge['pos'].split())]
        splines.append(points)
    return boxes, splines


# ---------------------------------------------------------------- checking the drawing
def check_drawing(path, ns, es, boxes):
    """Read the GraphML back and check it against `nets.py` and the layout graphviz gave."""
    problems = []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        return [f'{path} is not well-formed XML: {exc}']
    graph = root.find('g:graph', NS)
    if graph is None:
        return ['the GraphML has no graph']

    drawn_nodes = {}
    for n in graph.findall('g:node', NS):
        nid = n.get('id')
        label = n.find('g:data/y:ShapeNode/y:NodeLabel', NS)
        geom = n.find('g:data/y:ShapeNode/y:Geometry', NS)
        if label is None:
            problems.append(f'node {nid} has no label')
            continue
        drawn_nodes[nid] = label.text or ''
        if geom is None:
            problems.append(f'node {nid} has no geometry')
            continue
        got = tuple(float(geom.get(k)) for k in ('x', 'y', 'width', 'height'))
        if got[2] <= 0 or got[3] <= 0:
            problems.append(f'node {nid} has an empty box')
        elif nid in boxes and any(abs(a - b) > 0.01 for a, b in zip(got, boxes[nid])):
            problems.append(f'node {nid} is at {got}, not at {boxes[nid]}')

    want_nodes = {n['id']: '\n'.join(n['label']) for n in ns}
    for missing in sorted(set(want_nodes) - set(drawn_nodes)):
        problems.append(f'{missing} was not drawn')
    for extra in sorted(set(drawn_nodes) - set(want_nodes)):
        problems.append(f'{extra} was drawn, but is not in nets.py')
    for nid in sorted(set(want_nodes) & set(drawn_nodes)):
        if drawn_nodes[nid] != want_nodes[nid]:
            problems.append(f'{nid} says {drawn_nodes[nid]!r}, not {want_nodes[nid]!r}')

    drawn_edges = []
    for e in graph.findall('g:edge', NS):
        label = e.find('g:data/y:PolyLineEdge/y:EdgeLabel', NS)
        path = e.find('g:data/y:PolyLineEdge/y:Path', NS)
        if path is None:
            problems.append(f'edge {e.get("id")} has no path')
        drawn_edges.append((e.get('source'), e.get('target'),
                            label.text if label is not None else None))
    want_edges = [(e['source'], e['target'], e['label']) for e in es]

    def order(edge):                       # a key that can sort a None label
        return tuple('' if value is None else value for value in edge)

    if sorted(drawn_edges, key=order) != sorted(want_edges, key=order):
        for edge in sorted(set(want_edges) - set(drawn_edges), key=order):
            problems.append(f'edge {edge} was not drawn')
        for edge in sorted(set(drawn_edges) - set(want_edges), key=order):
            problems.append(f'edge {edge} was drawn, but is not in nets.py')

    # The point of the picture: every pin lands on its own net, once, with its number on it.
    drawn_pins = {}
    for source, target, label in drawn_edges:
        ends = (source, target)
        if not ({'net', 'part'} <= {end.split('_', 1)[0] for end in ends}):
            continue
        net = next(end.split('_', 1)[1] for end in ends if end.startswith('net_'))
        ref = next(end.split('_', 1)[1] for end in ends if end.startswith('part_'))
        for num in (label or '').split(','):
            pin = f'{ref}.{num}'
            if pin in drawn_pins:
                problems.append(f'{pin} is on two edges')
            drawn_pins[pin] = net
    want_pins = NET.net_of()
    for pin in sorted(want_pins):
        if pin not in drawn_pins:
            problems.append(f'{pin} ({want_pins[pin]}) was not drawn')
        elif drawn_pins[pin] != want_pins[pin]:
            problems.append(f'{pin} is drawn on {drawn_pins[pin]}, not {want_pins[pin]}')
    for pin in sorted(set(drawn_pins) - set(want_pins)):
        problems.append(f'{pin} was drawn, but is not in nets.py')
    if len(drawn_pins) != len(want_pins):
        problems.append(f'{len(drawn_pins)} pins drawn, {len(want_pins)} in nets.py')
    return problems


# ---------------------------------------------------------------- main
def rel(path):
    try:
        return str(path.resolve().relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def main(argv):
    dot_path = Path(argv[1]) if len(argv) > 1 else DEFAULT_DOT
    graphml_path = Path(argv[2]) if len(argv) > 2 else DEFAULT_GRAPHML

    problems = check_netlist()
    if problems:
        for p in problems:
            print('ERROR', p)
        return 1
    if not shutil.which('dot'):
        print('ERROR graphviz is not installed: `dot` is not on PATH')
        print('      (brew install graphviz); the .dot file is written without it,')
        print('      but the GraphML needs the layout dot computes.')
        dot_path.write_text(dot_source(nodes(), edges()), encoding='utf-8')
        print(f'wrote {rel(dot_path)} (no GraphML)')
        return 1

    ns, es = nodes(), edges()
    dot_path.write_text(dot_source(ns, es), encoding='utf-8')
    boxes, splines = layout(dot_path)
    if len(splines) != len(es):
        print(f'ERROR dot returned {len(splines)} edges for {len(es)}')
        return 1
    for n in ns:
        if n['id'] not in boxes:
            print(f'ERROR dot placed no node called {n["id"]}')
            return 1

    graphml_path.write_text(graphml_source(ns, es, boxes, splines), encoding='utf-8')
    problems = check_drawing(graphml_path, ns, es, boxes)

    print(f'wrote {rel(dot_path)} and {rel(graphml_path)}')
    pins = sum(len(p) for p in NET.NETS.values())
    print(f'  {len(NET.PARTS)} parts, {len(NET.NETS)} nets, {len(NET.RAILS)} rail, '
          f'{len(NET.PADS)} pads, {len(es)} edges, {pins} pins on them')
    print(f'  checks: {"ok" if not problems else "; ".join(problems)}')
    return 1 if problems else 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
