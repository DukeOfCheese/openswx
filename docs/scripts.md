# Python scripts that use openswx

A script can call the commands directly:

```python
from openswx import session as S

S.run_as_user()
S.new_part("Plate")
sketch = S.create_sketch("Top")["sketch"]
S.sketch_rectangle(sketch, [0, 0], [40, 20])
S.extrude(sketch, 5)
S.save_part("plate.oswprt")
```

## Whose script it is

`S.run_as_user()` says that the script is yours. Without it, its commands have the limits an AI agent has, because
openswx cannot tell who wrote the script: the files it writes need an ending of their format, an agent workspace
applies when one is set, network shares you have not used or allowed are refused, and so is taking something of this
computer into the Cloud (an agent waits for your answer there, and a script has no window to ask in).

Call it once at the start, in each thread that runs commands. It cannot be called through MCP, `POST /api/command`,
`batch` or `start_job`, and scripts that openswx writes (`export_script`, a recorded macro) do not contain it. Read
such a script before you add it: from then on it can do what you can do. A macro that you run in the openswx window
is yours already. `openswx.api` (`from openswx.api import Part`) always runs as you.

## Files on network shares

A document can name files on a network share. Opening them makes the computer connect to that server, so openswx asks
first. A script has no window to ask in: the command raises `CommandError` and nothing is opened. Say what to do with
each share at the start (jobs that the script starts with `S.start_job` go by it too):

```python
S.run_as_user(network_shares={r"\\server\parts": "once"})
```

- `"once"`: use the share while this script runs
- `"always"`: every document may use it from now on, in the openswx window too
- `"skip"`: open the file without what is there

With `openswx.api`, give the same to `Part.open(path, network_shares=...)`.
