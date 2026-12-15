# grad_pylib

Graduate College Python common library for web application APIs and other related projects.

Supports Python 3.14 and 3.15.

## Documentation

* [Authentication and authorization](AUTH.md)
* [Database access patterns](.github/skills/database-access-patterns/SKILL.md)
* [SQL Server test fixtures](E2E.md)
* [Migration guide](MIGRATE.md)
* [Parameter types](PARAMS.md)
* [Querying](QUERYING.md)
* [API response conventions](RESPONSES.md)
* [Schema helpers](SCHEMA.md)

## Generated database modules

`generate-models` and `rebuild-models` write `models.py` and a sibling `tables.py`.
Import the latter from the generated package to use database names directly, e.g.
`select(tables.people)`. Each reference is typed as `sqlalchemy.Table` and points to
the object already defined by the models module, including for keyless views.

`--output-path` can rename the models module, but must be an importable `.py` filename
other than `__init__.py` or `tables.py`. Use a separate directory for each generated pair:
the companion is always named `tables.py` and is regenerated on each run. Database names
must be unique Python identifiers; ambiguous, invalid or reserved export names raise an
error rather than silently overwriting or renaming a reference.

## Development

```bash
uv sync
uv run pytest
```

See the [fixture guide](E2E.md) for integration-test prerequisites.

## Support

This product is supported by the Graduate College, University of Illinois Urbana-Champaign on a best-effort basis.

As of the last update to this README, support for this product will continue until at least 2027-12-31.