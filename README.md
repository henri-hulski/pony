# pony-stubs

Type stubs ([PEP 561](https://peps.python.org/pep-0561/)) for
[Pony ORM](https://github.com/ponyorm/pony) (`pony` on PyPI), for use with the
unmodified upstream `pony` package.

The stubs are generated from the inline type annotations of the
[`type_annotations`](https://github.com/henri-hulski/pony/tree/type_annotations)
branch of the Pony fork, which is the basis for a pull request to Pony. They are a
stop-gap until the annotations are merged upstream and `pony` ships its own
`py.typed`.

This repository is **not published as a package**. The `pony-stubs/` directory is
copied into [`more.pony`](https://github.com/morepath/more.pony) and shipped with
it, so that `more.pony` can depend on upstream `pony` and still have typing.

* Describes `pony` **0.7.20**.
* Works with pyright/Pylance and mypy; the stubs are only read by type checkers,
  so Python version and implementation (CPython, PyPy) do not matter at runtime.

## Shipping the stubs with another distribution

Copy the `pony-stubs` directory and `LICENSE` into the
project and include the directory in the wheel. For setuptools >= 69:

```toml
[tool.setuptools.packages.find]
include = ["more*", "pony-stubs*"]
```

Adjust `include` to the packages of the project. Listing only `pony-stubs` would
make setuptools warn that `pony-stubs.orm`, `pony-stubs.utils` and so on are absent
from `packages`.

The distribution installs a top-level `pony-stubs` directory, which type checkers
use for `import pony`.

* Once a `pony` release ships `py.typed`, **remove the stubs again**. A stub
  package takes precedence over inline types, so they would keep shadowing the
  inline annotations.
* PyPI has an unrelated, unmaintained project named `pony-stubs` (last release
  2022) that installs a directory of the same name. Do not install it together
  with a distribution that ships these stubs.

## How the stubs are made

`tools/generate_stubs.py` extracts the annotations of a checkout of the annotated
Pony tree:

    python tools/generate_stubs.py ../pony           # (re)write pony-stubs/
    python tools/generate_stubs.py ../pony --check   # fail if the stubs are stale
    python tools/generate_stubs.py ../pony --report  # names without annotation

It needs Python 3.11+ and `requirements-dev.txt` (ruff formats the output). The
commit the stubs were generated from is recorded in `SOURCE_REVISION`. The rules
are documented at the top of the script. In short: everything that is annotated is
kept as written, function bodies and `@overload` implementations are dropped (callers
only see the overloads), and `if TYPE_CHECKING:` blocks are flattened. Default
values stay as written if they are simple literals (`None`, bools, ints, floats,
strings and bytes) and become `...` otherwise, as the typing documentation
recommends for stubs. `stubtest` compares the kept values with upstream `pony`.
What has **no** annotation in the source is not guessed: it stays untyped (`Incomplete`,
i.e. `Any`) in the stubs. The report lists those names. Annotating them in the
source improves both the PR and the stubs.

## Checks

    python tools/check.py --pony-source ../pony

creates a virtual environment with upstream `pony` and `requirements-dev.txt`, ships
the stubs in a throwaway wheel as described above, and runs

* pyright and mypy on the stub files themselves, the tools and the tests,
* pyright and mypy on `tests/consumer_example.py`, which needs the shipped stubs,
* `mypy.stubtest` of the stubs against upstream `pony`
  (known differences are listed in `stubtest-allowlist.txt`),
* with `--pony-source`: pyright and mypy on the tests and examples of the annotated
  tree. These are error free with the inline annotations and must stay so with
  the stubs and upstream `pony`.

With `--venv DIR` the environment is kept between runs (default: a temporary one).
Upstream `pony` and the stubs are (re)installed into it on every run, so do not use
your development environment: the script refuses an environment whose `pony` is an
editable install or ships `py.typed`, because the stubs would not be used or compared
with upstream `pony` there.

`python -m unittest discover` checks the layout of the stub package. `ruff format`,
`ruff check`, `pyright` and `mypy` can also be run directly in this repository.

mypy reports a few errors in the stub files that the source silences with inline
`# type: ignore[...]` comments (intentional overrides, multiple inheritance of the
monads). Comments are not part of the stubs, so the matching error codes are disabled
in `pyproject.toml`. mypy never reports errors in installed stubs to their users.

Two kinds of differences from upstream `pony` 0.7.20 are expected, because the
`type_annotations` branch also contains a few runtime changes. They are documented
in `stubtest-allowlist.txt`: names that only exist for type checkers or in the
branch (type aliases, `Database.__getattr__`, `asttranslation.unaryop_src`,
`decompiling.unpack_targets`) and internal methods that gained a parameter
(`Collection.__set__`/`load`, `Discriminator.__set__`/`db_set`,
`SQLiteProvider.fk_exists`, `getsql` of a few monads). Passing `None` or a non-`dict`
mapping as `locals` to `select()`, `execute()` and friends is accepted by the stubs,
but upstream 0.7.20 only handles it correctly with the runtime changes of the branch.

## License

Apache License 2.0, like Pony. The stubs are derived from the Pony source code.
