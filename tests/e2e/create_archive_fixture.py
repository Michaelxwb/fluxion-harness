"""Expose production ZIP construction to the real browser import acceptance test."""

from __future__ import annotations

import json
import sys

from muad_agent_runtime.application.attachments.output_service import MAX_OUTPUT_BYTES
from muad_agent_tools.runtime.archive import prepare_archive


def main() -> None:
    files = json.loads(sys.argv[1])
    _, data = prepare_archive(files, max_bytes=MAX_OUTPUT_BYTES)
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
