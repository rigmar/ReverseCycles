# Reverse Cycles

> Reverse Cycles is a **prototype under active development**.

**An analyst edits the IDA database. A second agent opens the function and checks what the analyst actually left behind.**

A model can explain what a function does and still leave you with `a1`, `v7`
and a dozen unnamed fields. The auditor can send the function back for
specific corrections. A later change to a type or a callee can bring an
accepted function back for another pass.

Built on [IDA MCP Extended](https://github.com/rigmar/ida-mcp-extended).
Run a single function or a list of entry points through Codex App Server or
a Codex chat with subagents.

[First run](#first-run) · [Chat mode](#chat-mode) · [Multiple functions](#multiple-functions) · [Resuming work](#resuming-work)

## One review cycle

```mermaid
flowchart LR
    A[Analyst] -->|updates| B[(Working IDB)]
    B -->|fresh decompilation| C[Auditor]
    C -->|needs_work| A
    C -->|ready| D[Accepted]
    D -->|affected by a later edit| A
```

The **analyst** investigates the function, applies names and types, then
rereads the result. Sometimes applying a type exposes a mistake in the
original interpretation. That is part of the investigation.

The **auditor** gets the current function before seeing the analyst's
explanation. It records an independent observation, then compares the two
accounts and checks the IDB. If something is missing, it returns the location
and the problem to the analyst. The auditor cannot edit the database.

The **lead analyst** handles conflicts. It can suggest a way forward or make a
targeted edit. The affected work still goes through analysis and review.

### What gets sent back?

In a controlled run on a small 64-bit sample, we deliberately removed the
name of an argument from a previously accepted function.

```diff
- __int64 __fastcall add_one(int a1)
+ __int64 __fastcall add_one(int value)
```

1. The auditor saw `a1` in the decompilation. It returned `needs_work` for the
   missing name and explained why `int` was appropriate.
2. The original analyst resumed and restored `value` in the prototype.
3. The auditor checked the new decompilation and returned `ready`.
   Reopening the IDB confirmed that the prototype contained `int value`.

Automated checks flag default names, missing prototypes and uses of placeholder
fields. The auditor must consider each item. A basic type can be correct, and
an empty list cannot establish that a function is understood.

## Why an accepted function can come back

Suppose you reviewed a caller yesterday. Today another analyst changes the
callee's return type from an integer to a pointer. The caller's instructions
are identical, but the meaning of its next operation may have changed.

At acceptance, Cycles saves a compact snapshot of the function's known uses
of calls, types, fields and globals. As later edits are applied, Cycles
compares their effects with those snapshots. A change to a type can also
trigger fresh decompilation to look for newly visible uses.

The analyst gets the affected function and the reasons for revisiting it.
Several changes can lead to one assignment. A fresh auditor reviews the new
result. Coverage depends on what IDA and Hex-Rays can resolve. A `ready`
verdict records the reviewer's judgment at that point in the investigation.

## First run

Use **a working copy of an existing .i64 database**. Cycles saves changes to
that file. Model turns consume Codex usage.

You need Python 3.11 or newer, a licensed IDA installation, a decompiler for
the target processor and the `idapro` package supplied with IDA. Install it
in the Python environment that will run Cycles. The reference setup is
Windows, Python 3.13 and IDA Pro 9.4 SP1.

### 1. Install both projects

Check out [IDA MCP Extended](https://github.com/rigmar/ida-mcp-extended)
and Reverse Cycles side by side. From their parent directory, with your
virtual environment active, run this once.

```console
python -m pip install ./ida-mcp-extended ./ReverseCycles
reverse-cycles --help
```

Cycles starts its own Extended broker. Stop any standalone broker before
launching it. Review the [field reference settings](https://github.com/rigmar/ida-mcp-extended#field-references)
before starting IDA.

### 2. Try one model turn

For this mode, put an authenticated `codex` executable on PATH. The host starts
Codex App Server, creates or resumes the role's thread and approves the MCP
tools assigned to that role.

Put your working copy at `./working.i64` or change `--idb` below. Choose a new
workspace and replace `0x1000` with a function entry RVA (the address in IDA
minus the image base).

```console
reverse-cycles --workspace ./job --idb ./working.i64 --rva 0x1000 --goal "Identify the inputs and record their roles in the IDB" --turns 1
```

Read the returned `phase`. One turn can end with the function waiting for an
auditor. A complete review usually takes several turns.

### 3. Continue one turn at a time

```console
reverse-cycles --workspace ./job --turns 1
```

Omitting `--turns` lets the host continue until the job finishes or stops.
The default model comes from your Codex profile. Set `REVERSE_CYCLES_MODEL`
to request a specific model or `REVERSE_CYCLES_EFFORT` to change the default
reasoning effort of `low`.

## Chat mode

In this mode you can follow the handoffs in a Codex chat. The parent chat
dispatches work to the analyst, auditor and lead as separate subagents.
The client must send `sessionId` and `threadId` with MCP
calls and support starting and resuming child threads.

Configure this endpoint as `reverse_cycles` in the client's `config.toml`. If
you use standalone Extended on the same port, disable its client entry first.

```toml
[mcp_servers.reverse_cycles]
url = "http://127.0.0.1:8765/mcp"
```

Start the host for a new job and leave it running.

```console
reverse-cycles --chat --workspace ./chat-job --idb ./working.i64 --rva 0x1000 --goal "Identify the inputs and record their roles in the IDB"
```

Open a Codex chat with the server connected. Give the parent this instruction.

> Call `reverse_cycles.work_context()`. On `spawn`, start a fresh child using
> the supplied agent name, message, effort and model if present. Use
> `fork_turns="none"`. On `continue`, resume the indicated child with
> the supplied message. Wait for the child,
> then call `work_context()` again. Report the final status or obstacle.
> Delegate lead assignments the same way.

## Multiple functions

Replace `--rva 0x1000` with `--plan plan.json` when starting a new job.
For example, ask for two distinct accepted function bodies from three
candidates, with a previously reviewed entry excluded.

<details>
<summary>Show example <code>plan.json</code></summary>

```json
{
  "count": 2,
  "candidates": ["0x1000", "0x1100", "0x1200"],
  "excluded": ["0x1300"]
}
```

</details>

Use actual entry RVAs. Keep the candidate and exclusion lists disjoint.
The status reports `ready_bodies` and `requested_bodies`.

## Resuming work

Keep the same workspace, working IDB path and Codex profile. The IDB holds
the analysis. The workspace's `work.db` tracks assignments, decisions and
dependencies. Codex retains the participants' conversation histories.

| Situation | What to do |
| --- | --- |
| The turn limit was reached | Run the [one-turn continuation](#3-continue-one-turn-at-a-time) again. |
| The chat host was stopped | Run `reverse-cycles --chat --workspace ./chat-job` and call `work_context()` from the original parent chat. |
| `needs_work` | The analyst receives the findings on its next turn. |
| `blocked` or `unavailable` | Inspect the reported obstacle before resuming the job. |
| `interrupted` | Check the working IDB and request history before retrying any write. |
| `ready` | Open the working IDB to inspect the accepted result. |

If you prefer to direct each edit yourself, use
[IDA MCP Extended](https://github.com/rigmar/ida-mcp-extended) on its own.

## License

This project is **source available**. The Apache License, Version 2.0 applies
subject to the Commons Clause v1.0 condition. You can use the tools in your
own work, including internal business use. The restriction on selling the
software also covers paid products and services whose value comes entirely
or substantially from its functionality.

See [LICENSE](LICENSE) for the full terms and [NOTICE](NOTICE) for the
attribution and license condition. Third-party dependencies and IDA Pro
have their own terms.

If your team uses Reverse Cycles, I'd love to hear about it. Public mentions
and links to this project are welcome and entirely voluntary.

## Acknowledgements

- Thank you to Duncan Ogilvie (mrexodia) and the contributors to
  [IDA Pro MCP](https://github.com/mrexodia/ida-pro-mcp), the starting point
  for the IDA integration behind Reverse Cycles.
- Thank you to Willi Ballenthin for
  [ida-netnode](https://github.com/williballenthin/ida-netnode), which
  informed the approach to persistent data in IDA MCP Extended.
