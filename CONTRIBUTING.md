# Contributing

Thank you for helping.

1. `pip install -e ".[dev]"`
2. Write a test that fails without your change. Misbehaving nodes go in
   `tools/fakenode.py` as a new behaviour, so every test can use them.
3. `python -m pytest`, `ruff check src tests tools`, `mypy`.
4. If your change alters a figure or the README's demo or chains block, run
   `python tools/figures.py` and commit the result; CI checks they match the code.

Ground rules:

* No runtime dependencies: the standard library only.
* No hosted RPC providers or explorers, anywhere. The test suite blocks every
  connection that is not to 127.0.0.1.
* Claim in the README only what the code does and a test shows.
