# ABI conformance fixtures

Machine-runnable JSON cases for agents-memory ABI implementations. A case is a
small initial markdown tree plus ordered operations. Paths prefixed `memory/`
materialize in the memory plane; paths prefixed `repo/` materialize in a
temporary registered repository.

Reference runner:

```bash
python -m agents_memory abi-check
python -m agents_memory abi-check path/to/fixture-dir
```

The runner exits nonzero when any case fails and prints a JSON report. Fixture
operations cover file assertions, memory writes/deletes, search shape/scope,
frontmatter linting, dump-file scanning, and the MCP tool surface. Fixtures are
contracts, not Python tests: other implementations may execute the same cases in
their own harness.
