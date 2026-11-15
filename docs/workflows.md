# Workflows

A workflow is a protocol expressed as a node graph plus a deck configuration,
stored as a single JSON file. This page covers what a workflow contains, how to
build one in the designer, and how to simulate and run it.

> **Running a workflow moves a physical robot.** Simulate every workflow before
> you execute it, and re-simulate after every edit. Read [safety](safety.md)
> before executing anything on hardware.

---

## What a workflow is

Two things, saved together:

1. **A deck configuration** — which labware sits at each of the nine deck
   locations.
2. **A node graph** — the operations, in order, with branching and loops.

Execution starts at the Start node and follows the flow links from node to
node. Each task node is dispatched to the corresponding instrument operation;
flow-control nodes decide which link to follow next.

### Stored shape

Workflows are stored as one JSON file per workflow under `~/.pybravo/workflows/`.
The filename is derived from the workflow's ID, and the directory is created on
first use. The top level looks like this:

```json
{
  "id": "9f1c2e7a-…",
  "name": "Serial dilution",
  "description": "Optional summary",
  "created": "2026-04-12T10:00:00+00:00",
  "modified": "2026-04-12T14:30:00+00:00",
  "deck": {
    "1": {
      "labware_id": "…",
      "name": "…",
      "kind": "…",
      "base_class": "…",
      "wells": 96,
      "is_lidded": false,
      "is_sealed": false,
      "tip_definition_id": "…"
    }
  },
  "graph": {
    "nodes": [],
    "links": [],
    "groups": []
  }
}
```

- `id` is assigned on creation if absent, and reassigned on import so that
  importing a file twice cannot overwrite an existing workflow.
- `created` is set once; `modified` is rewritten on every save.
- `deck` is keyed by deck location as a string. Every field except
  `labware_id` has a default, and `tip_definition_id` is only meaningful for
  tip boxes.
- `graph` is the serialized node canvas: `nodes` (each with `id`, `type`,
  `pos`, `properties`, `inputs`, `outputs`), `links` (each an array of
  `[link_id, origin_id, origin_slot, target_id, target_slot, type]`), and
  `groups` (visual grouping only).

The designer stores two further top-level fields alongside these: `library`,
the workflow-level Python compiled once per run and shared by every Script
node, and `drafter_session_id` when the workflow originated from the LLM
drafter.

### The API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/workflows` | List saved workflows |
| `GET` | `/api/workflows/{id}` | Load one workflow |
| `POST` | `/api/workflows` | Create a workflow |
| `PUT` | `/api/workflows/{id}` | Update a workflow |
| `DELETE` | `/api/workflows/{id}` | Delete a workflow |
| `POST` | `/api/workflows/import-json` | Import from an uploaded JSON file |
| `GET` | `/api/workflows/{id}/export` | Download as JSON |
| `POST` | `/api/workflows/{id}/simulate` | Run with no hardware |
| `POST` | `/api/workflows/{id}/execute` | Run on the instrument |
| `POST` | `/api/workflows/stop` | Abort the running workflow |

Malformed files in the workflows directory are skipped when listing rather
than failing the whole request.

---

## Build from a conversation

Open **Protocol chat** in the designer and describe the ordered laboratory
procedure. The local model proposes a structured plan after each message, and
the designer draws a connected draft graph in its own tab. The graph keeps
the original messages as citations and shows missing experimental details.

Chat graphs contain review nodes, so they cannot be simulated or executed as
robot workflows. Use the linked [Protocol Assistant](protocol-assistant.md) to
complete the deck and liquid setup, resolve questions, validate, strictly
simulate, and approve. Exporting from Protocol Assistant creates the runnable
workflow graph in the designer.

---

## Node types

Nodes are grouped in the designer's left panel in the same categories used
here.

### Flow control

| Node | Behaviour |
|---|---|
| Start | Entry point. A workflow without one cannot run. |
| End | Stops the walk on that branch. |
| If / Else | Evaluates a condition against its `data` input and follows the `true` or `false` output. |
| Loop | Runs its `body` output `count` times, then continues from `done`. |
| Group | A visual container for tidying the canvas. It has no flow ports and is never executed. |

