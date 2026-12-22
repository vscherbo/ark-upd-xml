#!/usr/bin/env python3
from __future__ import annotations

import sys

BATCH_FLAGS = {
    "--tag", "--inn", "--date-from", "--date-to", "--direction",
    "--output", "--list-accounts", "--log-level",
}


def _is_batch(argv: list[str]) -> bool:
    return any(arg.split("=", 1)[0] in BATCH_FLAGS for arg in argv)


def _main() -> int:
    argv = sys.argv[1:]
    if not argv:
        from .console import main as interactive_main
        return interactive_main()

    cmd, *rest = argv
    if cmd == "export":
        from .batch import main as batch_main
        return batch_main(rest)
    if cmd == "upload-draft":
        from .drafts import main as drafts_main
        return drafts_main(rest)

    # Обратная совместимость: старые флаги без subcommand → export
    if _is_batch(argv):
        from .batch import main as batch_main
        return batch_main(argv)

    sys.stderr.write(
        "Неизвестная команда %r. Доступно: export, upload-draft.\n" % cmd
    )
    return 2


raise SystemExit(_main())
