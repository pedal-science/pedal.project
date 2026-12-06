# Design files

Where the board, case and diagram sources live, and the one rule for each. Every one is **data with
a checker**: the source of truth is a script or a document that holds the numbers, and the rendered
file beside it is derived. Edit the source, then regenerate.

## `stripboard/`, `breadboard/`

Board layouts as data. Each script checks its placement against the netlist and draws it;
`stripboard/board1.py` holds board 1's, `stripboard/module_boards.py` the module boards.
[module-boards.md](module-boards.md) is the build view of them, and
[diagrams/modules.html](diagrams/modules.html) is the pinout and ground tree they are checked
against.

`stripboard/stripmaster_export.py` writes the codec carrier, input buffer, output board and
footswitch Pico board as `.stripmaster` documents beside their build sheets in
`stripboard/module-boards/`, for `../stripmaster`, and reads each back through stripmaster's model
to check every pin hole and net. **The layout stays in `module_boards.py`**: the documents are
derived, so an edit made in stripmaster is carried back there, and opening one in stripmaster
rewrites its saved view. Name documents on its command line to write only those, so one edited in
stripmaster and not carried back is left alone.

## `schematic/`

The pedal's schematic sheets as KiCad files, each written from the wiring table in the script beside
it — `schematic/case-wiring.py` holds the prototype case's: IN, OUT L and OUT R, the two output
fixtures, the case's 4-way strip and the codec header as it is today. The script checks the wiring
against KiCad's exported netlist; `schematic/renders/` holds the pictures. `docs/wiring/` holds the
wiring graph in dot and graphml form.

## `enclosure/`

Two Blender models and their renders: the **console model**, the pedal in its current case (the
Hammond 1456RH3 and the 8.8″ bar screen; a design render, panel positions provisional), and the
superseded 1590DD-size box (parts, layout, wiring). [enclosure/README.md](../enclosure/README.md)
says which is which, what is approximate, and how to rebuild each.

## `docs/diagrams/`

draw.io, two layers: blocks and connections. The small squares on the connection layer are routing
junctions, **not components**. When reasoning about the diagram, check that edges still have
`source`/`target` set and that no junction joins two distinct nets, but treat the connections as
being to the blocks under the small squares on the blocks layer, not to the squares themselves. It
is drawn this way to attach connections at arbitrary positions on blocks and keep them horizontal
or vertical; if there is a better way, discuss. **Don't break the formatting.** If it is confusing,
render it to an image with the draw.io CLI and read that, or ask.

`diagrams/modules.html` is the module map: every module, cable, connector and pinout, with the check
that runs in the page. [modules.md](modules.md) is the proposal behind it.