If / Else conditions are deliberately simple comparisons against the value
arriving on the `data` port, not general Python: `== "value"`, `!= "value"`,
`contains "substring"`, `> number` and `< number`. An empty condition is true
when the incoming value is truthy, and a comparison that cannot be evaluated
falls back to the same truthiness test.

Loop bodies also drive per-iteration property values — see
[Per-iteration and variable properties](#per-iteration-and-variable-properties)
below.

### Liquid handling

| Node | Operation | Key properties |
|---|---|---|
| Aspirate | `aspirate` | location, volume, liquid class, pipette technique, pre/post-aspirate volume, distance from bottom, dynamic tip extension, tip touch, anchor |
| Dispense | `dispense` | location, volume, liquid class, pipette technique, blowout volume, empty tips, distance from bottom, dynamic tip retraction, tip touch, anchor |
| Mix | `mix` | location, volume, cycles, liquid class, pipette technique, distance from bottom, anchor |

The `anchor` property is a well label such as `A1` or `D4`. It selects which
well the active head subset lines up with, and is applied through the same
plate-selection mechanism the control panel uses. An out-of-range, unreachable
or illegal anchor stops the node and raises the operator prompt.

### Tips

| Node | Operation | Key properties |
|---|---|---|
| Tips On | `tips_on` | location, head mode, tip anchor row/column |
| Tips Off | `tips_off` | location, tip anchor row/column |

The Tips On node carries a full head-mode object (subset type, orientation, row
count, column count), applied before the pickup runs. Tips Off does **not**
carry its own head mode — the head cannot reconfigure with tips fitted, so the
designer resolves the mode from the upstream Tips On node.

Head modes and tip-box anchor legality are explained in the
[user guide](user-guide.md#head-modes-and-tip-selection).

### Plate handling

| Node | Operation | Key properties |
|---|---|---|
| Pick/Place | `pick_place` | pick location, place location |
| Stack | `stack_plates` | source location, base location |
| Destack | `destack_plate` | source location, destination location |
| Mount | `mount_plates` | source location, base location |
| Unmount | `unmount_plate` | source location, destination location |
| Delid | `delid_plate` | location |
| Relid | `relid_plate` | location |

Mount is physically the same motion as Stack, but it flags the resulting pair
so that a later Pick/Place transports both plates as a single unit — the
arrangement you want for a filter plate sitting on a collection plate. Unmount
separates the pair again. Stack and Destack always move exactly one plate.

### Sensors

| Node | Operation | Key properties |
|---|---|---|
| Read Barcode | `read_barcode` | location, `store_as` |
| Scan Stack Height | `scan_stack_height` | location, expected count, `store_as` |

Both publish their reading on a data output port, which can feed an If / Else
or a Script node. `store_as` additionally writes the value into the workflow
blackboard under that name.

Scan Stack Height treats a blank, zero or negative `expected_count` as "no
expectation — just report what was measured". Any positive integer turns on
validation, and a mismatch raises the operator prompt.

### System

| Node | Operation |
|---|---|
| Initialize | `initialize` |
| Home | `home` (an `axes` property, default `X,Y,Z,W,G,Zg`) |
| Dock Gripper | `dock_gripper` |

### Logic

**Script** runs a block of Python during the run. It has a flow input and
output plus a `data` input and a `result` output, and three properties:
`script` (the source), `timeout` (seconds; `0` means no timeout), and
`store_as` (a blackboard key to mirror the result into).

Inside a script the following names are available:

- `data` — the value arriving on the input port, or `None`.
- `vars` — the workflow blackboard, a live dict that can be read and mutated
  and that persists for the whole run.
- `plates` — a live accessor over the deck. `plates[6]` returns the labware at
  location 6, `plates.get(6)` returns `None` instead of raising, `6 in plates`
  tests occupancy, and iterating yields `(location, labware)` pairs. Because it
  reads the live deck, a plate moved by an earlier node is visible here.
- `result` — assign to it to publish a value downstream.
- `log(...)` — writes to the server log.
- `prompt_user(message, default="")` — opens a dialog and blocks until the
  operator answers. Set the node's `timeout` to `0` when you use it, or the
  default 30-second limit will kill the script while the operator is still
  typing.
- `math`, `json` and `re`.

Builtins are restricted to a small allow-list. That list is a guard against
accidents, not a security boundary — a Script node runs code on the machine
hosting the server, so treat any workflow you did not write yourself as you
would any other untrusted script.

The designer's Script editor offers ready-made starters from the snippet
registry (`GET /api/script_snippets`), covering pass-through, writing to the
blackboard, classifying a barcode, operator prompts and barcode fallback. The
`Ask Operator` chip in the task palette is simply a Script node pre-filled with
the operator-prompt snippet.

The toolbar's `Library…` editor holds workflow-level Python that is compiled
once at the start of a run; every top-level binding it defines is merged into
every Script node's namespace. It is the right place for helper functions
shared across several scripts. **A library that fails to compile aborts the run
before any motion.**

---

## Building a workflow

Open `/designer`. The layout is a toolbar, a tab strip for multiple open
workflows, a left panel, the node canvas, and a right panel.

**Add nodes.** Drag a chip from the *Tasks* section of the left panel onto the
canvas, or right-click the canvas to add a node from the menu.

**Wire them.** Drag from a node's flow output to the next node's flow input.
If / Else has `true` and `false` outputs; Loop has `body` and `done`. Sensor
and Script nodes have a second, data-typed port that carries a value rather
than control flow — connect it to the `data` input of an If / Else or Script
node downstream.

**Configure the deck.** The *Deck* section of the left panel is the same 3×3
grid as the control panel. Click a position to assign labware; the header
summarises how many of the nine are configured. The deck is stored with the
workflow, so a workflow carries its own layout independent of whatever is
currently assigned on the instrument.

**Set properties.** Select a node and edit its fields in the right panel. Node
faces show an inline summary — location, volume, loop count, head-mode
footprint, tip anchor — so a graph can be read without opening every node.

**Housekeeping.** `Arrange` auto-lays-out the graph. Ctrl+G groups the selected
nodes into a collapsible Group node. The right panel also has a *Variables*
section that shows the live blackboard during a run.

Workflows are saved with `Save` / `Save As…` and reopened with `Load`. Both
`Simulate` and `Execute` save the workflow first, so the file on disk always
matches what ran.

### Per-iteration and variable properties

Two prefixes make node properties dynamic at run time:

- `iter:a,b,c` — inside a Loop, picks an element by the current iteration
  index, cycling if the list is shorter than the loop count. Outside a loop the
  string is left alone.
- `var:NAME` — looks the value up in the blackboard, including dotted paths
  such as `var:plate.barcode`. A missing key yields `None`. The strict form
  `var:!NAME` raises an error instead, which surfaces through the operator
  prompt.

Both are resolved into a fresh copy of the properties, so the saved graph is
never mutated. Strings without a prefix pass through untouched, which is why a
comma-bearing value like the Home node's `X,Y,Z` axis list is safe. Script
node properties are deliberately *not* expanded — the script body is expected
to read `data`, `vars` and `plates` itself.

---

## Simulating versus executing

**Simulate first. Every time.**

`POST /api/workflows/{id}/simulate` runs the graph against a simulated
instrument. No hardware is touched. If a real profile is loaded, the simulated
instrument reuses it, so the calibrated teachpoints and the current head, tip
and selection state drive the 3D preview and the geometry matches what a real
run would do. This is where you find missing plates, wrong locations, illegal
head modes and broken scripts — at no cost.

`POST /api/workflows/{id}/execute` runs the same graph against the connected
instrument. **Every task node commands real motion.** Execution is refused
unless an instrument is connected and its controller type is a real one; if the
instrument has not been initialized, the endpoint initializes it first, which
itself causes motion.

`POST /api/workflows/stop` aborts whichever run is in progress. It is also
wired to the designer's stop control.

Both paths run the same checks before anything starts:

- The designer validates the graph client-side: a Start node and an End node
  must exist, and it walks the graph tracking plate movements so that a node
  which picks from a location no plate will have reached is flagged before the
  run. Offending nodes are outlined in red on the canvas.
- The server validates every `liquid_class` and `pipette_technique` reference
  against the current machine, head and tip context. Unknown names return HTTP
  400 with a per-node breakdown, and the designer highlights and zooms to the
  offending nodes. This runs in simulate mode too, so stale references are
  caught during design rather than at the instrument.

During a run the server broadcasts progress over the state WebSocket: node
start, per-step progress, node completion, branch decisions taken, live axis
positions, blackboard updates, and the final complete-or-error event. The
designer uses these to highlight the running node, drive the progress bar and
scrubber, animate the 3D viewport, and populate the Variables panel. The
instrument's status light follows the run — steady while running, blinking on
error, and back to idle on clean completion.

The playback controls in the right panel (play, pause, stop, step, speed) apply
to simulation preview.

---

## Error handling during a run

Three interruptions can pause a run and wait for a person.

**Script errors.** When a Script node raises or times out, the run pauses and
the designer shows the error with three choices, resolved by
`POST /api/script_action`:

- `retry` — run the same script again.
- `edit_retry` — send corrected source in `new_source` and run that instead.
  The edit is written back into the graph, so it survives if the workflow is
  saved after the run.
- `abort` — stop the run.

The node stays paused until one of these arrives, so a transient failure can be
fixed and resumed without restarting the protocol.

**Operator prompts from a script.** `prompt_user()` blocks the script and opens
a dialog. The answer comes back via `POST /api/user_prompt_response` with the
`request_id`, the typed `value`, and a `cancelled` flag. `OK` returns the typed
string, `Ignore` returns an empty string and lets the script continue, and
`Cancel` raises an error inside the script that falls through to the
retry/edit/abort prompt above. Remember to set the node's `timeout` to `0`.

**Task failures.** When an instrument task step fails, the designer shows the
same operator prompt as the control panel, resolved through `POST /api/retry`,
`POST /api/ignore` or `POST /api/abort`. Ignoring a failed step continues with
the instrument in a state the software may no longer be tracking accurately —
see [safety](safety.md).

An unhandled error ends the run with an error event and leaves the status light
signalling that attention is needed.

## Camera checks

With vision on, a run on the instrument can ask the cameras whether the deck
looks the way the workflow expects before its first step.

**What is checked.** For each deck position, whether it looks occupied or
empty, compared with the deck the workflow sets up. Each camera compares the
position with its own picture of the empty deck. The answer for a position is
*as expected*, *not as expected*, or *could not be checked*.

**What you choose.** Select the **Start** step and set **Camera deck check**:

| Setting | What happens |
|---|---|
| Off | The cameras are not asked. |
| Record only | The check is made and kept with the run. It never holds the run. |
| Advise (the default) | A position that is clearly not as expected holds the run before it starts. You see what the camera saw and choose **Run anyway**, **Check again** or **Stop the run**. Positions that could not be checked are recorded and do not hold it. |
| Require | The run starts only when every position was seen and matched. Anything not as expected, anything that could not be checked, or cameras that cannot be reached all hold it. There is no "run anyway": put the deck right and check again, or stop. If vision is off in the profile, a workflow set to Require will not start at all. |

The setting is part of the workflow, so a protocol approval covers it:
changing it changes the approved workflow.

**Checks after steps.** The same four settings apply to checks made after
individual steps. On the Start step, **Camera checks after tip and plate steps**
sets them for the whole workflow; any tip or plate step can have its own
setting, which wins for that step.

| After | The camera looks at | It can tell you |
|---|---|---|
| Tips On | The space under the head where the tips should now be, compared with the same space just before the step | The pickup left nothing on the head |
| Tips Off | The same space, where the tips were | Something is still hanging under the head |
| Pick/Place, Stack, Destack, Mount, Unmount, Delid, Relid | The whole deck again | A plate is not where the move should have left it, or the place it left still looks occupied |

After Aspirate, Dispense and Mix the tips are compared with each other: every
column of tips should look like its neighbours, and one that does not (a tip
that drew air, a clog, a missing tip) is recorded with the step. This one is an
observation only. It is recorded whenever step checks are not Off and it never
holds the run, whatever the setting, because a run held with liquid in the tips
on the strength of an untried observation would do more harm than good. It
measures no volume, cannot see a fault common to every column, needs the liquid
to show against what is behind the tips, and may name the column next to the
odd one as well.

A hold after a step comes when the step has already finished and before the
next one begins. **Check again** looks again; it does not repeat the step.
**Run anyway** carries on with the next step. **Stop the run** ends it there.

What step checks cannot do:

- See tips that look like what is behind them. Clear or dark tips in front of a
  dark room read as "nothing there". Put a plain, lit backdrop behind the tip
  zone, or expect false alarms after Tips On.
- Count tips, or see a single missing one. The check is all or nothing.
- Compare with "before" when the step took longer than about half a minute:
  the earlier picture is no longer held, and the answer is "could not be
  checked".
- See under the head from above. Tips need a camera at the side.
- Watch a move as it happens. A tip box that lifts with the head is only
  noticed, if at all, after the step.

**What it needs.** For a camera to take part it must have a solved position and
an empty-deck picture newer than that position (both on the Vision Calibration
page; see [hardware setup](hardware-setup.md)), and it must be delivering
pictures. A camera that does not qualify simply takes no part, and the check
says why.

**What it is and is not.**

- It is an aid. It can hold a run or let you stop it. It cannot start a move,
  skip a step, or replace an instrument sensor, and a pass does not make a run
  safe.
- It sees that *something* is in a position, not *what*. A plate where a tip
  box belongs passes. Wrong labware of the right footprint is not caught.
- It reports "could not be checked" rather than guess: a position hidden behind
  a nearer one, under the head, too dark, or outside the picture. A low camera
  in front of the deck usually sees only the front row.
- Its thresholds were set on drawn pictures of known scenes, not on photographs.
  Expect some false alarms and some misses until they are tuned on your setup,
  and look at the deck yourself before you choose.
- Simulated runs are not checked.

A held run can also be stopped with the Designer's Stop button. If the page is
closed or reloaded while a run is held, opening the Designer again brings the
question back.

Each check, its findings, the picture it judged from and the operator's choice
are kept in [the record of the run](#the-record-of-a-run). To try the deck
check without a run, use **Check Deck Now** on the Vision Calibration page.

**After a restart or a fault.** The control panel's **Verify Deck Setup** button
(Config tab) also asks the positioned cameras what they see and lists every
position that differs from the deck model. It changes nothing: it tells you what
the camera saw so you can confirm or correct the deck model yourself.

## The record of a run

Every run started from the Designer, simulated or on the instrument, is
recorded. Nothing needs switching on.

**What is kept.** A folder per run under `~/.pybravo/runs` (see
`PYBRAVO_RUNS_DIR` in [configuration](configuration.md)), holding:

- the run's events in order, each numbered and timed, including every task
  step, every failure and which of Retry, Ignore or Abort the operator chose;
- with vision on and a camera running, a picture from each camera when each
  step starts and when it ends;
- a clip from each camera covering the 20 seconds before and 10 seconds after
  anything that goes wrong, plus a picture at that moment.

**Where to see it.** While a run is going, the Designer shows the pictures in a
strip under the scrubber, and the picture taken at a failure appears in the
Retry / Ignore / Abort prompt so the choice is made with the scene in view.
Afterwards, the **Runs** page (`/runs`, linked from the control panel header)
lists every run and shows it step by step with its pictures and clips. Click a
picture to enlarge it.

**What it is not.** The record is evidence. It is not a check, and it cannot
hold, delay or stop a run:

- A run that cannot be recorded (a full disk, say) still runs.
- If a camera or the vision service cannot be reached, the run carries on and
  the record notes the gap once.
- A picture is the camera frame nearest the moment, not the moment itself. At
  ordinary frame rates it can be up to a few hundred milliseconds away. Each
  picture records how far.
- A real camera is never recorded for a simulated run. Simulated runs are only
  pictured by a test-pattern camera, which exists to try the feature out.
- Operations run by hand from the control panel, outside a workflow, are not
  recorded.

**Comparing with a run that went well.** On the Runs page, a run that completed
can be marked **Use as Reference** for its workflow. Any other run of the same
workflow then offers **Compare with Reference**: each step picture is laid
beside the picture taken at the same point of the reference run, and marked
*same*, *differs*, *differs a little* or *could not be compared*. Click a
picture to see the two side by side with the places that differ boxed.

This needs no knowledge of what to look for: a plate missing, tips not picked
up or a lid left on all show as a step that no longer looks like the reference.
It is a way to look, not a verdict. Pictures differ for reasons that do not
matter (a hand in the background, a lamp switched on) and can look alike when
something small has changed. A little camera shake is taken out before
comparing; a camera that has been knocked is reported as moved, and its
pictures are not compared. A workflow has one reference for runs on the
instrument and one for simulated runs.

**Getting the pictures out with their labels.** Every picture is stored beside
a log that says which step was running, whether tips were believed to be on the
head, what a camera check expected and found, and what the operator chose.
`scripts/export_run_dataset.py --out <folder> --all` copies the pictures out
with a `labels.jsonl` holding one line per picture. That is a labelled set
nobody had to label, for tuning the camera checks on your own deck or training
a detector. The labels are what the software believed, not verified facts; the
pictures where an operator overrode a check or a step failed are the ones worth
looking at first.

**How long it is kept.** The oldest finished runs are removed once the folder
passes 20 GB or a run is older than 30 days. Both limits can be changed or
turned off; see [configuration](configuration.md). A run can also be deleted
from the Runs page. Run folders contain pictures of the instrument and the room
around it, and are kept outside the repository for that reason.

---

## Import and export

**JSON.** `GET /api/workflows/{id}/export` downloads a workflow as formatted
JSON, and `POST /api/workflows/import-json` uploads one. Imported workflows are
given a fresh ID, so importing the same file twice produces two workflows
rather than overwriting anything. The designer's `Export` button downloads the
active tab, and `Import` reads a JSON file straight into a new tab without
touching the server.

**Legacy XML protocol files.** `POST /api/workflow/import` accepts a legacy XML
protocol file and returns the parsed result. Treat the output as a starting
point: review every node and deck assignment against the original protocol,
then simulate before you go anywhere near hardware.

---

## The optional LLM drafter

For the complete source-review, clarification, strict-simulation and approval
workflow, use [Protocol Assistant](protocol-assistant.md) at
`/protocol-assistant`. It connects to a local model and releases approved
workflows into this designer. The `Draft…` flow below remains a quick draft
editor and does not confer a Protocol Assistant release.

The designer's `Draft…` button can produce a first-pass workflow from a
description or from a paper.

- `POST /api/workflow/draft` takes a natural-language `prompt` and, optionally,
  the deck configuration of the current tab so the model can reuse the exact
  labware IDs already assigned. The drafter modal exposes this as a
  "Send the current tab's deck config as context" checkbox.
- `POST /api/workflow/draft_from_pdf` takes a PDF of a scientific paper. The
  document is parsed into structured paragraphs, the Methods section is turned
  into a set of grounded facts each tagged with its source paragraph, and those
  facts are converted into a workflow in which every non-structural node
  carries a citation back to the paragraph it came from. When a paper contains
  more than one candidate protocol, a picker shows the candidates alongside a
  page preview so you can choose.

Drafted workflows open in a new tab so you can inspect them before doing
anything else. Warnings and validation errors from the drafter are shown in the
modal.

**Requirements.** The drafter is an optional extra. Install it with
`pip install -e '.[llm]'` and set either `ANTHROPIC_API_KEY` or
`OPENAI_API_KEY` in the environment. PDF drafting additionally needs a document
parsing service configured through `PYBRAVO_DOCLING_URL`. Without the extra the
endpoints return HTTP 501; without credentials, 503. See
[configuration](configuration.md).

**What it produces is a draft, not a validated protocol.** The model does not
know your instrument, your labware, your teachpoints, or whether the volumes it
wrote down are physically achievable with the tips you have fitted. It can
misread a paper, invent a step, put labware in the wrong location, or produce a
graph that is syntactically fine and scientifically wrong. Nothing about a
generated workflow has been checked against reality.

Every generated workflow **must** be reviewed node by node and simulated before
it is executed. Check the deck assignment, the volumes, the liquid classes, the
head mode, and the order of operations against your own protocol, and correct
what is wrong. Treat the draft as a rough first pass from an assistant who has
never seen your bench.

---

## See also

- [User guide](user-guide.md) — the control panel, head modes, labware, liquid
  classes.
- [Safety](safety.md) — read before executing anything.
- [Quickstart](quickstart.md) — a first workflow, end to end.
- [Configuration](configuration.md) — profiles and environment variables.
- [API reference](api-reference.md) — the full endpoint and event catalogue.
- [Architecture](architecture.md) — how the executor and task engine fit
  together.
- [Troubleshooting](troubleshooting.md) and [FAQ](faq.md).
