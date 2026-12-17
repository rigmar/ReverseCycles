# Reverse Cycles

Reverse Cycles coordinates analysis and independent review of functions in
an IDA Pro database. It runs with
[IDA MCP Extended](https://github.com/rigmar/ida-mcp-extended).

The analyst records findings in the database through names, types, and other
edits. The auditor inspects the resulting code and can send specific issues
back to the analyst. When later edits affect an accepted function, Reverse
Cycles can return it for reassessment.

## Get started

Use Python 3.11 or newer and an IDA installation with a decompiler for the
target architecture. Install the `idapro` package supplied by Hex-Rays in the
same environment. The reference setup is Windows, Python 3.13 and IDA Pro 9.4 SP1.

Install both wheels together. From adjacent source checkouts, run
`python -m pip install ./ida-mcp-extended ./ReverseCycles` instead.

```console
python -m pip install ./ida_mcp_extended-0.1.0-py3-none-any.whl ./reverse_cycles-0.1.0-py3-none-any.whl
```

Use a working copy of the database. Cycles saves edits and analysis results
to that file. Keep a separate private workspace for each job. Cycles starts
its own Extended broker, so stop any standalone broker before launching it.
Review the [IDA profile setup](https://github.com/rigmar/ida-mcp-extended#field-references)
before starting the job.

### Run with Codex App Server

Use an authenticated `codex` executable on PATH. The host can start and resume
model threads, approve the assigned role's MCP operations and consume model
usage. Start with one turn on a function whose entry RVA you know.

```console
reverse-cycles --workspace ./job --idb ./working.i64 --rva 0x1000 --goal "Document the function in the IDB" --turns 1
reverse-cycles --workspace ./job
```

The second command continues the job without a turn limit. Reuse the same
Codex profile. Set `REVERSE_CYCLES_MODEL` to request a specific model.
By default the host uses the configured Codex model. The default reasoning
effort is `low`, configurable with `REVERSE_CYCLES_EFFORT`.

### Run from a Codex chat

```console
reverse-cycles --chat --workspace ./chat-job --idb ./working.i64 --rva 0x1000 --goal "Document the function in the IDB"
```

Connect the orchestrator chat to `http://127.0.0.1:8765/mcp` as `reverse_cycles`
using Streamable HTTP. This mode requires Codex to supply session and thread
IDs in call metadata. The parent calls `work_context()` and starts or resumes
the indicated child with the supplied prompt. Wait for the child before asking
for the next assignment. The analyst, auditor and lead each work in a separate
context. To restart the host, use `reverse-cycles --chat --workspace ./chat-job`.

### Work through a list

Replace `--rva` with `--plan plan.json` to supply an ordered list of candidates.
Choose a count of distinct accepted bodies. Keep excluded RVAs out of the list.

```json
{"count":2,"candidates":["0x1000","0x1100","0x1200"],"excluded":["0x1300"]}
```

The analyst applies edits with `cycle_apply`. The auditor records an independent
observation, compares the findings and either accepts the result or returns
specific issues. A lead analyst can resolve conflicts. A job marked
`interrupted` needs investigation before retrying a write. Keep `work.db`
together with its working database for subsequent turns.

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
