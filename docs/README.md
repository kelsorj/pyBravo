# pyBravo documentation

Start here. The pages below are ordered roughly the way you will need them.

## Get it running

| Page | What it covers |
|---|---|
| [Installation](installation.md) | Requirements and install paths for macOS, Linux, and Windows |
| [Quickstart](quickstart.md) | First run in simulation, then your first real move |
| [Safety](safety.md) | What can go wrong and how to avoid it — **read before connecting to hardware** |

## Run an instrument

| Page | What it covers |
|---|---|
| [Hardware setup](hardware-setup.md) | Networking, finding your robot, profiles, teachpoints |
| [User guide](user-guide.md) | The web UI, end to end |
| [Workflows](workflows.md) | Building and running protocols in the designer |
| [Protocol Assistant](protocol-assistant.md) | Local-model extraction, review, strict simulation and reusable protocols |
| [Agent planning](agent-planning.md) | Conversational suggestions, composable tasks, external agent tools and the stacking proof of concept |
| [Physical simulation](physical-simulation.md) | SuperDex collision checks, carried plates, fresh/spent tips and coverage limits |
| [Bravo Capability Manifest](bravo-capability-manifest.md) | Versioned, machine-derived options for protocol-planning models |
| [Bravo method knowledge](bravo-method-knowledge.md) | Method evidence, liquid-class provenance, skills, recipes, and qualification states |
| [Configuration](configuration.md) | Profiles, environment variables, config files |

## Build on it

| Page | What it covers |
|---|---|
| [API reference](api-reference.md) | Every HTTP and WebSocket endpoint |
| [Architecture](architecture.md) | How the codebase fits together |
| [Protocol specification](protocol-spec.md) | The instrument wire protocols |
| [Network camera interface](camera-firmware.md) | The HTTP contract a network camera must meet, and how to measure one |
| [Femto Bolt on macOS](femto-bolt-macos.md) | Native macOS acquisition and Metal depth conversion, private unit profiles, and accuracy checks |
| [URDF alignment](urdf-alignment.md) | Where A1 is in the 3D head model — **the 3D view only, never motion** |

## When something is wrong

| Page | What it covers |
|---|---|
| [Troubleshooting](troubleshooting.md) | Symptoms, causes, fixes |
| [FAQ](faq.md) | Common questions |

## Contributing

See [CONTRIBUTING.md](../CONTRIBUTING.md) for development setup, the test suite,
and how changes to motion code are reviewed. Please also read the
[Code of Conduct](../CODE_OF_CONDUCT.md). Security and safety defects go through
[SECURITY.md](../SECURITY.md), never a public issue.
